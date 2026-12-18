"""A hosted brain is not woken for events its own turn already showed it (T-070).

Trial log, seq 498-499 and 525-526: the brain asked for a mainline merge, the kernel answered
with ``mainline.merged`` (caused by the brain's own command and returned in its tool result),
and the next look at the log woke the brain again just to say "already handled". The same
happened with events of the session a new session replaced.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest

from orchestra.kernel.brain_wake import WakeBatch, plan_wake
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, Event, EventDraft, EventType, KernelActor
from orchestra.schemas.payloads import (
    BrainSessionStarted,
    BranchCreated,
    ChatMember,
    MissionActivated,
    MissionCreated,
    SeatClaimed,
    SessionIdentity,
    typed_draft,
)

from support import TOKEN, USER, mission_spec

M = "M-0001"
SESSION = "s-new"
OLD = "s-old"
BRAIN = BrainActor(vendor=Vendor.CLAUDE, session=SESSION)
OLD_BRAIN = BrainActor(vendor=Vendor.CLAUDE, session=OLD)
SETTLE = timedelta(seconds=5)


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
    claim = SeatClaimed(holder=holder, token_sha256=TOKEN)
    await kernel.emit(typed_draft(claim, actor=BRAIN, mission=M))
    return kernel.state.seq


def later(kernel: Kernel, base: int, *drafts: EventDraft) -> list[Event]:
    """Events as the log would hold them after ``base`` (the reducers are not involved)."""
    now = kernel.clock.now()
    return [
        Event.commit(d, seq=base + n, id=f"01M9HHCVG266HGCVWY5Q342Q{n:02d}"[:26], ts=now)
        for n, d in enumerate(drafts, start=1)
    ]


def plan(
    kernel: Kernel, events: list[Event], cursor: int, own: frozenset[str] = frozenset()
) -> WakeBatch | None:
    batch, _ = plan_wake(
        kernel.state,
        [*kernel.events(), *events],
        vendor=Vendor.CLAUDE,
        session_id=SESSION,
        now=kernel.clock.now() + timedelta(seconds=60),
        settle=SETTLE,
        max_hold=timedelta(seconds=30),
        cursors={M: cursor},
        own_sessions=own,
    )
    return batch


def merged_by_kernel(cause: str | None) -> EventDraft:
    return EventDraft(
        type=EventType.MAINLINE_MERGED,
        actor=KernelActor(),
        mission=M,
        causation=cause,
        payload={"approval": "A-0001", "mission": "M-0001"},
    )


async def test_the_kernels_answer_to_the_brains_own_command_does_not_wake_it(
    kernel: Kernel,
) -> None:
    base = await seated(kernel)
    asked = EventDraft(
        type=EventType.MAINLINE_MERGE_REQUESTED, actor=BRAIN, mission=M, payload={"approval": "A-1"}
    )
    request, merged = later(kernel, base, asked, merged_by_kernel("01M9HHCVG266HGCVWY5Q342Q01"))
    assert merged.causation == request.id
    assert plan(kernel, [request, merged], base) is None


async def test_the_same_event_not_caused_by_the_brain_still_wakes_it(kernel: Kernel) -> None:
    base = await seated(kernel)
    (merged,) = later(kernel, base, merged_by_kernel(None))
    batch = plan(kernel, [merged], base)
    assert batch is not None and [e.seq for e in batch.events] == [merged.seq]


async def test_an_outside_event_during_the_turn_still_wakes_it(kernel: Kernel) -> None:
    """The user clicks a card while the brain works: that is news, even next to its own."""
    base = await seated(kernel)
    asked = EventDraft(
        type=EventType.MAINLINE_MERGE_REQUESTED, actor=BRAIN, mission=M, payload={"approval": "A-1"}
    )
    resolved = EventDraft(
        type=EventType.APPROVAL_RESOLVED, actor=USER, mission=M, payload={"approval": "A-2"}
    )
    request, merged, outside = later(
        kernel, base, asked, merged_by_kernel("01M9HHCVG266HGCVWY5Q342Q01"), resolved
    )
    batch = plan(kernel, [request, merged, outside], base)
    assert batch is not None and [e.seq for e in batch.events] == [outside.seq]


async def test_events_of_the_session_a_new_one_replaced_do_not_wake_the_new_one(
    kernel: Kernel,
) -> None:
    base = await seated(kernel)
    old_asked = EventDraft(
        type=EventType.APPROVAL_REQUESTED, actor=OLD_BRAIN, mission=M, payload={"approval": "A-3"}
    )
    old_resolved = EventDraft(
        type=EventType.APPROVAL_RESOLVED, actor=OLD_BRAIN, mission=M, payload={"approval": "A-3"}
    )
    events = later(kernel, base, old_asked, old_resolved)
    assert plan(kernel, events, base) is not None  # a stranger's events: told as before
    assert plan(kernel, events, base, frozenset({OLD})) is None


# T-072: the whole chain of a work order leads back to the brain's own ``task.submitted``, but
# its results come after the turn and are news (trial log seq 624-640).

_CHAIN = (
    EventType.TASK_QUEUED,
    EventType.TASK_DISPATCHED,
    EventType.TASK_ACCEPTED,
    EventType.TASK_STARTED,
    EventType.TASK_REPORTED,
    EventType.TASK_CHECKS_COMPLETED,
)


def _kernel_step(kind: EventType, cause: str) -> EventDraft:
    return EventDraft(
        type=kind, actor=KernelActor(), mission=M, causation=cause, payload={"task": "T-0016"}
    )


def _ident(n: int) -> str:
    return f"01M9HHCVG266HGCVWY5Q342Q{n:02d}"[:26]


def _task_chain(final: EventType) -> list[EventDraft]:
    submitted = EventDraft(
        type=EventType.TASK_SUBMITTED, actor=BRAIN, mission=M, payload={"task": "T-0016"}
    )
    steps = [submitted]
    for n, kind in enumerate((*_CHAIN, final), start=1):
        steps.append(_kernel_step(kind, _ident(n)))
    return steps


@pytest.mark.parametrize("final", [EventType.TASK_VERIFIED, EventType.TASK_FAILED])
async def test_a_work_orders_result_wakes_the_brain_that_submitted_it(
    kernel: Kernel, final: EventType
) -> None:
    base = await seated(kernel)
    events = later(kernel, base, *_task_chain(final))
    assert events[-1].causation == events[-2].id
    batch = plan(kernel, events, base)
    assert batch is not None
    assert events[-1].seq in [e.seq for e in batch.events]


async def test_the_receipt_of_the_brains_own_submit_does_not_wake_it(kernel: Kernel) -> None:
    base = await seated(kernel)
    events = later(kernel, base, *_task_chain(EventType.TASK_VERIFIED)[:2])
    assert plan(kernel, events, base) is None
