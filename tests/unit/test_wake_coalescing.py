"""Which events wake a hosted commander, and how a burst of them becomes one wake (T-045, part 3).

Pure rule (:func:`orchestra.kernel.brain_wake.plan_wake`) with a ``ManualClock``: events carry the
time the kernel stamped on them, ``now`` is handed in, nothing sleeps (ADR-08).
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from orchestra.kernel.brain_wake import WakeBatch, plan_wake
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.pending import (
    INFORMATIONAL_TYPES,
    ORDINARY_TYPES,
    URGENT_TYPES,
    WAKE_TYPES,
)
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, EventType, KernelActor
from orchestra.schemas.payloads import (
    BrainSessionStarted,
    BranchCreated,
    BranchHandedOver,
    ChatMember,
    MissionActivated,
    MissionCreated,
    SeatClaimed,
    SessionIdentity,
    TaskSubmitted,
    typed_draft,
)

from support import TOKEN, USER, drive_kernel, mission_spec, task_spec

M = "M-0001"
SETTLE = timedelta(seconds=5)
MAX_HOLD = timedelta(seconds=30)
SESSION = "s-1"


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


async def seated(kernel: Kernel) -> None:
    started = BrainSessionStarted(
        member=ChatMember.CLAUDE, session_id=SESSION, model="opus", effort="high"
    )
    await kernel.emit(typed_draft(started, actor=KernelActor()))
    await kernel.emit(typed_draft(MissionCreated(spec=mission_spec()), actor=USER, mission=M))
    await kernel.emit(typed_draft(BranchCreated(title="m"), actor=USER, mission=M, branch="B-01"))
    await kernel.emit(typed_draft(MissionActivated(), actor=USER, mission=M))
    holder = SessionIdentity(entry="chat", harness=Vendor.CLAUDE, session_key=SESSION)
    brain = BrainActor(vendor=Vendor.CLAUDE, session=SESSION)
    claim = SeatClaimed(holder=holder, token_sha256=TOKEN)
    await kernel.emit(typed_draft(claim, actor=brain, mission=M))


async def submit(kernel: Kernel, task: str) -> None:
    await kernel.emit(typed_draft(TaskSubmitted(spec=task_spec(task)), actor=USER, mission=M))


def plan(
    kernel: Kernel,
    cursors: dict[str, int],
    *,
    after: float = 0,
    force: bool = False,
) -> tuple[WakeBatch | None, Any]:
    return plan_wake(
        kernel.state,
        list(kernel.events()),
        vendor=Vendor.CLAUDE,
        session_id=SESSION,
        now=kernel.clock.now() + timedelta(seconds=after),
        settle=SETTLE,
        max_hold=MAX_HOLD,
        cursors=cursors,
        floor=0,
        force=force,
    )


# ---------------------------------------------------------------------------- classification


def test_every_event_type_is_either_a_wake_or_informational_or_not_relevant() -> None:
    relevant = URGENT_TYPES | ORDINARY_TYPES
    assert relevant == WAKE_TYPES | INFORMATIONAL_TYPES
    assert not WAKE_TYPES & INFORMATIONAL_TYPES
    # what the brief says must wake: finished or verified, failed, interrupted, a question,
    # an approval's outcome, a budget or quota alert
    for needed in (
        EventType.TASK_VERIFIED,
        EventType.TASK_FAILED,
        EventType.TASK_INTERRUPTED,
        EventType.TASK_BLOCKED,
        EventType.APPROVAL_REQUESTED,
        EventType.APPROVAL_RESOLVED,
        EventType.VENDOR_PAUSED,
        EventType.INTEGRATION_CONFLICT,
        EventType.RELAY_FORWARDED,
    ):
        assert needed in WAKE_TYPES
    # queueing, dispatching and starting were never worth telling the commander about
    for quiet in (
        EventType.TASK_SUBMITTED,
        EventType.TASK_QUEUED,
        EventType.TASK_DISPATCHED,
        EventType.TASK_STARTED,
        EventType.TASK_PROGRESS,
        EventType.QUOTA_SNAPSHOT,
    ):
        assert quiet not in WAKE_TYPES | INFORMATIONAL_TYPES


# ---------------------------------------------------------------------------- the rule


async def test_an_informational_event_alone_never_wakes_however_long_it_waits(
    kernel: Kernel,
) -> None:
    await seated(kernel)
    _, cursors = plan(kernel, {})
    await kernel.emit(
        typed_draft(
            BranchHandedOver(to=None, user_quote="done"), actor=USER, mission=M, branch="B-01"
        )
    )
    batch, kept = plan(kernel, cursors, after=3600)
    assert batch is None and kept == cursors  # the cursor stays: it comes with the next wake


async def test_an_informational_event_rides_along_with_the_next_wake_in_order(
    kernel: Kernel,
) -> None:
    await seated(kernel)
    _, cursors = plan(kernel, {})
    await submit(kernel, "T-0001")
    await kernel.emit(
        typed_draft(BranchHandedOver(to=None, user_quote="x"), actor=USER, mission=M, branch="B-01")
    )
    await drive_kernel(kernel, "T-0001", TaskStatus.FAILED)
    batch, moved = plan(kernel, cursors, after=6)
    assert batch is not None
    assert [e.type for e in batch.events] == [EventType.BRANCH_HANDED_OVER, EventType.TASK_FAILED]
    assert [e.seq for e in batch.events] == sorted(e.seq for e in batch.events)
    assert moved == {M: kernel.state.seq}


async def test_a_wake_event_waits_for_the_burst_to_settle(
    kernel: Kernel, clock: ManualClock
) -> None:
    await seated(kernel)
    _, cursors = plan(kernel, {})
    await submit(kernel, "T-0001")
    await drive_kernel(kernel, "T-0001", TaskStatus.FAILED)
    held, kept = plan(kernel, cursors, after=4)
    assert held is None and kept == cursors  # 4 s after the event: more may still be coming
    batch, _ = plan(kernel, cursors, after=5)
    assert batch is not None and [e.type for e in batch.events] == [EventType.TASK_FAILED]


async def test_five_events_within_ten_seconds_wake_once_with_all_five_in_order(
    kernel: Kernel, clock: ManualClock
) -> None:
    await seated(kernel)
    _, cursors = plan(kernel, {})
    ids = [f"T-{n:04d}" for n in range(1, 6)]
    for task in ids:
        await submit(kernel, task)
    failed_at: list[int] = []
    for index, task in enumerate(ids):
        if index:
            clock.advance(timedelta(seconds=2.5))  # t = 0, 2.5, 5, 7.5, 10
        await drive_kernel(kernel, task, TaskStatus.FAILED)
        failed_at.append(kernel.state.seq)
        # every look before the burst has gone quiet finds nothing to do
        early, _ = plan(kernel, cursors, after=4)
        assert early is None
    batch, moved = plan(kernel, cursors, after=5)  # 5 s after the last one
    assert batch is not None
    failed = [e for e in batch.events if e.type is EventType.TASK_FAILED]
    assert [e.payload["task"] for e in failed] == ids
    assert [e.seq for e in batch.events] == sorted(e.seq for e in batch.events)
    assert moved == {M: kernel.state.seq}
    again, _ = plan(kernel, dict(moved), after=60)
    assert again is None  # told once


async def test_a_burst_that_never_stops_is_cut_off_at_the_maximum_hold(
    kernel: Kernel, clock: ManualClock
) -> None:
    await seated(kernel)
    _, cursors = plan(kernel, {})
    for number in range(1, 20):
        task = f"T-{number:04d}"
        await submit(kernel, task)
        await drive_kernel(kernel, task, TaskStatus.FAILED)
        clock.advance(timedelta(seconds=3))  # never quiet for 5 s
    # 57 s since the first failure: it was held at most 30 s
    batch, _ = plan(kernel, cursors, after=0)
    assert batch is not None


async def test_a_user_turn_takes_everything_pending_along_at_once(
    kernel: Kernel,
) -> None:
    await seated(kernel)
    _, cursors = plan(kernel, {})
    await submit(kernel, "T-0001")
    await drive_kernel(kernel, "T-0001", TaskStatus.FAILED)
    held, _ = plan(kernel, cursors, after=1)
    assert held is None
    batch, moved = plan(kernel, cursors, after=1, force=True)
    assert batch is not None and [e.type for e in batch.events] == [EventType.TASK_FAILED]
    assert moved == {M: kernel.state.seq}
    nothing, _ = plan(kernel, cursors, after=1, force=True)
    # (the cursors were not advanced by the caller, so the same events are offered again)
    assert nothing is not None
    none_left, _ = plan(kernel, dict(moved), after=1, force=True)
    assert none_left is None


def test_the_hold_cap_cannot_be_below_the_settle_time() -> None:
    from orchestra.schemas.config import ChatConfig  # noqa: PLC0415

    assert ChatConfig().wake_settle_seconds == 5
    assert ChatConfig().wake_max_hold_seconds == 30
    with pytest.raises(ValueError, match="wake_max_hold_seconds"):
        ChatConfig(wake_settle_seconds=10, wake_max_hold_seconds=5)
