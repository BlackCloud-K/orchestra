"""WP2.13: the integration events in the reducer, the pure rules and their use by the scheduler."""

from pathlib import Path

from effects_support import load_policy, runnable
from orchestra.kernel.integration import (
    build_conflict_spec,
    conflict_task_of,
    needs_merge,
    pending_upstream,
    wait_reason,
)
from orchestra.kernel.recovery import plan_recovery
from orchestra.kernel.reducers import KernelState, replay
from orchestra.kernel.reducers.errors import RejectCode
from orchestra.kernel.reducers.state import IntegrationStatus, TaskStatus
from orchestra.kernel.scheduler import schedule
from orchestra.kernel.views import task_detail, task_summary
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import (
    IntegrationConflict,
    IntegrationMerged,
    IntegrationRequested,
    TaskChecksCompleted,
    TaskDeferred,
    TaskDispatched,
    TaskSubmitted,
    TaskVerified,
    typed_draft,
)
from orchestra.schemas.report import DeliveryAudit
from orchestra.schemas.spec import ReviewPolicy, TaskKind

from support import COMMANDER, KERNEL, OTHER, Run, checks, step_payload, task_spec

T1, T2, T3, T4 = "T-0001", "T-0002", "T-0003", "T-0004"


def verified(run: Run, task: str, *files: str, upstream: tuple[str, ...] = ()) -> None:
    """Submit ``task`` and verify it with a delivery that changed ``files``."""
    spec = runnable(task, upstream=upstream)
    run.submit(spec)
    run.drive(task, TaskStatus.REPORTED)
    audit = DeliveryAudit(actual_files=files)
    run.do(TaskChecksCompleted(checks=checks(task, spec), delivery=audit), actor=KERNEL)
    run.do(TaskVerified(task=task), actor=KERNEL)


def mission() -> Run:
    run = Run()
    run.mission()
    return run


def test_only_a_verified_task_can_be_merged_once() -> None:
    run = mission()
    run.submit(runnable(T1))
    early = run.reject(IntegrationRequested(task=T1), actor=KERNEL)
    assert early.code is RejectCode.NOT_VERIFIABLE and "submitted" in early.reason
    run.drive(T1, TaskStatus.VERIFIED)

    run.do(IntegrationRequested(task=T1), actor=KERNEL)
    assert run.state.tasks[T1].integration is IntegrationStatus.REQUESTED
    run.do(IntegrationRequested(task=T1), actor=KERNEL)  # a repeat asks again (a failed merge)
    run.do(IntegrationMerged(task=T1, commit="abc123"), actor=KERNEL)
    record = run.state.tasks[T1]
    assert record.integration is IntegrationStatus.MERGED and record.merge_commit == "abc123"

    again = run.reject(IntegrationRequested(task=T1), actor=KERNEL)
    assert again.code is RejectCode.DUPLICATE and "abc123" in again.reason
    stray = run.reject(IntegrationMerged(task=T1, commit="def456"), actor=KERNEL)
    assert stray.code is RejectCode.ILLEGAL_TRANSITION and stray.hint


def test_a_review_task_and_a_stranger_are_refused() -> None:
    run = mission()
    run.submit(runnable(T1))
    run.drive(T1, TaskStatus.VERIFIED)
    denied = run.reject(IntegrationRequested(task=T1), actor=OTHER)
    assert denied.code is RejectCode.NOT_AUTHORIZED
    run.do(IntegrationRequested(task=T1), actor=COMMANDER)

    review = task_spec(T2, kind=TaskKind.REVIEW, checks=0, review=ReviewPolicy.NONE).model_copy(
        update={"review_of": T1}
    )
    run.submit(review)
    run.drive(T2, TaskStatus.READY)
    run.do(
        TaskDispatched(task=T2, vendor=Vendor.CLAUDE, model="sonnet", reason="another vendor"),
        actor=KERNEL,
    )
    for step in ("accepted", "started", "reported", "checks", "verified"):
        run.do(step_payload(run, T2, step), actor=KERNEL)
    refused = run.reject(IntegrationRequested(task=T2), actor=KERNEL)
    assert "review" in refused.reason and T1 in refused.hint


def test_a_conflict_names_its_task_and_the_conflict_task_merges_both() -> None:
    run = mission()
    verified(run, T1, "a.py")
    run.do(IntegrationRequested(task=T1), actor=KERNEL)
    plain = run.state.tasks[T1]
    spec = build_conflict_spec(run.state, plain, T2, ("a.py",))
    assert spec.kind is TaskKind.CONFLICT and spec.continue_from == T1
    run.submit(spec, actor=KERNEL)
    # A conflict that names a task of another kind is refused.
    run.submit(runnable(T3))
    bad = run.reject(
        IntegrationConflict(task=T1, files=("a.py",), resolution_task=T3), actor=KERNEL
    )
    assert bad.code is RejectCode.INVALID_PAYLOAD

    run.do(IntegrationConflict(task=T1, files=("a.py",), resolution_task=T2), actor=KERNEL)
    record = run.state.tasks[T1]
    assert (record.integration, record.conflict_files, record.conflict_task) == (
        IntegrationStatus.CONFLICT,
        ("a.py",),
        T2,
    )
    assert conflict_task_of(run.state, T1) is not None
    waiting = run.reject(IntegrationRequested(task=T1), actor=KERNEL)
    assert T2 in waiting.reason

    run.drive(T2, TaskStatus.VERIFIED)
    run.do(IntegrationRequested(task=T2), actor=KERNEL)
    run.do(IntegrationMerged(task=T2, commit="c0ffee"), actor=KERNEL)
    merged = run.state.tasks[T1]
    assert merged.integration is IntegrationStatus.MERGED and merged.merge_commit == "c0ffee"
    assert merged.conflict_task == T2


def test_a_conflict_whose_task_died_can_be_merged_again() -> None:
    run = mission()
    verified(run, T1, "a.py")
    run.do(IntegrationRequested(task=T1), actor=KERNEL)
    run.do(IntegrationConflict(task=T1, reason="could not merge: disk full"), actor=KERNEL)
    record = run.state.tasks[T1]
    assert record.integration is IntegrationStatus.CONFLICT
    assert record.integration_note == "could not merge: disk full"
    assert record.conflict_files == () and record.conflict_task is None
    run.do(IntegrationRequested(task=T1), actor=KERNEL)  # nothing resolves it: try again
    assert run.state.tasks[T1].integration is IntegrationStatus.REQUESTED
    assert run.state.tasks[T1].integration_note is None


def test_an_old_state_without_integration_fields_still_loads() -> None:
    run = mission()
    verified(run, T1, "a.py")
    dumped = run.state.model_dump(mode="json")
    for task in dumped["tasks"].values():
        for name in ("integration", "merge_commit", "conflict_files", "conflict_task"):
            task.pop(name)
        task.pop("integration_note")
    restored = KernelState.model_validate(dumped)
    assert restored.tasks[T1].integration is None
    assert replay(run.events) == run.state


# ---------------------------------------------------------------------------- pure rules


def test_what_needs_merging_and_what_a_downstream_waits_for() -> None:
    run = mission()
    verified(run, T1, "a.py")
    verified(run, T2)  # a task that changed nothing
    run.submit(runnable(T3, upstream=(T1, T2)))
    state = run.state
    assert needs_merge(state.tasks[T1]) and not needs_merge(state.tasks[T2])
    downstream = state.tasks[T3]
    assert pending_upstream(state, downstream) == (T1,)
    text = wait_reason(state, downstream, auto=False) or ""
    assert "T-0001 is verified but not merged" in text and "orchestra integrate T-0001" in text
    auto = wait_reason(state, downstream, auto=True) or ""
    assert "orchestra integrate" not in auto.split("Run")[0] and "T-0001" in auto

    run.do(IntegrationRequested(task=T1), actor=KERNEL)
    assert "T-0001 is being merged" in (
        wait_reason(run.state, run.state.tasks[T3], auto=False) or ""
    )
    run.do(IntegrationMerged(task=T1, commit="abc"), actor=KERNEL)
    assert wait_reason(run.state, run.state.tasks[T3], auto=False) is None


def test_a_downstream_waits_for_the_fix_of_its_upstream() -> None:
    run = mission()
    verified(run, T1, "a.py")
    run.do(IntegrationRequested(task=T1), actor=KERNEL)
    run.do(IntegrationMerged(task=T1, commit="abc"), actor=KERNEL)
    fix = runnable(T2).model_copy(update={"fix_of": T1, "continue_from": T1})
    run.submit(fix)
    run.submit(runnable(T3, upstream=(T1,)))
    reason = wait_reason(run.state, run.state.tasks[T3], auto=True) or ""
    assert "T-0002 is still submitted" in reason


def test_the_conflict_spec_carries_both_sides() -> None:
    run = mission()
    verified(run, T1, "shared.py")
    run.do(IntegrationRequested(task=T1), actor=KERNEL)
    run.do(IntegrationMerged(task=T1, commit="abc"), actor=KERNEL)
    verified(run, T2, "shared.py", "own.py")
    spec = build_conflict_spec(run.state, run.state.tasks[T2], T3, ("shared.py",))
    assert spec.id == T3 and spec.checks == run.state.tasks[T2].spec.checks
    assert spec.routing.pin_vendor is run.state.tasks[T2].vendor
    assert "- shared.py" in spec.objective
    assert "T-0001 (work T-0001) changed shared.py" in spec.objective
    assert "Do not run `git commit`" in spec.objective
    assert spec.review is ReviewPolicy.NONE


# ---------------------------------------------------------------------------- scheduler


def test_the_scheduler_defers_a_downstream_until_its_upstream_is_merged(tmp_path: Path) -> None:
    configs = load_policy(tmp_path)
    run = mission()
    verified(run, T1, "a.py")
    run.submit(runnable(T2, upstream=(T1,)))
    run.drive(T2, TaskStatus.READY)
    state = run.state
    assert state.tasks[T2].status is TaskStatus.READY
    (draft,) = schedule(state, configs)
    deferred = TaskDeferred.model_validate(draft.payload)
    assert "orchestra integrate T-0001" in deferred.reason

    automatic = configs.model_copy(
        update={
            "global_config": configs.global_config.model_copy(
                update={
                    "integration": configs.global_config.integration.model_copy(
                        update={"auto_on_verified": True}
                    )
                }
            )
        }
    )
    (auto_draft,) = schedule(state, automatic)
    assert "orchestra integrate" not in TaskDeferred.model_validate(auto_draft.payload).reason

    run.do(IntegrationRequested(task=T1), actor=KERNEL)
    run.do(IntegrationMerged(task=T1, commit="abc"), actor=KERNEL)
    (dispatch,) = schedule(run.state, configs)
    assert TaskDispatched.model_validate(dispatch.payload).task == T2


# ---------------------------------------------------------------------------- views


def test_views_show_where_a_merge_stands() -> None:
    run = mission()
    verified(run, T1, "a.py")
    assert task_summary(run.state.tasks[T1]).integration is None
    run.do(IntegrationRequested(task=T1), actor=KERNEL)
    run.do(
        IntegrationConflict(task=T1, files=("a.py",), reason="", resolution_task=None), actor=KERNEL
    )
    detail = task_detail(run.state.tasks[T1])
    assert detail.summary.integration == "conflict" and detail.conflict_files == ("a.py",)
    assert detail.integration_note is None and detail.merge_commit is None


def test_the_default_config_keeps_automatic_merging_off(tmp_path: Path) -> None:
    assert load_policy(tmp_path).global_config.integration.auto_on_verified is False


# ---------------------------------------------------------------------------- recovery


def test_recovery_finishes_a_merge_that_was_asked_for_and_not_answered() -> None:
    run = mission()
    verified(run, T1, "a.py")
    verified(run, T2, "b.py")
    run.do(IntegrationRequested(task=T1), actor=KERNEL)
    pending = plan_recovery(run.state, run.events).pending
    # T-0001 owes its merge; T-0002 owes the (configuration-dependent) automatic request.
    assert [(e.type, e.payload["task"]) for e in pending] == [
        (EventType.TASK_VERIFIED, T2),
        (EventType.INTEGRATION_REQUESTED, T1),
    ]

    request = run.events[-1]
    run.do_draft(
        typed_draft(
            IntegrationMerged(task=T1, commit="abc"),
            actor=KERNEL,
            mission="M-0001",
            causation=request.id,
        )
    )
    after = plan_recovery(run.state, run.events).pending
    assert [(e.type, e.payload["task"]) for e in after] == [(EventType.TASK_VERIFIED, T2)]


def test_a_conflict_task_does_not_answer_the_merge_request() -> None:
    run = mission()
    verified(run, T1, "a.py")
    request = run.do(IntegrationRequested(task=T1), actor=KERNEL) and run.events[-1]
    spec = build_conflict_spec(run.state, run.state.tasks[T1], T2, ("a.py",))
    run.do_draft(
        typed_draft(TaskSubmitted(spec=spec), actor=KERNEL, mission="M-0001", causation=request.id)
    )
    assert request.id not in plan_recovery(run.state, run.events).resolved
