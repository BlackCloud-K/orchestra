"""Pure rules of the advisory review (architecture.md 3.14, REV-02, RTE-02).

A review is requested by the commander or the user for a verified task; its conclusion is an
opinion handed to the commander and never changes the reviewed task (T-063). Nothing here reads
a clock, a file or git. Every function maps committed state to the specs the kernel should write
next, so a replay of the log derives the same answers and a restarted kernel can tell what an
interrupted effect still owes. Ids are numbered from the state: they are chosen once, written
into the log and never recomputed.
"""

from collections.abc import Iterable

from orchestra.kernel.reducers.state import KernelState, TaskRecord, TaskStatus
from orchestra.schemas.checks import ChecksReport
from orchestra.schemas.common import TaskId, Vendor
from orchestra.schemas.report import Confidence, DeliveryAudit, SelfCheck, WorkerReport
from orchestra.schemas.review import ReviewReport
from orchestra.schemas.spec import ReviewPolicy, RoutingHint, TaskKind, TaskSize, TaskSpec, Tier

REVIEW_ROLE = "review"
"""The routing role of review tasks (``roles.review`` in routing.yaml)."""
REVIEW_MAX_MINUTES = 30
DIFF_FILE = "diff.patch"
"""The author's whole change against the integration branch, written into a review task's
``.orchestra-task/`` directory."""

_DEAD = frozenset({TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REJECTED})
_FINISHED = _DEAD | {TaskStatus.VERIFIED}


def next_task_id(tasks: Iterable[TaskId]) -> TaskId:
    """The id after the highest number in use, with at least four digits."""
    highest = max((int(task.removeprefix("T-")) for task in tasks), default=0)
    return f"T-{highest + 1:04d}"


def review_in_flight(state: KernelState, task: TaskId) -> bool:
    """True if a review task of ``task`` is still being routed, run or judged."""
    return any(
        other.spec.review_of == task and other.status not in _FINISHED
        for other in state.tasks.values()
    )


def needs_review_task(state: KernelState, task: TaskId) -> bool:
    """True if ``task`` waits for a conclusion and no review task is working on it.

    This makes ``review.requested`` safe to handle twice: after a restart, or when someone asks
    again, a review already under way is never duplicated. ``verifying`` is only seen in logs
    from before T-063, where the kernel asked for the review itself.
    """
    record = state.tasks.get(task)
    return (
        record is not None
        and record.status in (TaskStatus.VERIFIED, TaskStatus.VERIFYING)
        and record.review_pending
        and not review_in_flight(state, task)
    )


# ---------------------------------------------------------------------------- the specs


def _checks_lines(checks: ChecksReport | None, record: TaskRecord) -> list[str]:
    if not record.spec.checks:
        return ["- The task defines no acceptance commands, so your review is its only check."]
    results = {result.name: result for result in checks.results} if checks else {}
    lines: list[str] = []
    for check in record.spec.checks:
        result = results.get(check.name)
        if result is None:
            lines.append(f"- {check.name}: `{check.cmd}` has no recorded result.")
        else:
            outcome = "passed" if result.passed else f"FAILED (exit {result.exit_code})"
            lines.append(f"- {check.name}: `{check.cmd}` {outcome}.")
    return lines


def _delivery_lines(report: WorkerReport | None, audit: DeliveryAudit | None) -> list[str]:
    lines: list[str] = []
    if report is not None:
        lines.extend((report.summary, ""))
        lines.append(
            f"Self-check {'passed' if report.self_check.passed else 'did not pass'}; "
            f"confidence {report.confidence}."
        )
        lines.extend(f"- Reported finding: {finding}" for finding in report.findings)
    if audit is not None:
        lines.append("")
        lines.append("Files actually changed (from git):")
        lines.extend(f"- {path}" for path in audit.actual_files)
        if not audit.actual_files:
            lines.append("- None.")
        if audit.unreported:
            lines.append("Changed but missing from the report: " + ", ".join(audit.unreported))
        if audit.not_changed:
            lines.append("Reported but not actually changed: " + ", ".join(audit.not_changed))
    return lines


def build_review_spec(
    record: TaskRecord, review_id: TaskId, vendor: Vendor | None = None
) -> TaskSpec:
    """The advisory review task for ``record``: it holds the author's spec, report and checks.

    It runs on the cheapest tier of its vendor. ``vendor`` is the commander's choice; without
    one the router takes a vendor other than the author's when it can. The diff itself is a file
    the kernel writes into the review worktree (:data:`DIFF_FILE`).
    """
    spec = record.spec
    lines = [
        f"Give an advisory review of the delivery of {spec.id} ({spec.title}). Its acceptance "
        "commands already passed. Your conclusion is an opinion for the commander, who decides "
        "what to do: it does not accept, reject or fail the task, and nothing is fixed "
        "automatically. Say plainly whether you see a problem and where.",
        "",
        "## What the task was asked to do",
        spec.objective,
        "",
        "## Acceptance commands and their results",
        *_checks_lines(record.checks, record),
        "",
        "## What the worker delivered",
        *_delivery_lines(record.report, record.delivery),
        "",
        "## Where to look",
        f"- .orchestra-task/{DIFF_FILE} holds the whole change against the integration branch.",
        "- The changed code is also applied in this worktree. Read it; do not edit it.",
    ]
    return TaskSpec(
        id=review_id,
        mission=spec.mission,
        branch=spec.branch,
        kind=TaskKind.REVIEW,
        title=f"Review {spec.id}: {spec.title}",
        objective="\n".join(lines),
        constraints=spec.constraints.model_copy(
            update={
                "paths_allowed": (),
                "max_minutes": min(spec.constraints.max_minutes, REVIEW_MAX_MINUTES),
                "network": False,
                "extra_writable": (),
            }
        ),
        routing=RoutingHint(
            role=REVIEW_ROLE, pin_vendor=vendor, min_tier=Tier.LOW, max_tier=Tier.LOW
        ),
        size=TaskSize.S,
        review=ReviewPolicy.NONE,
        review_of=spec.id,
    )


def review_report(task: TaskId, review: ReviewReport) -> WorkerReport:
    """The report the kernel files for a review task, built from its ``review.json``."""
    count = len(review.findings)
    return WorkerReport(
        task=task,
        summary=f"Advisory review verdict: {review.verdict}; {count} finding(s).",
        self_check=SelfCheck(passed=True),
        confidence=Confidence.HIGH,
        findings=tuple(finding.render() for finding in review.findings),
        metrics={"verdict": review.verdict, "findings": count},
    )
