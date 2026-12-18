"""T-071: the commander hears that its own work order's workspace is ready, once.

The reply to ``task_dispatch`` already carries the path when the order is placed at once; the
wake covers an order that was held (an approval, an upstream order) and placed later.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest

from orchestra.kernel.brain_wake import WakeBatch, plan_wake
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.pending import (
    Viewer,
    describe_event,
    is_relevant,
    is_self_start,
    is_wake_event,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, Event, EventDraft, EventType, KernelActor
from orchestra.schemas.payloads import (
    BrainSessionStarted,
    BranchCreated,
    ChatMember,
    MissionActivated,
    MissionCreated,
    Payload,
    SeatClaimed,
    SessionIdentity,
    TaskStarted,
    typed_draft,
)

from support import COMMANDER, COMMANDER_ID, KERNEL, TOKEN, TS, USER, Run, mission_spec

M = "M-0001"
WORKTREE = "C:/Users/Ann/AppData/Local/Orchestra/wt/M-0001/T-0001"
HOLDER = Viewer(brain=(Vendor.CLAUDE, "sess-a"))
SESSION = "s-new"
BRAIN = BrainActor(vendor=Vendor.CLAUDE, session=SESSION)


def event(payload: Payload, seq: int = 10) -> Event:
    draft = typed_draft(payload, actor=KERNEL, mission=M, branch="B-01")
    return Event.commit(draft, seq=seq, id=encode_ulid(seq), ts=TS)


def test_only_a_task_started_that_names_a_workspace_is_a_self_start() -> None:
    assert is_self_start(event(TaskStarted(task="T-0001", worktree=WORKTREE)))
    assert not is_self_start(event(TaskStarted(task="T-0001", session="thr-1")))


def test_a_self_start_is_relevant_and_wakes_where_an_executors_start_is_not_and_does_not() -> None:
    run = Run()
    run.mission(seat=False)
    run.do(SeatClaimed(holder=COMMANDER_ID, token_sha256=TOKEN), actor=COMMANDER)
    own = event(TaskStarted(task="T-0001", worktree=WORKTREE))
    executors = event(TaskStarted(task="T-0001"))
    assert is_relevant(own, run.state, HOLDER, None) and is_wake_event(own)
    assert not is_relevant(executors, run.state, HOLDER, None)
    assert not is_wake_event(executors)


def test_the_line_tells_the_commander_where_to_work_and_how_to_hand_in() -> None:
    line = describe_event(event(TaskStarted(task="T-0001", worktree=WORKTREE)))
    assert "T-0001" in line and WORKTREE in line and "task_deliver" in line


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


async def seated(kernel: Kernel) -> int:
    started = BrainSessionStarted(
        member=ChatMember.CLAUDE, session_id=SESSION, model="opus", effort="high"
    )
    await kernel.emit(typed_draft(started, actor=KernelActor()))
    await kernel.emit(typed_draft(MissionCreated(spec=mission_spec()), actor=USER, mission=M))
    await kernel.emit(typed_draft(BranchCreated(title="m"), actor=USER, mission=M, branch="B-01"))
    await kernel.emit(typed_draft(MissionActivated(), actor=USER, mission=M))
    holder = SessionIdentity(entry="chat", harness=Vendor.CLAUDE, session_key=SESSION)
    await kernel.emit(
        typed_draft(SeatClaimed(holder=holder, token_sha256=TOKEN), actor=BRAIN, mission=M)
    )
    return kernel.state.seq


def later(kernel: Kernel, base: int, *drafts: EventDraft) -> list[Event]:
    now = kernel.clock.now()
    return [
        Event.commit(d, seq=base + n, id=f"01M9HHCVG266HGCVWY5Q342Q{n:02d}"[:26], ts=now)
        for n, d in enumerate(drafts, start=1)
    ]


def plan(kernel: Kernel, events: list[Event], cursor: int) -> WakeBatch | None:
    batch, _ = plan_wake(
        kernel.state,
        [*kernel.events(), *events],
        vendor=Vendor.CLAUDE,
        session_id=SESSION,
        now=kernel.clock.now() + timedelta(seconds=60),
        settle=timedelta(seconds=5),
        max_hold=timedelta(seconds=30),
        cursors={M: cursor},
    )
    return batch


def started_draft(cause: str | None) -> EventDraft:
    return typed_draft(
        TaskStarted(task="T-0001", worktree=WORKTREE),
        actor=KernelActor(),
        mission=M,
        branch="B-01",
        causation=cause,
    )


async def test_an_order_placed_later_wakes_the_hosted_commander_with_its_workspace(
    kernel: Kernel,
) -> None:
    base = await seated(kernel)
    (placed,) = later(kernel, base, started_draft(None))
    batch = plan(kernel, [placed], base)
    assert batch is not None and [e.seq for e in batch.events] == [placed.seq]


async def test_an_order_placed_by_its_own_dispatch_does_not_wake_it_again(
    kernel: Kernel,
) -> None:
    """The reply to the brain's ``task_dispatch`` showed the path already."""
    base = await seated(kernel)
    dispatch = EventDraft(
        type=EventType.TASK_SUBMITTED, actor=BRAIN, mission=M, payload={"task": "T-0001"}
    )
    submitted, placed = later(kernel, base, dispatch, started_draft("01M9HHCVG266HGCVWY5Q342Q01"))
    assert placed.causation == submitted.id
    assert plan(kernel, [submitted, placed], base) is None
