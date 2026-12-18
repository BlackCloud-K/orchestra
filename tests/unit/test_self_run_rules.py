"""T-071: the rules of a work order the commander does itself, in the reducer and scheduler."""

from pathlib import Path

import pytest

from effects_support import load_policy, runnable
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.reducers.errors import RejectCode
from orchestra.kernel.reducers.state import KernelState, TaskRecord, TaskStatus
from orchestra.kernel.scheduler import COMMANDER_MODEL, schedule
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConcurrencyConfig
from orchestra.schemas.events import BrainActor
from orchestra.schemas.payloads import (
    MissionDocWritten,
    RetryBy,
    SeatClaimed,
    SessionIdentity,
    TaskDeferred,
    TaskDelivered,
    TaskDispatched,
    TaskFailed,
    TaskReady,
    TaskReported,
    TaskStarted,
    TaskSubmitted,
)
from orchestra.schemas.spec import RoutingHint, TaskKind, TaskSize, TaskSpec

from support import COMMANDER, KERNEL, OTHER, TOKEN, USER, Run, report, task_spec

T = "T-0001"
HOSTED_AGY_ID = SessionIdentity(entry="chat", harness=Vendor.AGY, session_key="hy-1")
HOSTED_AGY = BrainActor(vendor=Vendor.AGY, session="hy-1")
NATIVE_AGY_ID = SessionIdentity(entry="agy", harness=Vendor.AGY, session_key="conv-b")


def own(task: str = T, **update: object) -> TaskSpec:
    """A small implement order that asks the commander to do it."""
    spec = task_spec(task)
    routing = spec.routing.model_copy(update={"self_run": True})
    return spec.model_copy(update={"routing": routing, **update})


def started(run: Run, task: str = T, *, worktree: str | None = "C:/wt/M-0001/T-0001") -> None:
    run.drive(task, TaskStatus.ACCEPTED)
    run.do(TaskStarted(task=task, worktree=worktree), actor=KERNEL)


# ---------------------------------------------------------------------------- submitting


def test_the_commander_may_submit_a_small_implement_or_fix_order_for_itself() -> None:
    run = Run()
    run.mission()
    run.submit(own("T-0001"))
    run.submit(own("T-0002", kind=TaskKind.FIX, continue_from="T-0001"))
    assert run.state.tasks["T-0001"].spec.routing.self_run
    assert run.state.tasks["T-0002"].status is TaskStatus.SUBMITTED


@pytest.mark.parametrize("size", [TaskSize.M, TaskSize.L])
def test_only_the_smallest_size_may_be_done_by_the_commander(size: TaskSize) -> None:
    run = Run()
    run.mission()
    error = run.reject(TaskSubmitted(spec=own(size=size)), actor=COMMANDER)
    assert error.code is RejectCode.INVALID_PAYLOAD
    assert "size S" in error.reason and f"size {size}" in error.reason
    assert "executor" in error.hint


@pytest.mark.parametrize(
    "kind", [TaskKind.EXPLORE, TaskKind.RESEARCH, TaskKind.ANALYSIS, TaskKind.EXPERIMENT]
)
def test_only_implement_and_fix_orders_may_be_done_by_the_commander(kind: TaskKind) -> None:
    run = Run()
    run.mission()
    error = run.reject(TaskSubmitted(spec=own(kind=kind, checks=())), actor=COMMANDER)
    assert error.code is RejectCode.INVALID_PAYLOAD
    assert "implement or fix" in error.reason


def test_only_the_session_that_commands_may_take_an_order_itself() -> None:
    run = Run()
    run.mission()
    for actor in (USER, KERNEL, OTHER):  # the user, the kernel, a session without the seat
        error = run.reject(TaskSubmitted(spec=own()), actor=actor)
        assert error.code is RejectCode.NOT_AUTHORIZED
    assert T not in run.state.tasks


def test_a_hosted_gemini_cannot_be_confined_so_it_does_no_work_itself() -> None:
    run = Run()
    run.mission(seat=False)
    run.do(SeatClaimed(holder=HOSTED_AGY_ID, token_sha256=TOKEN), actor=HOSTED_AGY)
    error = run.reject(TaskSubmitted(spec=own()), actor=HOSTED_AGY)
    assert error.code is RejectCode.NOT_AUTHORIZED
    assert "Gemini" in error.reason and "executor does it" in error.hint


def test_a_hosted_codex_runs_unconfined_so_it_does_no_work_itself() -> None:
    run = Run()
    run.mission(seat=False)
    holder = SessionIdentity(entry="chat", harness=Vendor.CODEX, session_key="th-1")
    actor = BrainActor(vendor=Vendor.CODEX, session="th-1")
    run.do(SeatClaimed(holder=holder, token_sha256=TOKEN), actor=actor)
    error = run.reject(TaskSubmitted(spec=own()), actor=actor)
    assert error.code is RejectCode.NOT_AUTHORIZED
    assert "Codex" in error.reason and "executor does it" in error.hint
    run.submit(task_spec("T-0002"), actor=actor)  # dispatching to an executor is fine
    assert not run.state.tasks["T-0002"].spec.routing.self_run


def test_a_native_gemini_session_commands_with_its_own_permissions() -> None:
    run = Run()
    run.mission(seat=False)
    native = BrainActor(vendor=Vendor.AGY, session="conv-b")
    run.do(SeatClaimed(holder=NATIVE_AGY_ID, token_sha256=TOKEN), actor=native)
    run.submit(own(), actor=native)
    assert run.state.tasks[T].spec.routing.self_run


# ---------------------------------------------------------------------------- delivering


def running_own_task() -> Run:
    run = Run()
    run.mission()
    run.submit(own())
    started(run)
    return run


def test_the_started_event_records_the_workspace_and_a_new_attempt_forgets_it() -> None:
    run = running_own_task()
    assert run.state.tasks[T].worktree == "C:/wt/M-0001/T-0001"
    assert run.state.tasks[T].status is TaskStatus.RUNNING
    run.do(TaskDelivered(task=T, summary="edited README"), actor=COMMANDER)
    assert run.state.tasks[T].self_delivered
    assert run.state.tasks[T].status is TaskStatus.RUNNING  # the kernel moves it on


def test_the_commander_delivers_once_and_the_task_stays_running_until_the_kernel_moves_it() -> None:
    run = running_own_task()
    run.do(TaskDelivered(task=T, summary="edited README"), actor=COMMANDER)
    error = run.reject(TaskDelivered(task=T, summary="again"), actor=COMMANDER)
    assert error.code is RejectCode.ILLEGAL_TRANSITION and "already" in error.reason


def test_a_session_without_the_seat_cannot_deliver() -> None:
    run = running_own_task()
    error = run.reject(TaskDelivered(task=T, summary="not mine"), actor=OTHER)
    assert error.code is RejectCode.NOT_AUTHORIZED
    assert not run.state.tasks[T].self_delivered


def test_the_user_and_the_kernel_do_not_deliver_for_the_commander() -> None:
    run = running_own_task()
    for actor in (USER, KERNEL):
        error = run.reject(TaskDelivered(task=T, summary="x"), actor=actor)
        assert error.code is RejectCode.NOT_AUTHORIZED
        assert "commander session" in error.reason


def test_an_executors_order_is_not_delivered_this_way() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T))
    started(run, worktree=None)
    error = run.reject(TaskDelivered(task=T, summary="x"), actor=COMMANDER)
    assert "not a self-run task" in error.reason


def test_nothing_is_delivered_before_the_workspace_is_handed_over() -> None:
    run = Run()
    run.mission()
    run.submit(own())
    run.drive(T, TaskStatus.ACCEPTED)
    error = run.reject(TaskDelivered(task=T, summary="x"), actor=COMMANDER)
    assert error.code is RejectCode.ILLEGAL_TRANSITION


def test_a_retry_starts_over_with_no_delivery_and_no_workspace() -> None:
    run = running_own_task()
    run.do(TaskDelivered(task=T, summary="first try"), actor=COMMANDER)
    run.do(TaskReported(report=report(T)), actor=KERNEL)
    run.do(TaskFailed(task=T, reason="checks failed"), actor=KERNEL)
    run.do(TaskReady(task=T, reason="again", retry=RetryBy.USER), actor=USER)
    run.do(
        TaskDispatched(task=T, vendor=Vendor.CLAUDE, model=COMMANDER_MODEL, reason="self_run"),
        actor=KERNEL,
    )
    record = run.state.tasks[T]
    assert record.worktree is None and not record.self_delivered


# ---------------------------------------------------------------------------- documents


def test_only_the_commander_and_the_user_write_the_missions_documents() -> None:
    run = Run()
    run.mission()
    note = MissionDocWritten(name="plan.md", sha256="0" * 64, size=12)
    run.do(note, actor=COMMANDER)
    run.do(note, actor=USER)
    error = run.reject(note, actor=OTHER)
    assert error.code is RejectCode.NOT_AUTHORIZED and "plan.md" in error.reason


# ---------------------------------------------------------------------------- scheduling


def ready_state(run: Run, *specs: TaskSpec) -> KernelState:
    tasks = {
        spec.id: TaskRecord(spec=spec, status=TaskStatus.READY, submitted_seq=10 + index)
        for index, spec in enumerate(specs)
    }
    return run.state.model_copy(update={"tasks": tasks})


def with_limits(tmp_path: Path, **limits: int) -> LoadedConfigs:
    config = load_policy(tmp_path)
    base = {"claude": 1, "codex": 1, "agy": 1, "total": 3, **limits}
    return config.model_copy(
        update={
            "global_config": config.global_config.model_copy(
                update={"concurrency": ConcurrencyConfig(**base)}
            )
        }
    )


def test_a_self_run_order_goes_to_the_commanders_session_not_to_an_executor(
    tmp_path: Path,
) -> None:
    config = load_policy(tmp_path)
    run = Run()
    run.mission()
    state = ready_state(run, runnable(T).model_copy(update={"routing": RoutingHint(self_run=True)}))
    (draft,) = schedule(state, config)
    route = TaskDispatched.model_validate(draft.payload)
    assert (route.vendor, route.model) == (Vendor.CLAUDE, COMMANDER_MODEL)  # sess-a is Claude
    assert "self_run" in route.reason and "sess-a" in route.reason


def test_a_self_run_order_takes_no_executor_slot_and_no_quota_check(tmp_path: Path) -> None:
    """With every executor slot used, the commander's own order is still placed, and it does not
    use a slot for the orders behind it."""
    config = with_limits(tmp_path, total=1)
    run = Run()
    run.mission()
    busy = TaskRecord(
        spec=runnable("T-0009"),
        status=TaskStatus.RUNNING,
        submitted_seq=2,
        vendor=Vendor.CLAUDE,
    )
    own_order = runnable("T-0001").model_copy(update={"routing": RoutingHint(self_run=True)})
    state = run.state.model_copy(
        update={
            "tasks": {
                "T-0009": busy,
                own_order.id: TaskRecord(spec=own_order, status=TaskStatus.READY, submitted_seq=3),
            }
        }
    )
    (draft,) = schedule(state, config)
    assert TaskDispatched.model_validate(draft.payload).task == "T-0001"


def test_running_self_run_orders_do_not_hold_back_executor_work(tmp_path: Path) -> None:
    config = with_limits(tmp_path, total=1)
    run = Run()
    run.mission()
    own_order = runnable("T-0001").model_copy(update={"routing": RoutingHint(self_run=True)})
    running = TaskRecord(
        spec=own_order, status=TaskStatus.RUNNING, submitted_seq=2, vendor=Vendor.CLAUDE
    )
    waiting = TaskRecord(spec=runnable("T-0002"), status=TaskStatus.READY, submitted_seq=3)
    state = run.state.model_copy(update={"tasks": {"T-0001": running, "T-0002": waiting}})
    (draft,) = schedule(state, config)
    assert TaskDispatched.model_validate(draft.payload).task == "T-0002"


def test_a_self_run_order_waits_when_nobody_commands(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    run = Run()
    run.mission(seat=False)
    state = ready_state(run, runnable(T).model_copy(update={"routing": RoutingHint(self_run=True)}))
    (draft,) = schedule(state, config)
    reason = TaskDeferred.model_validate(draft.payload).reason
    assert "nobody holds the command seat" in reason and "routing.self_run" in reason
