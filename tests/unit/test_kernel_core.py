"""The kernel core: write path, restart recovery, subscribers."""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel, RecoveryError
from orchestra.kernel.reducers import InvalidEventError, KernelState
from orchestra.kernel.store import SnapshotPolicy, StoreLockedError
from orchestra.schemas.events import Event, EventDraft, EventType
from orchestra.schemas.payloads import BranchCreated, MissionActivated, MissionCreated, typed_draft

from support import USER, mission_spec


def mission_draft() -> EventDraft:
    return typed_draft(MissionCreated(spec=mission_spec()), actor=USER, mission="M-0001")


def branch_draft() -> EventDraft:
    return typed_draft(BranchCreated(title="main"), actor=USER, mission="M-0001", branch="B-01")


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    k = Kernel.open(tmp_path, clock=clock)
    yield k
    await k.close()


async def test_emit_commits_and_updates_state(kernel: Kernel) -> None:
    event = await kernel.emit(mission_draft())
    assert event.seq == 1
    assert kernel.state.seq == 1
    assert "M-0001" in kernel.state.missions
    assert [e.seq for e in kernel.events()] == [1]


async def test_invalid_draft_writes_nothing(kernel: Kernel) -> None:
    with pytest.raises(InvalidEventError):
        await kernel.emit(branch_draft())  # the mission does not exist yet
    assert kernel.state.seq == 0
    assert list(kernel.events()) == []


async def test_events_after_and_limit(kernel: Kernel) -> None:
    await kernel.emit(mission_draft())
    await kernel.emit(branch_draft())
    await kernel.emit(typed_draft(MissionActivated(), actor=USER, mission="M-0001"))
    assert [e.seq for e in kernel.events(after=1)] == [2, 3]
    assert [e.seq for e in kernel.events(limit=2)] == [1, 2]


async def test_subscribers_see_events_in_order_with_state(kernel: Kernel) -> None:
    seen: list[tuple[int, int]] = []

    async def listener(event: Event, state: KernelState) -> None:
        seen.append((event.seq, state.seq))

    kernel.subscribe(listener)
    await kernel.emit(mission_draft())
    await kernel.emit(branch_draft())
    assert seen == [(1, 1), (2, 2)]


async def test_failing_subscriber_does_not_affect_others_or_writes(
    kernel: Kernel, caplog: pytest.LogCaptureFixture
) -> None:
    seen: list[int] = []

    async def broken(event: Event, state: KernelState) -> None:
        raise RuntimeError("boom")

    async def good(event: Event, state: KernelState) -> None:
        seen.append(event.seq)

    kernel.subscribe(broken)
    kernel.subscribe(good)
    await kernel.emit(mission_draft())
    await kernel.emit(branch_draft())
    assert seen == [1, 2]
    assert kernel.state.seq == 2
    assert "listener" in caplog.text


async def test_listener_may_emit_and_order_is_kept(kernel: Kernel) -> None:
    seen: list[int] = []

    async def reactor(event: Event, state: KernelState) -> None:
        seen.append(event.seq)
        if event.type is EventType.MISSION_CREATED:
            await kernel.emit(branch_draft())

    kernel.subscribe(reactor)
    await kernel.emit(mission_draft())
    assert seen == [1, 2]
    assert kernel.state.seq == 2


async def test_restart_without_snapshot_gives_same_state(
    tmp_path: Path, clock: ManualClock
) -> None:
    async with Kernel.open(tmp_path, clock=clock) as k:
        await k.emit(mission_draft())
        await k.emit(branch_draft())
        before = k.state
    assert not k.paths.snapshot.exists()
    async with Kernel.open(tmp_path, clock=clock) as again:
        assert again.state == before
        assert not again.restored.from_snapshot
        assert again.restored.replayed == 2


async def test_restart_with_snapshot_gives_same_state(tmp_path: Path, clock: ManualClock) -> None:
    policy = SnapshotPolicy(every_events=2)
    async with Kernel.open(tmp_path, clock=clock, snapshot_policy=policy) as k:
        await k.emit(mission_draft())
        await k.emit(branch_draft())  # snapshot due here
        await k.emit(typed_draft(MissionActivated(), actor=USER, mission="M-0001"))
        before = k.state
        assert k.paths.snapshot.is_file()
    async with Kernel.open(tmp_path, clock=clock) as again:
        assert again.state == before
        assert again.restored.from_snapshot
        assert again.restored.replayed == 1


async def test_snapshot_is_also_written_after_the_interval(
    tmp_path: Path, clock: ManualClock
) -> None:
    async with Kernel.open(tmp_path, clock=clock) as k:
        await k.emit(mission_draft())
        assert not k.paths.snapshot.exists()
        clock.advance(timedelta(minutes=11))
        await k.emit(branch_draft())
        assert k.paths.snapshot.is_file()


async def test_second_kernel_on_same_project_is_refused(tmp_path: Path, clock: ManualClock) -> None:
    async with Kernel.open(tmp_path, clock=clock) as k:
        assert not k.closed
        with pytest.raises(StoreLockedError):
            Kernel.open(tmp_path, clock=clock)
    assert k.closed


async def test_unreplayable_log_refuses_to_start(tmp_path: Path, clock: ManualClock) -> None:
    async with Kernel.open(tmp_path, clock=clock) as k:
        await k.emit(mission_draft())
    # Append a line the reducer cannot apply (a branch of a mission that does not exist).
    lines = k.paths.events.read_text(encoding="utf-8").splitlines()
    first = Event.model_validate_json(lines[0])
    bad = Event.commit(branch_draft(), seq=2, id=first.id[:-1] + "Z", ts=first.ts).model_copy(
        update={"mission": "M-0009"}
    )
    with k.paths.events.open("a", encoding="utf-8", newline="\n") as f:
        f.write(bad.model_dump_json() + "\n")
    with pytest.raises(RecoveryError):
        Kernel.open(tmp_path, clock=clock)
    # the failed open released the lock
    async with Kernel.open(tmp_path / "other", clock=clock):
        pass
