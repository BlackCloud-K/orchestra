"""T-060: an unattended plan holds drafts; only the user's approval submits them and starts the run.

These run the real effect runner on an in-memory kernel: the runner is what writes
``unattended.started`` and the ``task.submitted`` events after the approval."""

import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest

from effects_support import MemoryKernel, load_policy
from orchestra.drivers.fake import FakeDriver, Hang
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.plan_flow import plan_steps
from orchestra.kernel.redlines import run_end_reason
from orchestra.kernel.reducers import InvalidEventError, RejectCode, check, replay
from orchestra.kernel.reducers.state import TaskStatus, UnattendedStatus
from orchestra.kernel.scheduler import schedule
from orchestra.kernel.timers import Timers
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventType, KernelActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BranchCreated,
    ConsentChannel,
    MissionCompleted,
    MissionCreated,
    PlanDraftRef,
    TaskSubmitted,
    UnattendedPlanned,
    UserConsent,
    typed_draft,
)
from unattended_support import submission

from support import COMMANDER, USER, mission_spec, poll_until, task_spec

CONSOLE = UserConsent(channel=ConsentChannel.CONSOLE)


@dataclass(slots=True)
class Setup:
    kernel: MemoryKernel
    clock: ManualClock
    configs: LoadedConfigs
    tmp_path: Path

    def runner(self, kernel: MemoryKernel | None = None) -> EffectRunner:
        kernel = kernel or self.kernel
        runner = EffectRunner(
            kernel,
            kernel,
            self.configs,
            git=GitOps(self.tmp_path / "repo", self.tmp_path / "w"),
            drivers={Vendor.CODEX: FakeDriver((Hang(),))},
            clock=self.clock,
            timers=Timers(kernel, clock=self.clock),
            drivers_enabled=False,
        )
        runner.request_schedule()  # what the runtime does at start-up
        return runner


@pytest.fixture
async def setup(tmp_path: Path) -> AsyncIterator[Setup]:
    clock = ManualClock()
    kernel = MemoryKernel(clock)
    for payload, branch in (
        (MissionCreated(spec=mission_spec("M-0001"), active=True), None),
        (BranchCreated(title="main"), "B-01"),
    ):
        await kernel.emit(
            typed_draft(payload, actor=KernelActor(), mission="M-0001", branch=branch)
        )
    yield Setup(kernel, clock, load_policy(tmp_path / "config"), tmp_path)


async def drain() -> None:
    for _ in range(100):
        await asyncio.sleep(0)


async def put_plan(
    setup: Setup, titles: tuple[str, ...] = ("a", "b", "c"), minutes: int = 60
) -> None:
    ends = setup.clock.now() + timedelta(minutes=minutes)
    card = ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan")
    await setup.kernel.emit(typed_draft(card, actor=COMMANDER))
    plan = UnattendedPlanned(
        approval="A-0001", drafts=tuple(submission(t) for t in titles), ends_at=ends
    )
    await setup.kernel.emit(typed_draft(plan, actor=COMMANDER))


async def approve(setup: Setup, selected: tuple[int, ...] | None = None) -> None:
    answer = ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE, selected=selected)
    await setup.kernel.emit(typed_draft(answer, actor=USER))


def types(kernel: MemoryKernel, after: int = 0) -> list[EventType]:
    return [e.type for e in kernel.events if e.seq > after]


async def until(kernel: MemoryKernel, predicate: Callable[[Event], bool], count: int = 1) -> None:
    await poll_until(lambda: sum(1 for e in kernel.events if predicate(e)) >= count)


def draft_indexes(kernel: MemoryKernel) -> list[int]:
    """The position of the plan draft behind each submitted work order, in log order."""
    found: list[int] = []
    for event in kernel.events:
        if event.type is EventType.TASK_SUBMITTED:
            ref = TaskSubmitted.model_validate(event.payload).plan_draft
            assert ref is not None and ref.approval == "A-0001"
            found.append(ref.index)
    return found


def submitted(kernel: MemoryKernel) -> list[Event]:
    return [e for e in kernel.events if e.type is EventType.TASK_SUBMITTED]


async def test_a_plan_before_approval_puts_nothing_in_the_queue(setup: Setup) -> None:
    runner = setup.runner()
    try:
        await put_plan(setup)
        await drain()
        state = setup.kernel.state
        assert state.unattended is not None and state.unattended.status is UnattendedStatus.PLANNED
        assert len(state.unattended.drafts) == 3
        assert state.tasks == {}  # the drafts are not work orders
        assert not schedule(state, setup.configs, now=setup.clock.now())  # nothing to dispatch
        assert plan_steps(state, setup.configs, setup.clock.now()) == ()  # waits for the user
        assert submitted(setup.kernel) == []
        assert EventType.UNATTENDED_STARTED not in types(setup.kernel)
    finally:
        await runner.close()


async def test_approving_starts_the_run_and_submits_only_the_ticked_drafts(setup: Setup) -> None:
    runner = setup.runner()
    try:
        await put_plan(setup)
        await drain()
        before = setup.kernel.state.seq
        await approve(setup, selected=(0, 2))
        await until(setup.kernel, lambda e: e.type is EventType.TASK_SUBMITTED, 2)
        await drain()
        # approval, then the start, then one submission per ticked draft, in plan order
        steps = {
            EventType.APPROVAL_RESOLVED,
            EventType.UNATTENDED_STARTED,
            EventType.TASK_SUBMITTED,
        }
        assert [t for t in types(setup.kernel, before) if t in steps] == [
            EventType.APPROVAL_RESOLVED,
            EventType.UNATTENDED_STARTED,
            EventType.TASK_SUBMITTED,
            EventType.TASK_SUBMITTED,
        ]
        state = setup.kernel.state
        run = state.unattended
        assert run is not None and run.status is UnattendedStatus.ACTIVE
        assert [state.tasks[t].spec.title for t in run.tickets] == ["a", "c"]
        assert run.tickets == ("T-0001", "T-0002") and run.submitted == (
            (0, "T-0001"),
            (2, "T-0002"),
        )
        assert run.selected == (0, 2) and run.baseline  # started by the kernel, with a baseline
        assert draft_indexes(setup.kernel) == [0, 2]
        assert replay(setup.kernel.events) == state
    finally:
        await runner.close()


async def test_approving_without_ticks_submits_every_draft(setup: Setup) -> None:
    runner = setup.runner()
    try:
        await put_plan(setup, ("a", "b"))
        await approve(setup)
        await until(setup.kernel, lambda e: e.type is EventType.TASK_SUBMITTED, 2)
        run = setup.kernel.state.unattended
        assert run is not None and run.selected == (0, 1)
        assert [t.spec.title for t in setup.kernel.state.tasks.values()] == ["a", "b"]
    finally:
        await runner.close()


async def test_an_approval_that_ticks_nothing_or_something_unknown_is_refused(
    setup: Setup,
) -> None:
    await put_plan(setup, ("a", "b"))
    for bad in ((), (5,), (0, 0)):
        answer = ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE, selected=bad)
        with pytest.raises(InvalidEventError) as caught:
            check(setup.kernel.state, typed_draft(answer, actor=USER))
        assert caught.value.code is RejectCode.INVALID_PAYLOAD and caught.value.hint
    assert setup.kernel.state.approvals["A-0001"].status.value == "pending"


async def test_a_rejected_plan_submits_nothing(setup: Setup) -> None:
    runner = setup.runner()
    try:
        await put_plan(setup)
        no = ApprovalResolved(approval="A-0001", approved=False, consent=CONSOLE)
        await setup.kernel.emit(typed_draft(no, actor=USER))
        await drain()
        assert setup.kernel.state.unattended is None and setup.kernel.state.tasks == {}
    finally:
        await runner.close()


async def test_a_restart_between_the_approval_and_the_submissions_loses_nothing(
    setup: Setup,
) -> None:
    # no runner yet: the kernel "crashed" right after the approval was written
    await put_plan(setup)
    await approve(setup, selected=(0, 1, 2))
    assert submitted(setup.kernel) == []
    first = setup.runner()
    try:
        await until(setup.kernel, lambda e: e.type is EventType.TASK_SUBMITTED, 3)
    finally:
        await first.close()
    assert draft_indexes(setup.kernel) == [0, 1, 2]


async def test_a_restart_in_the_middle_does_not_submit_a_draft_twice(setup: Setup) -> None:
    await put_plan(setup)
    await approve(setup)
    # the first two steps (the start, draft 0) were written; then the kernel stopped
    for _ in range(2):
        (step,) = plan_steps(setup.kernel.state, setup.configs, setup.clock.now())
        await setup.kernel.emit(step)
    assert draft_indexes(setup.kernel) == [0]
    # a restart: a new kernel object over the same log, a new runner
    revived = MemoryKernel(setup.clock)
    revived.events = list(setup.kernel.events)
    revived.state = replay(revived.events)
    runner = setup.runner(revived)
    try:
        await until(revived, lambda e: e.type is EventType.TASK_SUBMITTED, 3)
        await drain()
    finally:
        await runner.close()
    indexes = draft_indexes(revived)
    assert indexes == [0, 1, 2]  # each once
    assert len(revived.state.tasks) == 3


async def test_a_draft_cannot_be_submitted_twice_or_by_anyone_but_the_kernel(
    setup: Setup,
) -> None:
    await put_plan(setup, ("a", "b"))
    await approve(setup)
    (step,) = plan_steps(setup.kernel.state, setup.configs, setup.clock.now())
    await setup.kernel.emit(step)  # started
    (step,) = plan_steps(setup.kernel.state, setup.configs, setup.clock.now())
    await setup.kernel.emit(step)  # draft 0
    again = TaskSubmitted(
        spec=task_spec("T-0002"), plan_draft=PlanDraftRef(approval="A-0001", index=0)
    )
    with pytest.raises(InvalidEventError) as caught:
        check(
            setup.kernel.state,
            typed_draft(again, actor=KernelActor(), mission="M-0001", branch="B-01"),
        )
    assert caught.value.code is RejectCode.DUPLICATE
    fresh = TaskSubmitted(
        spec=task_spec("T-0002"), plan_draft=PlanDraftRef(approval="A-0001", index=1)
    )
    with pytest.raises(InvalidEventError) as caught:
        check(
            setup.kernel.state,
            typed_draft(fresh, actor=COMMANDER, mission="M-0001", branch="B-01"),
        )
    assert caught.value.code is RejectCode.NOT_AUTHORIZED


async def test_the_run_is_not_complete_while_approved_drafts_wait(setup: Setup) -> None:
    await put_plan(setup, ("a", "b"))
    await approve(setup)
    (step,) = plan_steps(setup.kernel.state, setup.configs, setup.clock.now())
    await setup.kernel.emit(step)  # started: no work order exists yet
    state = setup.kernel.state
    assert state.unattended is not None and state.unattended.tickets == ()
    assert run_end_reason(state) is None  # an empty ticket list is not "plan complete"


async def test_a_draft_that_cannot_be_submitted_is_dropped_and_listed(setup: Setup) -> None:
    runner = setup.runner()
    try:
        ends = setup.clock.now() + timedelta(hours=1)
        card = ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="p")
        await setup.kernel.emit(typed_draft(card, actor=COMMANDER))
        good, doomed = submission("good"), submission("doomed", mission="M-0002")
        plan = UnattendedPlanned(approval="A-0001", drafts=(doomed, good), ends_at=ends)
        # the mission of the second is created, then completed before the approval
        await setup.kernel.emit(
            typed_draft(
                MissionCreated(spec=mission_spec("M-0002"), active=True),
                actor=KernelActor(),
                mission="M-0002",
            )
        )
        await setup.kernel.emit(
            typed_draft(
                BranchCreated(title="main"), actor=KernelActor(), mission="M-0002", branch="B-01"
            )
        )
        await setup.kernel.emit(typed_draft(plan, actor=COMMANDER))
        await setup.kernel.emit(typed_draft(MissionCompleted(), actor=USER, mission="M-0002"))
        await approve(setup)
        await until(setup.kernel, lambda e: e.type is EventType.TASK_SUBMITTED)
        await until(setup.kernel, lambda e: e.type is EventType.UNATTENDED_DRAFT_DROPPED)
        await drain()
        run = setup.kernel.state.unattended
        assert run is not None
        assert run.dropped == (0,) and run.submitted == ((1, "T-0001"),)
        (item,) = run.deferred
        assert (item.kind, item.subject) == ("dropped_draft", "doomed")
        assert "M-0002" in item.reason
        assert run.status is UnattendedStatus.ACTIVE  # one draft failing does not stop the rest
    finally:
        await runner.close()


async def test_approving_after_the_end_time_ends_the_plan_without_running_it(
    setup: Setup,
) -> None:
    runner = setup.runner()
    try:
        await put_plan(setup, minutes=30)
        setup.clock.advance(timedelta(hours=1))
        await approve(setup)
        await until(setup.kernel, lambda e: e.type is EventType.UNATTENDED_ENDED)
        run = setup.kernel.state.unattended
        assert run is not None and run.status is UnattendedStatus.ENDED
        assert run.end_reason == "expired" and setup.kernel.state.tasks == {}
        ended = next(e for e in setup.kernel.events if e.type is EventType.UNATTENDED_ENDED)
        assert ended.payload["started"] is False
    finally:
        await runner.close()


async def test_a_task_of_the_plan_runs_inside_the_run(setup: Setup) -> None:
    """The submitted work orders are the plan's: they are queued and counted as its tickets."""
    runner = setup.runner()
    try:
        await put_plan(setup, ("a",))
        await approve(setup)
        await until(setup.kernel, lambda e: e.type is EventType.TASK_SUBMITTED)
        await drain()
        record = setup.kernel.state.tasks["T-0001"]
        assert record.status in {TaskStatus.QUEUED, TaskStatus.READY, TaskStatus.DISPATCHED}
        run = setup.kernel.state.unattended
        assert run is not None and run.tickets == ("T-0001",)
    finally:
        await runner.close()
