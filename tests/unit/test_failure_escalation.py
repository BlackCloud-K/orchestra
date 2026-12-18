"""T-059: only real failures climb the model ladder; review rework and other re-runs do not."""

from pathlib import Path

import pytest

from effects_support import load_policy, runnable
from orchestra.kernel.reducers import replay
from orchestra.kernel.reducers.state import KernelState, TaskStatus
from orchestra.kernel.scheduler import schedule
from orchestra.schemas.payloads import (
    InterruptReason,
    RetryBy,
    TaskAnswered,
    TaskDispatched,
    TaskInterrupted,
    TaskReady,
)
from orchestra.schemas.spec import TaskKind, TaskSpec

from support import COMMANDER, KERNEL, Run


def _run_with(task: str = "T-0001") -> Run:
    run = Run()
    run.mission()
    run.submit(runnable(task).model_copy(update={"kind": TaskKind.EXPLORE}))
    return run


def _rung(state: KernelState, tmp_path: Path, task: str = "T-0001") -> str:
    drafts = schedule(state, load_policy(tmp_path))
    dispatched = [TaskDispatched.model_validate(d.payload) for d in drafts]
    (found,) = [d for d in dispatched if d.task == task]
    return f"{found.model}/{found.effort}"


def test_a_failed_attempt_climbs_one_rung_only_when_the_commander_asks(tmp_path: Path) -> None:
    run = _run_with()
    run.drive("T-0001", TaskStatus.READY)
    first = _rung(run.state, tmp_path)
    run = _run_with()
    run.drive("T-0001", TaskStatus.FAILED)
    assert run.state.tasks["T-0001"].failures == 1
    run.do(TaskReady(task="T-0001", reason="again", retry=RetryBy.USER), actor=COMMANDER)
    assert run.state.tasks["T-0001"].failures == 1
    assert _rung(run.state, tmp_path) == first  # T-072: a plain retry keeps its tier
    run = _run_with()
    run.drive("T-0001", TaskStatus.FAILED)
    run.do(
        TaskReady(task="T-0001", reason="weak", retry=RetryBy.USER, escalate=True),
        actor=COMMANDER,
    )
    assert _rung(run.state, tmp_path) != first


@pytest.mark.parametrize(
    ("reason", "counted"),
    [
        (InterruptReason.TIMEOUT, 1),
        (InterruptReason.STALLED, 1),
        (InterruptReason.CRASHED, 1),
        (InterruptReason.TRANSIENT_ERROR, 1),
        (InterruptReason.USER_STOP, 0),
        (InterruptReason.KERNEL_RESTART, 0),
        (InterruptReason.REPO_NOT_READY, 0),
        (InterruptReason.RATE_LIMITED, 0),
    ],
)
def test_only_real_failures_are_counted(reason: InterruptReason, counted: int) -> None:
    run = _run_with()
    run.drive("T-0001", TaskStatus.RUNNING)
    run.do(TaskInterrupted(task="T-0001", reason=reason), actor=KERNEL, mission="M-0001")
    assert run.state.tasks["T-0001"].failures == counted


def test_a_rerun_after_an_answered_question_stays_on_its_rung(tmp_path: Path) -> None:
    run = _run_with()
    run.drive("T-0001", TaskStatus.READY)
    first = _rung(run.state, tmp_path)
    run = _run_with()
    run.drive("T-0001", TaskStatus.BLOCKED)
    run.do(TaskAnswered(task="T-0001", answer="yes"), actor=COMMANDER, mission="M-0001")
    record = run.state.tasks["T-0001"]
    assert record.status is TaskStatus.READY and record.attempts == 1 and record.failures == 0
    assert _rung(run.state, tmp_path) == first


def _fix_spec(original: TaskSpec) -> TaskSpec:
    return original.model_copy(
        update={"id": "T-0002", "fix_of": original.id, "continue_from": original.id}
    )


def test_a_review_fix_order_stays_on_the_rung_of_the_work_it_fixes(tmp_path: Path) -> None:
    clean = _run_with()
    clean.drive("T-0001", TaskStatus.VERIFIED)
    clean.submit(_fix_spec(clean.state.tasks["T-0001"].spec))
    assert clean.state.tasks["T-0002"].failures == 0

    failed = _run_with()
    failed.drive("T-0001", TaskStatus.FAILED)
    failed.do(
        TaskReady(task="T-0001", reason="again", retry=RetryBy.USER, escalate=True),
        actor=COMMANDER,
    )
    failed.submit(_fix_spec(failed.state.tasks["T-0001"].spec))
    # the fix inherits the rung the commander took the original up to, and adds none
    fix = failed.state.tasks["T-0002"]
    assert fix.failures == failed.state.tasks["T-0001"].failures == 1 and fix.attempts == 0
    assert fix.escalations == failed.state.tasks["T-0001"].escalations == 1
    assert replay(failed.events) == failed.state
