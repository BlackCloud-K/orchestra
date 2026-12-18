"""WP2.8, T-063: the review schemas, the pure rules of the advisory review and its reducers."""

import json
from pathlib import Path
from typing import Literal

import pytest
from pydantic import ValidationError

from orchestra.kernel.effects.artifacts import read_review
from orchestra.kernel.reducers import KernelState, replay
from orchestra.kernel.reducers.errors import RejectCode
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.review import (
    DIFF_FILE,
    build_review_spec,
    needs_review_task,
    next_task_id,
    review_report,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import (
    ReviewCompleted,
    ReviewRequested,
    TaskAccepted,
    TaskBlocked,
    TaskDispatched,
    TaskFailed,
    TaskQueued,
    TaskStarted,
    TaskSubmitted,
    TaskVerified,
    parse_payload,
)
from orchestra.schemas.review import ReviewFinding, ReviewReport, Severity
from orchestra.schemas.spec import ReviewPolicy, RoutingHint, TaskKind, TaskSpec, Tier

from support import COMMANDER, KERNEL, OTHER, USER, Run, step_payload, task_spec

AUTHOR = "T-0001"
FINDING = ReviewFinding(
    severity=Severity.MAJOR,
    file="src/app.py",
    line=7,
    issue="Empty input crashes.",
    suggestion="Return early.",
)
REQUIRED = ReviewPolicy.REQUIRED


def started(
    run: Run,
    task: str = AUTHOR,
    *,
    policy: ReviewPolicy = REQUIRED,
    status: TaskStatus = TaskStatus.VERIFIED,
) -> None:
    """A mission with ``task`` delivered by codex, its checks passed, at ``status``."""
    if not run.state.missions:
        run.mission()
    run.submit(task_spec(task, review=policy))
    run.drive(task, status)


def request(run: Run, task: str = AUTHOR, *, vendor: Vendor | None = None) -> str:
    """The commander asks for a review; the kernel submits the review task. Returns its id."""
    run.do(ReviewRequested(task=task, vendor=vendor), actor=USER)
    spec = build_review_spec(run.state.tasks[task], next_task_id(run.state.tasks), vendor)
    run.do(TaskSubmitted(spec=spec), actor=KERNEL)
    run.do(TaskQueued(task=spec.id), actor=KERNEL)
    return spec.id


def dispatch_review(run: Run, review: str, *, vendor: Vendor = Vendor.CLAUDE) -> None:
    route = TaskDispatched(task=review, vendor=vendor, model="sonnet", reason="review")
    run.do(route, actor=KERNEL)


def finish_review_task(run: Run, review: str) -> None:
    """Run a dispatched review task to ``verified`` the way the kernel's effects do."""
    for name in ("accepted", "started", "reported", "checks", "verified"):
        run.do(step_payload(run, review, name), actor=KERNEL)


def finish_review(
    run: Run,
    task: str,
    review: str,
    verdict: Literal["approve", "request_changes"],
    *,
    findings: tuple[ReviewFinding, ...] = (),
) -> None:
    """Dispatch the review task to claude and record its verdict on ``task``."""
    dispatch_review(run, review)
    run.do(
        ReviewCompleted(task=task, review_task=review, verdict=verdict, findings=findings),
        actor=KERNEL,
    )


# ---------------------------------------------------------------------------- schemas


def test_review_json_round_trips_and_names_the_problem() -> None:
    text = json.dumps(
        {
            "verdict": "request_changes",
            "findings": [
                {
                    "severity": "critical",
                    "file": "a.py",
                    "line": 3,
                    "issue": "Boom",
                    "suggestion": "Fix",
                }
            ],
        }
    )
    report = ReviewReport.model_validate_json(text)
    assert report.findings[0].render() == "[critical] a.py:3 Boom Suggestion: Fix"
    assert ReviewReport.model_validate_json(report.model_dump_json()) == report
    assert ReviewFinding(severity=Severity.NIT, issue="Style").render() == "[nit] Style"
    assert ReviewReport(verdict="approve").findings == ()


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"verdict": "approve", "extra": 1}, "extra"),
        ({"verdict": "maybe"}, "verdict"),
        ({"verdict": "request_changes"}, "at least one finding"),
        (
            {"verdict": "approve", "findings": [{"severity": "major", "line": 3, "issue": "x"}]},
            "must also name its 'file'",
        ),
        (
            {
                "verdict": "approve",
                "findings": [{"severity": "major", "file": "a", "line": 0, "issue": "x"}],
            },
            "counts from 1",
        ),
        ({"verdict": "approve", "findings": [{"severity": "huge", "issue": "x"}]}, "severity"),
    ],
)
def test_review_json_rejects_what_the_kernel_cannot_use(
    data: dict[str, object], message: str
) -> None:
    with pytest.raises(ValidationError, match=message):
        ReviewReport.model_validate(data)


def test_review_specs_are_exempt_from_checks_and_review_and_links_are_validated() -> None:
    base = task_spec("T-0002", checks=0, kind=TaskKind.REVIEW).model_dump(mode="json")
    review = TaskSpec.model_validate({**base, "review": "none", "review_of": AUTHOR})
    assert review.review_of == AUTHOR
    with pytest.raises(ValidationError, match="'review_of' belongs to tasks of kind 'review'"):
        TaskSpec.model_validate(
            {**base, "kind": "research", "review": "required", "review_of": AUTHOR}
        )
    with pytest.raises(ValidationError, match="must name the work it fixes"):
        TaskSpec.model_validate({**base, "fix_of": AUTHOR})
    with pytest.raises(ValidationError, match="depend on or continue from itself"):
        TaskSpec.model_validate({**base, "continue_from": "T-0002"})


def test_old_events_and_specs_load_without_the_new_fields() -> None:
    assert parse_payload(EventType.REVIEW_REQUESTED, {"task": AUTHOR}) == ReviewRequested(
        task=AUTHOR
    )
    completed = parse_payload(
        EventType.REVIEW_COMPLETED, {"task": AUTHOR, "review_task": "T-0002", "verdict": "approve"}
    )
    assert isinstance(completed, ReviewCompleted) and completed.findings == ()
    spec = TaskSpec.model_validate(
        task_spec(AUTHOR).model_dump(mode="json", exclude={"review_of", "fix_of"})
    )
    assert spec.review_of is None and spec.fix_of is None


# ---------------------------------------------------------------------------- ids and specs


def test_task_ids_continue_after_the_highest_number() -> None:
    assert next_task_id(()) == "T-0001"
    assert next_task_id(("T-0003", "T-0009", "T-0010")) == "T-0011"
    assert next_task_id(("T-9999",)) == "T-10000"


def test_the_review_spec_is_advisory_cheapest_and_asks_for_no_edits() -> None:
    run = Run()
    started(run)
    review = request(run)
    spec = run.state.tasks[review].spec
    assert (spec.kind, spec.review_of, spec.routing.role) == (TaskKind.REVIEW, AUTHOR, "review")
    assert spec.constraints.paths_allowed == () and not spec.constraints.network
    assert spec.checks == ()
    assert (spec.routing.min_tier, spec.routing.max_tier) == (Tier.LOW, Tier.LOW)
    assert spec.routing.pin_vendor is None
    for text in ("do the thing", "c0: `pytest -q` passed", DIFF_FILE, "advisory", "opinion"):
        assert text in spec.objective
    assert run.state.tasks[AUTHOR].review_round == 1
    assert run.status(AUTHOR) is TaskStatus.VERIFIED  # asking changes nothing about the task


def test_the_commander_may_pick_the_reviewing_vendor() -> None:
    run = Run()
    started(run)
    review = request(run, vendor=Vendor.AGY)
    assert run.state.tasks[review].spec.routing.pin_vendor is Vendor.AGY


def test_work_without_checks_says_so_in_the_review() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(AUTHOR, checks=0))
    run.drive(AUTHOR, TaskStatus.VERIFIED)  # no checks: delivered work is verified too
    review = request(run)
    assert "defines no acceptance commands" in run.state.tasks[review].spec.objective


def test_a_review_report_lists_the_findings() -> None:
    report = review_report("T-0002", ReviewReport(verdict="request_changes", findings=(FINDING,)))
    assert report.summary == "Advisory review verdict: request_changes; 1 finding(s)."
    assert report.findings == (FINDING.render(),) and report.metrics["verdict"] == "request_changes"


# ---------------------------------------------------------------------------- the reducers


def test_a_task_is_verified_without_any_review_whatever_its_policy() -> None:
    for policy in ReviewPolicy:
        run = Run()
        started(run, policy=policy)
        assert run.status(AUTHOR) is TaskStatus.VERIFIED
        assert run.state.tasks[AUTHOR].review_verdict is None


def test_a_review_runs_once_and_can_be_asked_for_again_when_it_failed() -> None:
    run = Run()
    started(run)
    assert not needs_review_task(run.state, AUTHOR)
    review = request(run)
    assert not needs_review_task(run.state, AUTHOR)  # the review task is under way
    dispatch_review(run, review)
    run.do(TaskAccepted(task=review), actor=KERNEL)
    run.do(TaskStarted(task=review), actor=KERNEL)
    run.do(TaskFailed(task=review, reason="Incomplete delivery"), actor=KERNEL)
    assert run.status(AUTHOR) is TaskStatus.VERIFIED  # a failed review never touches the task
    assert needs_review_task(run.state, AUTHOR)
    run.do(ReviewRequested(task=AUTHOR), actor=USER)
    assert run.state.tasks[AUTHOR].review_round == 1  # same round: nothing was concluded yet
    again = build_review_spec(run.state.tasks[AUTHOR], next_task_id(run.state.tasks))
    assert again.id == "T-0003"


def test_a_conclusion_is_recorded_and_never_changes_the_status() -> None:
    run = Run()
    started(run)
    review = request(run)
    finish_review(run, AUTHOR, review, "request_changes", findings=(FINDING,))
    record = run.state.tasks[AUTHOR]
    assert (record.review_task, record.review_findings, record.review_pending) == (
        review,
        (FINDING,),
        False,
    )
    assert record.status is TaskStatus.VERIFIED and record.review_verdict == "request_changes"
    assert not any(t.spec.kind is TaskKind.FIX for t in run.state.tasks.values())
    finish_review_task(run, review)
    request(run)  # a second opinion may be asked for; the rounds count on
    assert run.state.tasks[AUTHOR].review_round == 2


def test_a_reviewer_from_the_authors_vendor_is_allowed() -> None:
    run = Run()
    started(run)
    review = request(run)
    dispatch_review(run, review, vendor=Vendor.CODEX)  # the author's own vendor (T-063)
    assert run.state.tasks[review].vendor is Vendor.CODEX


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (TaskStatus.RUNNING, "verified task"),
        (TaskStatus.FAILED, "verified task"),
    ],
)
def test_only_verified_tasks_are_reviewed(status: TaskStatus, message: str) -> None:
    run = Run()
    started(run, status=status)
    error = run.reject(ReviewRequested(task=AUTHOR), actor=USER)
    assert error.code is RejectCode.ILLEGAL_TRANSITION and message in error.reason


def test_a_review_task_is_not_reviewed_and_one_review_runs_at_a_time() -> None:
    run = Run()
    started(run)
    review = request(run)
    busy = run.reject(ReviewRequested(task=AUTHOR), actor=USER)
    assert review in busy.reason and "still" in busy.reason
    dispatch_review(run, review)
    finish_review_task(run, review)
    error = run.reject(ReviewRequested(task=review), actor=USER)
    assert error.code is RejectCode.NOT_VERIFIABLE and "itself a review" in error.reason


def test_only_the_commander_or_the_user_may_ask_for_a_review() -> None:
    run = Run()
    started(run)
    error = run.reject(ReviewRequested(task=AUTHOR), actor=OTHER)
    assert error.code is RejectCode.NOT_AUTHORIZED
    run.do(ReviewRequested(task=AUTHOR, vendor=Vendor.CLAUDE), actor=COMMANDER)  # the seat holder
    assert run.state.tasks[AUTHOR].review_pending


def test_review_tasks_may_only_name_tasks_of_their_mission() -> None:
    run = Run()
    started(run)
    spec = build_review_spec(run.state.tasks[AUTHOR], "T-0002").model_copy(
        update={"review_of": "T-0099"}
    )
    error = run.reject(TaskSubmitted(spec=spec), actor=KERNEL)
    assert error.code is RejectCode.UNKNOWN_OBJECT


def test_a_task_waiting_in_verifying_can_still_block_for_its_owner() -> None:
    run = Run()
    started(run, status=TaskStatus.VERIFYING)
    run.do(TaskBlocked(task=AUTHOR, questions=("Accept it?",)), actor=KERNEL)
    assert run.status(AUTHOR) is TaskStatus.BLOCKED


# ---------------------------------------------------------------------------- old logs


def test_a_log_with_the_old_automatic_review_loop_still_replays() -> None:
    """Before T-063 the kernel asked for the review of a task in ``verifying`` itself, a verdict
    of ``request_changes`` produced a fix task, and the task was verified by an approving fix."""
    run = Run()
    started(run, status=TaskStatus.VERIFYING)
    run.do(ReviewRequested(task=AUTHOR), actor=KERNEL)
    review = build_review_spec(run.state.tasks[AUTHOR], "T-0002").model_copy(
        update={"routing": RoutingHint(role="review")}
    )
    run.do(TaskSubmitted(spec=review), actor=KERNEL)
    run.do(TaskQueued(task="T-0002"), actor=KERNEL)
    dispatch_review(run, "T-0002")
    run.do(
        ReviewCompleted(
            task=AUTHOR, review_task="T-0002", verdict="request_changes", findings=(FINDING,)
        ),
        actor=KERNEL,
    )
    fix = task_spec("T-0003", review=REQUIRED).model_copy(
        update={"kind": TaskKind.FIX, "continue_from": AUTHOR, "fix_of": AUTHOR}
    )
    run.do(TaskSubmitted(spec=fix), actor=KERNEL)
    run.drive("T-0003", TaskStatus.VERIFYING)
    run.do(ReviewRequested(task="T-0003"), actor=KERNEL)
    assert run.state.tasks["T-0003"].review_round == 2
    run.do(TaskVerified(task=AUTHOR), actor=KERNEL)
    assert replay(run.events) == run.state
    assert isinstance(run.state, KernelState)
    assert run.status(AUTHOR) is TaskStatus.VERIFIED


def test_an_old_reviewer_of_the_authors_vendor_still_replays_and_old_events_load() -> None:
    old = Run()
    started(old, status=TaskStatus.VERIFYING)
    old.do(ReviewRequested(task=AUTHOR), actor=KERNEL)
    old.do(TaskSubmitted(spec=task_spec("T-0002", checks=0, kind=TaskKind.RESEARCH)), actor=KERNEL)
    old.do(ReviewCompleted(task=AUTHOR, review_task="T-0002", verdict="approve"), actor=KERNEL)
    old.do(TaskVerified(task=AUTHOR), actor=KERNEL)
    assert replay(old.events).tasks[AUTHOR].status is TaskStatus.VERIFIED
    # A payload written before the vendor field existed.
    assert parse_payload(EventType.REVIEW_REQUESTED, {"task": AUTHOR}) == ReviewRequested(
        task=AUTHOR, vendor=None
    )


def _write_review(tmp_path: Path, data: object) -> Path:
    (tmp_path / ".orchestra-task").mkdir(exist_ok=True)
    (tmp_path / ".orchestra-task" / "review.json").write_text(json.dumps(data), encoding="utf-8")
    return tmp_path


def test_a_zero_line_or_blank_file_is_normalized_when_review_json_is_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    data = {
        "verdict": "request_changes",
        "findings": [
            {"severity": "major", "file": "a.py", "line": 0, "issue": "x"},
            {"severity": "minor", "file": "", "line": 4, "issue": "y", "suggestion": None},
        ],
    }
    with caplog.at_level("WARNING"):
        report = read_review(_write_review(tmp_path, data))
    assert [(f.file, f.line) for f in report.findings] == [("a.py", None), (None, None)]
    assert "treated as no line" in caplog.text


def test_structural_errors_in_review_json_still_fail(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="verdict"):
        read_review(_write_review(tmp_path, {"findings": []}))
    with pytest.raises(ValidationError, match="at least one finding"):
        read_review(_write_review(tmp_path, {"verdict": "request_changes", "findings": []}))
