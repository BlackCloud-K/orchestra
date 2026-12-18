"""Work order state machine (architecture.md 4.6, TSK-02): every legal edge, illegal ones."""

import pytest

from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.reducers.tasks import (
    AUTO_EDGES,
    EDGES,
    NON_TERMINAL,
    TASK_EDGES,
    TERMINAL,
    Edge,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import (
    ApprovalResolved,
    ConsentChannel,
    DecisionSuperseded,
    Disposition,
    InterruptReason,
    JobStarted,
    MissionAbandoned,
    MissionActivated,
    MissionCompleted,
    MissionPaused,
    Payload,
    RetryBy,
    ReviewCompleted,
    ReviewRequested,
    TaskAnswered,
    TaskCancelled,
    TaskChecksCompleted,
    TaskCostAttributed,
    TaskDeferred,
    TaskDelivered,
    TaskDispatched,
    TaskInterrupted,
    TaskProgress,
    TaskQueued,
    TaskReady,
    TaskReworkFlagged,
    TaskSteered,
    TaskSubmitted,
    TaskVerified,
    UserConsent,
)
from orchestra.schemas.spec import ReviewPolicy, SupersedeAction, TaskKind, TaskSpec

from support import (
    COMMANDER,
    KERNEL,
    OTHER,
    USER,
    Run,
    checks,
    decision,
    step_payload,
    task_spec,
)

S = TaskStatus
T = "T-0001"
UP = "T-0099"
DRIVABLE = [s for s in S if s is not S.QUEUED]  # queued never rests (settled in-event)


def _setup(source: S, *, approval: bool = False, self_run: bool = False) -> Run:
    run = Run()
    run.mission()
    ref = run.decide()
    run.submit(task_spec(UP))
    upstream = (UP,) if source is S.WAITING_DEPS else ()
    spec = task_spec(T, decision=ref, upstream=upstream)
    if self_run:  # the commander does it itself (T-071)
        spec = spec.model_copy(
            update={"routing": spec.routing.model_copy(update={"self_run": True})}
        )
    run.submit(spec)
    run.drive(T, source, approval=approval)
    return run


def _payload(run: Run, trigger: str) -> Payload:  # noqa: PLR0911, PLR0912
    old = decision().ref
    replacement = decision("D-0001", 2, supersedes=old)
    match trigger:
        case "task.ready":
            return TaskReady(task=T, reason="retry")
        case "task.ready:retry":
            return TaskReady(task=T, reason="retry", retry=RetryBy.USER)
        case "task.deferred":
            return TaskDeferred(task=T, reason="codex at its concurrency limit")
        case "task.progress":
            return TaskProgress(task=T, text="editing loader.py")
        case "task.delivered":
            return TaskDelivered(task=T, summary="done by the commander")
        case "task.steered":
            live = run.status(T) in {S.ACCEPTED, S.RUNNING}  # no turn to join otherwise
            return TaskSteered(task=T, text="also cover empty input", queued=not live)
        case "task.interrupted":
            return TaskInterrupted(task=T, reason=InterruptReason.TIMEOUT)
        case "task.answered":
            return TaskAnswered(task=T, answer="use loader.py")
        case "review.requested":
            return ReviewRequested(task=T)
        case "review.completed":
            return ReviewCompleted(task=T, review_task=UP, verdict="approve")
        case "task.cost_attributed":
            return TaskCostAttributed(
                task=T, vendor=Vendor.CODEX, input_tokens=10, output_tokens=5, quota_pct=0.5
            )
        case "task.rework_flagged":
            return TaskReworkFlagged(task=T, reason="redo with caching")
        case "job.started":
            return JobStarted(
                job="J-0001", task=T, name="train", cmd="python train.py", log_path="log.txt"
            )
        case "approval.resolved:approved" | "approval.resolved:rejected":
            return ApprovalResolved(
                approval="A-0001",
                approved=trigger.endswith(":approved"),
                consent=UserConsent(channel=ConsentChannel.CONSOLE),
            )
        case "decision.superseded:stop":
            return DecisionSuperseded(
                record=replacement,
                dispositions=(Disposition(task=T, action=SupersedeAction.STOP),),
            )
        case "decision.superseded:finish":
            return DecisionSuperseded(
                record=replacement,
                dispositions=(Disposition(task=T, action=SupersedeAction.FINISH),),
            )
        case "decision.superseded:cancel" | "decision.superseded:mark":
            return DecisionSuperseded(record=replacement)
        case "mission.abandoned":
            return MissionAbandoned(reason="direction dropped")
        case "mission.completed":
            return MissionCompleted()
        case _:
            step = {
                "task.interrupted:rate_limited": "rate_limited",
                "task.checks_completed": "checks",
                "approval.requested": "approval",
            }.get(trigger, trigger.removeprefix("task."))
            return step_payload(run, T, step)


def _legal_cases() -> list[tuple[str, S]]:
    return [(e.trigger, s) for e in TASK_EDGES for s in sorted(e.sources) if s is not S.QUEUED]


@pytest.mark.parametrize(("trigger", "source"), _legal_cases())
def test_every_legal_transition(trigger: str, source: S) -> None:
    approval = trigger.startswith("approval.resolved") or (
        trigger == "decision.superseded:cancel" and source is S.BLOCKED
    )
    run = _setup(source, approval=approval, self_run=trigger == "task.delivered")
    if trigger == "review.completed":
        run.do(ReviewRequested(task=T), actor=KERNEL)
    actor = (
        COMMANDER
        if trigger.startswith(("decision.", "mission.")) or trigger == "task.delivered"
        else KERNEL
    )
    if trigger.startswith("approval.resolved"):
        actor = USER  # a click in the console
    run.do(_payload(run, trigger), actor=actor)

    target = EDGES[trigger].target
    expected = source if target is None else target
    if expected is S.QUEUED:  # settled within the same event: no upstream, so ready
        expected = S.READY
    assert run.status(T) is expected


def _illegal_cases() -> list[tuple[str, S]]:
    checked = [
        e
        for e in TASK_EDGES
        if e.trigger.startswith(("task.", "review.", "job.", "approval.requested"))
    ]
    return [(e.trigger, s) for e in checked for s in DRIVABLE if s not in e.sources]


@pytest.mark.parametrize(("trigger", "source"), _illegal_cases())
def test_every_illegal_transition_is_rejected_with_a_reason(trigger: str, source: S) -> None:
    run = _setup(source)
    error = run.reject(_payload(run, trigger), actor=KERNEL)
    assert error.code is RejectCode.ILLEGAL_TRANSITION
    assert T in error.reason
    assert str(source) in error.reason


# ---------------------------------------------------------------------------- table shape


def test_terminal_states_never_move() -> None:
    for edge in TASK_EDGES:
        if edge.sources & TERMINAL:
            # The one exit is an explicit retry of a failed task (TSK-10).
            retry = edge.trigger == "task.ready:retry"
            allowed = retry and edge.sources & TERMINAL == frozenset({S.FAILED})
            assert edge.target is None or allowed, edge


def test_cancel_reaches_cancelled_from_every_non_terminal_state() -> None:
    assert EDGES["task.cancelled"] == Edge("task.cancelled", NON_TERMINAL, S.CANCELLED)


def test_every_state_is_reachable_and_queued_is_only_transient() -> None:
    targets = {e.target for e in TASK_EDGES} | {a.target for a in AUTO_EDGES} | {S.SUBMITTED}
    assert targets - {None} == set(S)
    into_queued = {e.trigger for e in TASK_EDGES if e.target is S.QUEUED}
    assert into_queued == {"task.queued", "approval.resolved:approved"}  # both settle in-event


def test_markers_are_not_states() -> None:
    assert "superseded" not in {s.value for s in S}
    assert "rework" not in {s.value for s in S}


# ---------------------------------------------------------------------------- guards


def test_dependencies_release_downstream_in_the_same_event() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.submit(task_spec("T-0002", upstream=("T-0001",)))
    run.submit(task_spec("T-0003", upstream=("T-0001", "T-0002")))
    run.do(TaskQueued(task="T-0002"), actor=KERNEL)
    run.do(TaskQueued(task="T-0003"), actor=KERNEL)
    assert run.status("T-0002") is S.WAITING_DEPS
    run.drive("T-0001", S.VERIFIED)
    assert run.status("T-0002") is S.READY
    assert run.status("T-0003") is S.WAITING_DEPS


def test_failed_upstream_keeps_downstream_waiting() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.submit(task_spec("T-0002", upstream=("T-0001",)))
    run.drive("T-0002", S.WAITING_DEPS)
    run.drive("T-0001", S.FAILED)
    assert run.status("T-0002") is S.WAITING_DEPS


def test_verified_requires_passing_checks() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T))
    run.drive(T, S.REPORTED)
    spec = run.state.tasks[T].spec
    run.do(TaskChecksCompleted(checks=checks(T, spec, passed=False)), actor=KERNEL)
    error = run.reject(TaskVerified(task=T), actor=KERNEL)
    assert error.code is RejectCode.NOT_VERIFIABLE


def test_checks_must_match_the_spec() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T, checks=2))
    run.drive(T, S.REPORTED)
    wrong = checks(T, task_spec(T, checks=1))
    assert run.reject(TaskChecksCompleted(checks=wrong), actor=KERNEL).code is (
        RejectCode.INVALID_PAYLOAD
    )


@pytest.mark.parametrize("policy", [ReviewPolicy.REQUIRED, ReviewPolicy.AUTO])
def test_review_does_not_gate_verification(policy: ReviewPolicy) -> None:
    """T-063 (REV-01): passing checks are all that verifies a task; no review is awaited."""
    run = Run()
    run.mission()
    checks_count = 1 if policy is ReviewPolicy.REQUIRED else 0
    run.submit(task_spec(T, checks=checks_count, review=policy, kind=TaskKind.RESEARCH))
    run.drive(T, S.VERIFYING)
    run.do(TaskVerified(task=T), actor=KERNEL)
    assert run.status(T) is S.VERIFIED
    assert not run.state.tasks[T].review_pending


def test_a_conclusion_arrives_on_a_verified_task_without_moving_it() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0002", checks=1))
    run.submit(task_spec(T, checks=1))
    run.drive(T, S.VERIFIED)
    run.do(ReviewRequested(task=T), actor=KERNEL)
    assert run.state.tasks[T].review_pending and run.status(T) is S.VERIFIED
    run.do(ReviewCompleted(task=T, review_task="T-0002", verdict="request_changes"), actor=KERNEL)
    assert run.status(T) is S.VERIFIED and not run.state.tasks[T].review_pending


def test_paused_mission_rejects_submission_and_dispatch_but_running_work_continues() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.submit(task_spec("T-0002"))
    run.drive("T-0001", S.RUNNING)
    run.drive("T-0002", S.READY)
    run.do(MissionPaused(reason="lunch"), actor=COMMANDER)

    dispatch = TaskDispatched(task="T-0002", vendor=Vendor.CODEX, model="sol", reason="x")
    assert run.reject(dispatch, actor=KERNEL).code is RejectCode.MISSION_NOT_ACTIVE
    submit = TaskSubmitted(spec=task_spec("T-0003"))
    assert run.reject(submit, actor=COMMANDER).code is RejectCode.MISSION_NOT_ACTIVE
    run.do(TaskProgress(task="T-0001", text="still going"), actor=KERNEL)
    run.do(MissionActivated(), actor=COMMANDER)
    run.do(dispatch, actor=KERNEL)
    assert run.status("T-0002") is S.DISPATCHED


def test_dispatch_counts_attempts_and_records_the_route() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T))
    run.drive(T, S.INTERRUPTED)
    assert run.state.tasks[T].interrupt_reason is InterruptReason.CRASHED
    run.do(TaskReady(task=T, reason="retry"), actor=KERNEL)
    run.do(TaskDispatched(task=T, vendor=Vendor.CLAUDE, model="opus", reason="r"), actor=KERNEL)
    task = run.state.tasks[T]
    assert (task.attempts, task.vendor, task.model, task.interrupt_reason) == (
        2,
        Vendor.CLAUDE,
        "opus",
        None,
    )


def test_deferral_reason_is_recorded_and_cleared_on_dispatch() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T))
    run.drive(T, S.READY)
    run.do(TaskDeferred(task=T, reason="quota"), actor=KERNEL)
    assert run.state.tasks[T].deferred_reason == "quota"
    run.do(TaskDispatched(task=T, vendor=Vendor.CODEX, model="sol", reason="r"), actor=KERNEL)
    assert run.state.tasks[T].deferred_reason is None


def test_cost_accumulates_and_is_allowed_after_the_end() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T))
    run.drive(T, S.VERIFIED)
    for _ in range(2):
        run.do(
            TaskCostAttributed(
                task=T, vendor=Vendor.CODEX, input_tokens=100, cached_tokens=50, output_tokens=7
            ),
            actor=KERNEL,
        )
    cost = run.state.tasks[T].cost
    assert (cost.input_tokens, cost.cached_tokens, cost.output_tokens, cost.quota_pct) == (
        200,
        100,
        14,
        0.0,
    )
    assert run.status(T) is S.VERIFIED


def test_rework_marks_without_changing_state() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T))
    run.submit(task_spec("T-0002"))
    run.drive(T, S.VERIFIED)
    run.do(TaskReworkFlagged(task=T, reason="wrong cache key", by_task="T-0002"), actor=KERNEL)
    assert run.state.tasks[T].rework
    assert run.status(T) is S.VERIFIED
    bad = TaskReworkFlagged(task=T, reason="x", by_task="T-0404")
    assert run.reject(bad, actor=KERNEL).code is RejectCode.UNKNOWN_OBJECT


def test_answer_cannot_release_an_approval_hold() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T))
    run.drive(T, S.BLOCKED, approval=True)
    error = run.reject(TaskAnswered(task=T, answer="go"), actor=KERNEL)
    assert error.code is RejectCode.ILLEGAL_TRANSITION
    assert "A-0001" in error.reason


def test_unknown_task_and_wrong_mission_are_rejected() -> None:
    run = Run()
    run.mission()
    run.mission("M-0002", activate=False)
    run.submit(task_spec(T))
    assert run.reject(TaskQueued(task="T-0404"), actor=KERNEL).code is RejectCode.UNKNOWN_OBJECT
    wrong = run.reject(TaskQueued(task=T), actor=KERNEL, mission="M-0002")
    assert wrong.code is RejectCode.MISSING_SCOPE
    nowhere = run.reject(TaskQueued(task=T), actor=KERNEL, mission=None)
    assert nowhere.code is RejectCode.MISSING_SCOPE


def test_submission_checks_references() -> None:
    run = Run()
    run.mission()
    run.mission("M-0002", activate=False, seat=False)
    run.submit(task_spec(T))

    def code(spec: TaskSpec, *, mission: str = "M-0001", branch: str | None = None) -> RejectCode:
        payload = TaskSubmitted(spec=spec)
        return run.reject(payload, actor=COMMANDER, mission=mission, branch=branch).code

    new = "T-0002"
    assert code(task_spec(new), mission="M-0002") is RejectCode.MISSING_SCOPE
    assert code(task_spec(new), branch="B-02") is RejectCode.MISSING_SCOPE
    assert code(task_spec(new, branch="B-09")) is RejectCode.UNKNOWN_OBJECT
    assert code(task_spec(new, upstream=("T-0404",))) is RejectCode.UNKNOWN_OBJECT
    assert code(task_spec(new, decision=decision("D-0404").ref)) is RejectCode.UNKNOWN_OBJECT
    duplicate = run.reject(TaskSubmitted(spec=task_spec(T)), actor=COMMANDER)
    assert duplicate.code is RejectCode.DUPLICATE
    not_owner = run.reject(TaskSubmitted(spec=task_spec("T-0002")), actor=OTHER)
    assert not_owner.code is RejectCode.NOT_AUTHORIZED


def test_submission_rejected_while_mission_is_a_draft() -> None:
    run = Run()
    run.mission(activate=False)
    error = run.reject(TaskSubmitted(spec=task_spec(T)), actor=COMMANDER)
    assert error.code is RejectCode.MISSION_NOT_ACTIVE


def test_cancel_records_reason() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T))
    run.drive(T, S.RUNNING)
    run.do(TaskCancelled(task=T, reason="user stop"), actor=COMMANDER)
    assert run.state.tasks[T].end_reason == "user stop"
    assert run.status(T) is S.CANCELLED
