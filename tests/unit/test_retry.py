"""TSK-10, NFR-02: retrying interrupted and failed tasks, automatic retries, review cascade."""

from pathlib import Path

import pytest

from effects_support import load_policy
from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.retry import auto_retry_draft, auto_retry_reason, night_mode
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig, RetryConfig
from orchestra.schemas.mission import Mode
from orchestra.schemas.payloads import (
    BranchCreated,
    InterruptReason,
    MissionActivated,
    MissionCreated,
    RetryBy,
    ReviewRequested,
    TaskCancelled,
    TaskDispatched,
    TaskFailed,
    TaskInterrupted,
    TaskReady,
)
from orchestra.schemas.spec import ReviewPolicy, RoutingHint, TaskKind, TaskSpec, Tier

from support import COMMANDER, KERNEL, OTHER, USER, Run, mission_spec, step_payload, task_spec

S = TaskStatus
T = "T-0001"


def _run(status: S, *, spec: TaskSpec | None = None) -> Run:
    run = Run()
    run.mission()
    run.submit(spec or task_spec(T))
    run.drive(T, status)
    return run


def _retry(task: str = T, reason: str = "", by: RetryBy = RetryBy.USER) -> TaskReady:
    return TaskReady(task=task, reason=reason, retry=by)


def _dispatch(run: Run, task: str = T) -> None:
    route = TaskDispatched(task=task, vendor=Vendor.CODEX, model="sol", reason="again")
    run.do(route, actor=KERNEL)


def _drive_review(run: Run, task: str, *steps: str) -> None:
    """Move a review task along ``steps``, dispatched to a vendor other than its author's."""
    for name in ("queued", "dispatched", "accepted", "started", *steps):
        if name == "dispatched":
            route = TaskDispatched(task=task, vendor=Vendor.CLAUDE, model="opus", reason="r")
            run.do(route, actor=KERNEL)
        else:
            run.do(step_payload(run, task, name), actor=KERNEL)


def _review_spec(task: str, of: str) -> TaskSpec:
    return task_spec(task, checks=0).model_copy(
        update={"kind": TaskKind.REVIEW, "review_of": of, "review": ReviewPolicy.NONE}
    )


# ---------------------------------------------------------------------------- :retry


@pytest.mark.parametrize("status", [S.INTERRUPTED, S.FAILED])
def test_an_interrupted_or_failed_task_is_retried_with_its_reason(status: S) -> None:
    run = _run(status)
    run.do(_retry(reason="use the other parser"), actor=USER)
    record = run.state.tasks[T]
    assert record.status is S.READY
    assert record.retry_note == "use the other parser"
    assert record.auto_retries == 0

    _dispatch(run)
    record = run.state.tasks[T]
    assert record.retry_note is None  # moved into the attempt that starts now
    assert record.attempt_log[-1].retry == "use the other parser"
    assert record.attempt_log[0].retry is None


def test_a_retry_keeps_its_tier_unless_the_commander_asks_for_one_rung_up() -> None:
    """T-072: no escalation by default; ``escalate`` counts, once per request."""
    run = _run(S.FAILED)
    run.do(_retry(reason="same tier"), actor=USER)
    assert run.state.tasks[T].escalations == 0
    again = _run(S.FAILED)
    again.do(TaskReady(task=T, reason="weak", retry=RetryBy.USER, escalate=True), actor=USER)
    assert again.state.tasks[T].escalations == 1


def test_an_automatic_retry_never_escalates() -> None:
    run = _run(S.INTERRUPTED)
    run.do(TaskReady(task=T, reason="auto", retry=RetryBy.KERNEL), actor=KERNEL)
    assert run.state.tasks[T].escalations == 0


def test_a_retry_may_raise_the_max_tier_and_not_below_the_min_tier() -> None:
    spec = task_spec(T).model_copy(
        update={"routing": RoutingHint(min_tier=Tier.MID, max_tier=Tier.MID)}
    )
    run = _run(S.FAILED, spec=spec)
    error = run.reject(
        TaskReady(task=T, retry=RetryBy.USER, escalate=True, max_tier=Tier.LOW), actor=USER
    )
    assert error.code is RejectCode.INVALID_PAYLOAD and "min_tier" in error.reason
    run.do(TaskReady(task=T, retry=RetryBy.USER, escalate=True, max_tier=Tier.HIGH), actor=USER)
    assert run.state.tasks[T].spec.routing.max_tier is Tier.HIGH


def test_a_retry_without_a_reason_still_tells_the_executor_it_is_a_retry() -> None:
    run = _run(S.INTERRUPTED)
    run.do(_retry(), actor=USER)
    assert run.state.tasks[T].retry_note == "Retried by the user; no reason was given."


def test_retrying_a_failed_task_forgets_its_failed_delivery() -> None:
    run = _run(S.FAILED)
    assert run.state.tasks[T].report is not None
    run.do(_retry(reason="again"), actor=USER)
    record = run.state.tasks[T]
    assert (record.report, record.checks, record.delivery, record.end_reason) == (
        None,
        None,
        None,
        None,
    )


@pytest.mark.parametrize(
    "status",
    [S.READY, S.RUNNING, S.REPORTED, S.VERIFYING, S.VERIFIED, S.CANCELLED, S.PAUSED_QUOTA],
)
def test_other_states_refuse_a_retry_with_a_reason_and_a_next_step(status: S) -> None:
    run = _run(status)
    error = run.reject(_retry(), actor=USER)
    assert error.code is RejectCode.ILLEGAL_TRANSITION
    assert T in error.reason and str(status) in error.reason
    assert "only interrupted or failed" in error.reason


def test_a_failed_review_task_is_not_retried_itself() -> None:
    run = _run(S.VERIFYING, spec=task_spec(T, review=ReviewPolicy.REQUIRED))
    run.do(ReviewRequested(task=T), actor=KERNEL)
    run.submit(_review_spec("T-0002", T), actor=KERNEL)
    _drive_review(run, "T-0002")
    run.do(TaskFailed(task="T-0002", reason="no review.json"), actor=KERNEL)
    error = run.reject(_retry("T-0002"), actor=USER)
    assert "review that failed" in error.reason
    assert f"call review_request for {T}" in error.reason and "review_request" in error.hint


def test_a_failed_task_that_a_fix_continues_is_not_retried() -> None:
    run = _run(S.FAILED)
    fix = task_spec("T-0002").model_copy(update={"continue_from": T, "fix_of": T})
    run.submit(fix)
    error = run.reject(_retry(), actor=USER)
    assert "fix task" in error.reason


def test_the_commander_may_retry_but_another_session_may_not() -> None:
    run = _run(S.INTERRUPTED)
    assert run.reject(_retry(), actor=OTHER).code is RejectCode.NOT_AUTHORIZED
    run.do(_retry(), actor=COMMANDER)
    assert run.status(T) is S.READY


def test_a_superseded_task_is_not_retried() -> None:
    run = _run(S.INTERRUPTED)
    record = run.state.tasks[T].model_copy(update={"superseded": True})
    run.state = run.state.model_copy(update={"tasks": {T: record}})
    assert "superseded" in run.reject(_retry(), actor=USER).reason


def test_a_quota_ready_without_retry_still_follows_the_old_edge() -> None:
    run = _run(S.PAUSED_QUOTA)
    run.do(TaskReady(task=T, reason="Quota restored"), actor=KERNEL)
    assert run.state.tasks[T].retry_note is None
    assert run.status(T) is S.READY


# ---------------------------------------------------------------------------- automatic retries


def _running(mode: Mode, *, idempotent: bool) -> Run:
    run = Run()
    run.do(MissionCreated(spec=mission_spec(mode=mode)))
    run.do(BranchCreated(title="main line"), branch="B-01")
    run.do(MissionActivated())
    run.submit(task_spec(T).model_copy(update={"idempotent": idempotent}), actor=USER)
    run.drive(T, S.RUNNING)
    return run


def _interrupt(run: Run, reason: InterruptReason, detail: str = "the line dropped") -> None:
    run.do(TaskInterrupted(task=T, reason=reason, detail=detail), actor=KERNEL)


def test_a_transient_error_is_retried_automatically_once() -> None:
    run = _running(Mode.EXPLORE, idempotent=False)
    _interrupt(run, InterruptReason.TRANSIENT_ERROR)
    reason = auto_retry_reason(run.state, T, 1)
    assert reason is not None and "automatic retry 1 of 1" in reason and "line dropped" in reason

    draft = auto_retry_draft(run.state, T, 1)
    assert draft is not None
    run.do_draft(draft)
    record = run.state.tasks[T]
    assert (record.status, record.auto_retries) == (S.READY, 1)
    assert record.retry_note == reason

    _dispatch(run)
    _interrupt(run, InterruptReason.TRANSIENT_ERROR, "again")
    # The limit is used up: a person decides from here.
    assert auto_retry_reason(run.state, T, 1) is None
    assert auto_retry_draft(run.state, T, 1) is None


def test_a_user_retry_does_not_use_up_the_automatic_one() -> None:
    run = _running(Mode.EXPLORE, idempotent=False)
    _interrupt(run, InterruptReason.CRASHED)
    run.do(_retry(reason="try again"), actor=USER)
    _dispatch(run)
    _interrupt(run, InterruptReason.TRANSIENT_ERROR)
    assert auto_retry_reason(run.state, T, 1) is not None


def test_the_limit_comes_from_the_configuration() -> None:
    run = _running(Mode.EXPLORE, idempotent=False)
    _interrupt(run, InterruptReason.TRANSIENT_ERROR)
    assert auto_retry_reason(run.state, T, 0) is None
    assert auto_retry_reason(run.state, T, 2) is not None


@pytest.mark.parametrize(
    "reason",
    [
        InterruptReason.TIMEOUT,
        InterruptReason.STALLED,
        InterruptReason.CRASHED,
        InterruptReason.USER_STOP,
    ],
)
def test_other_reasons_are_never_retried_automatically(reason: InterruptReason) -> None:
    run = _running(Mode.NIGHT, idempotent=True)
    _interrupt(run, reason)
    assert auto_retry_reason(run.state, T, 5) is None


@pytest.mark.parametrize(
    ("mode", "idempotent", "retried"),
    [
        (Mode.NIGHT, True, True),
        (Mode.NIGHT, False, False),
        (Mode.EXPLORE, True, False),
        (Mode.COLLAB, True, False),
    ],
)
def test_a_restart_is_retried_only_at_night_and_only_if_idempotent(
    mode: Mode, idempotent: bool, retried: bool
) -> None:
    run = _running(mode, idempotent=idempotent)
    _interrupt(run, InterruptReason.KERNEL_RESTART)
    assert night_mode(run.state, T) is (mode is Mode.NIGHT)
    assert (auto_retry_reason(run.state, T, 1) is not None) is retried


def test_a_task_that_is_not_interrupted_is_not_retried() -> None:
    run = _running(Mode.NIGHT, idempotent=True)
    assert auto_retry_reason(run.state, T, 1) is None
    assert auto_retry_reason(run.state, "T-9999", 1) is None


# ---------------------------------------------------------------------------- cascade on cancel


def _chain() -> Run:
    """T-0001 delivered and under review by T-0002; T-0003 is a fix of it, T-0004 reviews that."""
    run = _run(S.VERIFYING, spec=task_spec(T, review=ReviewPolicy.REQUIRED))
    run.submit(_review_spec("T-0002", T), actor=KERNEL)
    fix = task_spec("T-0003").model_copy(update={"continue_from": T, "fix_of": T})
    run.submit(fix, actor=KERNEL)
    run.submit(_review_spec("T-0004", "T-0003"), actor=KERNEL)
    run.submit(task_spec("T-0005"), actor=KERNEL)  # unrelated
    return run


def test_cancelling_a_task_cancels_its_unfinished_reviews_and_fixes() -> None:
    run = _chain()
    _drive_review(run, "T-0002")
    run.do(TaskCancelled(task=T, reason="wrong direction"), actor=USER)
    assert [run.status(t) for t in (T, "T-0002", "T-0003", "T-0004")] == [S.CANCELLED] * 4
    assert "wrong direction" in str(run.state.tasks["T-0002"].end_reason)
    assert run.status("T-0005") is S.SUBMITTED  # unrelated work is left alone
    assert len([e for e in run.events if e.type.value == "task.cancelled"]) == 1


def test_a_finished_review_is_not_touched_by_the_cascade() -> None:
    run = _chain()
    _drive_review(run, "T-0002", "reported", "checks", "verified")
    run.do(TaskCancelled(task=T, reason="stop"), actor=USER)
    assert run.status("T-0002") is S.VERIFIED
    assert run.status("T-0003") is S.CANCELLED


def test_cancelling_a_fix_cancels_only_its_own_review() -> None:
    run = _chain()
    run.do(TaskCancelled(task="T-0003", reason="drop the fix"), actor=USER)
    assert run.status("T-0004") is S.CANCELLED
    assert run.status("T-0002") is S.SUBMITTED
    assert run.status(T) is S.VERIFYING


# ---------------------------------------------------------------------------- :review


def _under_review(*, in_flight: bool) -> Run:
    run = _run(S.VERIFYING, spec=task_spec(T, review=ReviewPolicy.REQUIRED))
    run.do(ReviewRequested(task=T), actor=KERNEL)
    run.submit(_review_spec("T-0002", T), actor=KERNEL)
    if not in_flight:
        run.do(TaskCancelled(task="T-0002", reason="reviewer left"), actor=USER)
    return run


def test_a_review_is_asked_again_without_using_a_round() -> None:
    run = _under_review(in_flight=False)
    assert run.state.tasks[T].review_round == 1
    run.do(ReviewRequested(task=T), actor=USER)
    assert run.state.tasks[T].review_round == 1


def test_a_review_that_is_still_running_cannot_be_asked_for_again() -> None:
    run = _under_review(in_flight=True)
    error = run.reject(ReviewRequested(task=T), actor=USER)
    assert "T-0002" in error.reason and "conclusion" in error.hint


def test_only_delivered_tasks_are_reviewed_whatever_their_review_policy() -> None:
    # T-063: the policy no longer matters; a verified task may be reviewed on request.
    verified = _run(S.VERIFIED, spec=task_spec(T, review=ReviewPolicy.NONE))
    verified.do(ReviewRequested(task=T), actor=USER)
    assert verified.state.tasks[T].review_pending
    running = _run(S.RUNNING, spec=task_spec(T, review=ReviewPolicy.REQUIRED))
    error = running.reject(ReviewRequested(task=T), actor=USER)
    assert "verified task" in error.reason


def test_a_reviewed_task_may_be_reviewed_again_on_request() -> None:
    run = _run(S.VERIFIED, spec=task_spec(T))
    record = run.state.tasks[T].model_copy(
        update={"review_pending": False, "review_verdict": "request_changes", "review_round": 1}
    )
    run.state = run.state.model_copy(update={"tasks": {**run.state.tasks, T: record}})
    run.do(ReviewRequested(task=T), actor=USER)  # a second opinion; no refusal for a verdict
    assert run.state.tasks[T].review_round == 2


def test_an_old_ready_event_without_the_retry_field_replays() -> None:
    event = TaskReady.model_validate({"task": T, "reason": "Quota restored"})
    assert event.retry is None


def test_a_config_without_a_retry_section_keeps_loading_with_one_automatic_retry(
    tmp_path: Path,
) -> None:
    config = load_policy(tmp_path).global_config
    assert config.retry.max_auto == 1 and config.timeouts.stall_minutes == 15
    data = config.model_dump(mode="json", exclude={"retry"})
    assert GlobalConfig.model_validate(data).retry == RetryConfig()
