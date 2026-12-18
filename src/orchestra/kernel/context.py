"""Pure rendering of the context and contract delivered to an executor."""

from collections.abc import Mapping, Sequence

from orchestra.kernel.mission_docs import workspace_copy
from orchestra.kernel.reducers.state import (
    AttemptOutcome,
    AttemptRecord,
    JobState,
    JobStatus,
    KernelState,
)
from orchestra.schemas.common import JobId, TaskId
from orchestra.schemas.payloads import TaskDispatched
from orchestra.schemas.report import DeliveryAudit, WorkerReport
from orchestra.schemas.spec import TaskKind, TaskSpec

REVIEW_SEVERITIES = "critical, major, minor, nit"


def render_review_contract(spec: TaskSpec, route: TaskDispatched) -> str:
    """The contract of a review task: read, judge and deliver ``review.json``; change nothing."""
    return "\n".join(
        (
            f"# Contract for {spec.id} (review)",
            "",
            "## Files you may change",
            "- None. A review is read-only: do not create, edit, delete or commit any file in "
            "this worktree. The kernel finds out if you do and fails the review.",
            "",
            "## Your job",
            "- Judge the delivery described in context.md: does it do what the task asked, "
            "correctly, without breaking anything else?",
            "- Read the diff in .orchestra-task/diff.patch and the code in this worktree. You "
            "may run read-only commands (tests, linters) but must leave the files as they are.",
            "- Give every problem its own finding with a severity "
            f"({REVIEW_SEVERITIES}), the file and line where it applies, what is wrong and "
            "a concrete change that would fix it. Skip taste; report what matters.",
            "- Approve only if no critical or major finding remains. Otherwise request changes. "
            "Your conclusion is advice for the commander; it does not fail or accept the task.",
            "",
            "## Execution rules",
            f"- Use the assigned vendor {route.vendor}, model {route.model}, "
            f"and effort {route.effort or 'default'}.",
            "- Network access: prohibited.",
            f"- Maximum task duration: {spec.constraints.max_minutes} minutes.",
            "- Do not push or perform external operations.",
            "- For a simple review, skip the orchestra-worker skill. Open it for review details.",
            "",
            "## Delivery",
            "- Write .orchestra-task/review.json as the last step:",
            '  {"verdict": "approve" | "request_changes", "findings": [{"severity": ..., '
            '"file": ..., "line": ..., "issue": ..., "suggestion": ...}]}',
            "- request_changes needs at least one finding; approve may carry minor remarks.",
            "- No report.json or attempt.md is needed. A missing or invalid review.json fails "
            "the review.",
            "- Do not change anything else inside .orchestra-task/.",
            "",
        )
    )


def triggering_jobs(state: KernelState, task: TaskId) -> tuple[tuple[JobId, JobState], ...]:
    """The background jobs whose end releases ``task`` through ``on_job_done: dispatch`` (TSK-11),
    oldest first. Pure."""
    owners = {
        owner.spec.id
        for owner in state.tasks.values()
        if owner.spec.on_job_done is not None
        and owner.spec.on_job_done.action == "dispatch"
        and owner.spec.on_job_done.task == task
    }
    return tuple(
        sorted(((jid, job) for jid, job in state.jobs.items() if job.task in owners), key=_by_id)
    )


def _by_id(item: tuple[JobId, JobState]) -> str:
    return item[0]


def render_jobs(jobs: Sequence[tuple[JobId, JobState]]) -> list[str]:
    """The contract section that tells a follow-up task where the background job left its
    output (T-066). The job's directory is read-only for it: the kernel owns that worktree."""
    if not jobs:
        return []
    lines = [
        "## Background job output",
        "This task was released by the end of a background job. Read its output from the paths "
        "below; they are read-only for you. Do not change the job's files.",
    ]
    for job_id, job in jobs:
        if job.status is JobStatus.RUNNING:
            code = "none yet (still running)"
        else:
            code = "unknown" if job.exit_code is None else str(job.exit_code)
        lines.extend(
            (
                f"- Job {job_id} ({job.name}): `{job.cmd}`",
                f"  - Exit code: {code}",
                f"  - Log: {job.log_path}",
                "  - Working directory (read-only; the job's output is here): "
                f"{job.cwd or 'not recorded; look in the worktree of the task that started it'}",
            )
        )
    lines.append("")
    return lines


def render_self_contract(spec: TaskSpec) -> str:
    """The contract of a work order the commander does itself (T-071): where it may edit, what
    the kernel checks, and how it hands in. No executor reads this; the commander can."""
    constraints = spec.constraints
    paths = "\n".join(f"- {path}" for path in constraints.paths_allowed)
    checks = "\n".join(
        f"- {check.name} runs {check.cmd} (timeout {check.timeout_s}s, "
        f"expected exit {check.expect_exit})"
        for check in spec.checks
    )
    return "\n".join(
        (
            f"# Contract for {spec.id} (done by the commander)",
            "",
            "## Files you may change",
            paths or "- Any file in this workspace, subject to the rules below.",
            "",
            "## Rules",
            "- Edit only inside this workspace, with Edit or Write and absolute paths. Never the "
            "project folder or .orchestra/. Do not commit or run the checks: the kernel does both.",
            f"- The order times out {constraints.max_minutes} minutes after it started.",
            "- Do not change anything inside .orchestra-task/. The kernel owns it.",
            "",
            "## Acceptance commands",
            checks or "- No commands are defined. You judge the delivery.",
            "- The kernel runs these after you hand in, and also compares the changed files with "
            "the paths above.",
            "",
            "## Delivery",
            f"- Call task_deliver with task_id {spec.id}, a summary, and the files you changed.",
            "- The kernel then writes the report, commits the workspace, checks it and, if it "
            "is verified, merges it like an executor's work. If it fails, read why with "
            "task_get, fix the files and call task_retry; then deliver again.",
            "",
        )
    )


def render_contract(
    spec: TaskSpec, route: TaskDispatched, jobs: Sequence[tuple[JobId, JobState]] = ()
) -> str:
    """Render the task's enforceable constraints and its delivery instructions.

    ``jobs`` are the background jobs whose end released the task (see :func:`triggering_jobs`)."""
    if spec.kind is TaskKind.REVIEW:
        return render_review_contract(spec, route)
    if spec.routing.self_run:
        return render_self_contract(spec)
    constraints = spec.constraints
    paths = "\n".join(f"- {path}" for path in constraints.paths_allowed)
    writable = "\n".join(f"- {path}" for path in constraints.extra_writable)
    checks = "\n".join(
        f"- {check.name} runs {check.cmd} (timeout {check.timeout_s}s, "
        f"expected exit {check.expect_exit})"
        for check in spec.checks
    )
    return "\n".join(
        (
            f"# Contract for {spec.id}",
            "",
            "## Files you may change",
            paths or "- Any file in this worktree, subject to the rules below.",
            "",
            "## Execution rules",
            f"- Use the assigned vendor {route.vendor}, model {route.model}, "
            f"and effort {route.effort or 'default'}.",
            f"- Network access: {'allowed' if constraints.network else 'prohibited'}.",
            f"- Maximum task duration: {constraints.max_minutes} minutes.",
            "- Do not push, commit, merge, delete files outside the worktree, or perform external "
            "operations.",
            "- Use orchestra job start for a long-running command, then end this turn.",
            "- For a simple task, skip reading the orchestra-worker skill. Consult it for "
            "background jobs, attempt logs, or delivery examples.",
            "- Project rules are in AGENTS.md at the repository root. Where AGENTS.md and this "
            "contract disagree, this contract wins.",
            "- Extra writable paths:",
            writable or "  None.",
            "",
            "## Acceptance commands",
            checks or "- No commands are defined. The commander judges your delivery.",
            "- The kernel runs these commands independently and records the results.",
            "",
            *render_jobs(jobs),
            "## Delivery",
            "- Write .orchestra-task/report.json as a JSON object. Required fields:",
            f'  {{"task":"{spec.id}","summary":"what you did","self_check":{{"passed":true}},'
            '"confidence":"high"}',
            "- confidence: high, medium, or low. self_check.notes is optional.",
            "- List actual paths in files_changed and commands in commands_run. Use questions "
            "for blockers and findings for results (all arrays of strings). Optional metrics "
            "is a JSON object. attempt_log defaults to attempt.md.",
            "- Write .orchestra-task/attempt.md with what you tried, the result, failure causes, "
            "and next steps.",
            "- Do not change anything else inside .orchestra-task/. The kernel owns the other "
            "files there.",
            "- Self-reports are not trusted: the kernel compares your report with the files git "
            "shows you changed, and runs the acceptance commands itself.",
            "",
        )
    )


def _input_line(spec: TaskSpec, path: str) -> str:
    """An input file; a mission document is read from its copy in the workspace, as the
    executor cannot read ``.orchestra/``."""
    copy = workspace_copy(spec.mission, path)
    return f"- {path}" if copy is None else f"- {path} (read it at {copy})"


def _upstream_lines(task: TaskId, report: WorkerReport, audit: DeliveryAudit | None) -> list[str]:
    lines = ["", f"### {task}", report.summary, ""]
    if audit is None:
        lines.append("Changed files reported upstream:")
        lines.extend(f"- {path}" for path in report.files_changed)
        if not report.files_changed:
            lines.append("- None reported.")
    else:
        lines.append("Files actually changed upstream (from git):")
        lines.extend(f"- {path}" for path in audit.actual_files)
        if not audit.actual_files:
            lines.append("- None.")
        if audit.not_changed:
            lines.extend(("", "Reported by the upstream worker but not actually changed:"))
            lines.extend(f"- {path}" for path in audit.not_changed)
    if report.findings:
        lines.extend(("", "Findings reported upstream:"))
        lines.extend(f"- {finding}" for finding in report.findings)
    return lines


SHOWN_ATTEMPTS = 3
"""How many earlier attempts a new session is told about, newest last."""


def _attempt_lines(task: TaskId, attempt: AttemptRecord) -> list[str]:
    lines = ["", f"### {task} attempt {attempt.number} ({attempt.vendor} {attempt.model})"]
    lines.append(f"Result: {attempt.outcome}")
    if attempt.detail:
        lines.append(f"Reason: {attempt.detail}")
    if attempt.questions:
        lines.append("Questions it asked:")
        lines.extend(f"- {question}" for question in attempt.questions)
    if attempt.note:
        lines.extend(("", "Its attempt.md:", attempt.note.strip()))
    elif attempt.outcome is not AttemptOutcome.RUNNING:
        lines.append("It left no attempt.md.")
    return lines


def render_attempts(history: Sequence[tuple[TaskId, AttemptRecord]]) -> list[str]:
    """The section a fresh session reads about the latest earlier attempts."""
    if not history:
        return []
    lines = ["", "## Earlier attempts", "These happened before this session; learn from them."]
    for task, attempt in history[-SHOWN_ATTEMPTS:]:
        lines.extend(_attempt_lines(task, attempt))
    return lines


def render_answer(answer: str) -> list[str]:
    return ["", "## Answer to your questions", answer.strip()]


def render_retry(retry: str) -> list[str]:
    return ["", "## Why this task is retried", retry.strip()]


def render_resume(
    spec: TaskSpec,
    previous: tuple[TaskId, AttemptRecord],
    *,
    answer: str | None,
    context: str | None,
    retry: str | None = None,
) -> str:
    """The first message of a resumed session: what is new since it last ended.

    ``context`` is the full task context, given only when the session worked on another task.
    """
    task, attempt = previous
    lines = [
        f"Continue the work you did before in this session. It is now {spec.id} {spec.title}.",
        "",
        "## What is new",
    ]
    if answer is not None:
        lines.extend(("Answer to your questions:", answer.strip()))
    elif task == spec.id and attempt.outcome in {
        AttemptOutcome.FAILED,
        AttemptOutcome.INTERRUPTED,
    }:
        reason = attempt.detail or "no reason recorded"
        lines.append(f"Your last attempt ended as {attempt.outcome}: {reason}")
        lines.append("Fix that and deliver again.")
    elif task != spec.id:
        lines.append(f"Your earlier work on {task} is delivered; this task builds on it.")
    else:
        lines.append("Redo the delivery with the changes the task now calls for.")
    if retry is not None:
        lines.extend(("", f"Retry requested: {retry.strip()}"))
    lines.extend(
        (
            "",
            "The task files in .orchestra-task/ were refreshed: re-read context.md and "
            "contract.md, then write a new report.json and attempt.md.",
        )
    )
    if context is not None:
        lines.extend(("", context))
    return "\n".join(lines)


def render_context(
    spec: TaskSpec,
    upstream: Mapping[TaskId, WorkerReport],
    audits: Mapping[TaskId, DeliveryAudit] | None = None,
    history: Sequence[tuple[TaskId, AttemptRecord]] = (),
    answer: str | None = None,
    *,
    retry: str | None = None,
) -> str:
    """Render the objective, inputs and reports in the task's declared dependency order.

    ``audits`` holds each upstream task's actual changes. Where one exists it replaces the
    upstream worker's own list of changed files. ``history`` and ``answer`` are for a session
    that starts fresh: what earlier attempts did and the answer to the questions they raised.
    ``retry`` is why the task is run again after an interruption or failure.
    """
    lines = [
        f"# {spec.id} {spec.title}",
        "",
        f"Mission {spec.mission} / branch {spec.branch}",
        f"Kind {spec.kind} / size {spec.size}",
        "",
        "## Objective",
        spec.objective,
    ]
    if spec.from_decision is not None:
        lines.append(f"Source decision {spec.from_decision}")
    if spec.inputs.files:
        lines.extend(
            ("", "## Input files", *(_input_line(spec, path) for path in spec.inputs.files))
        )
    if spec.inputs.upstream:
        lines.extend(("", "## Verified upstream work"))
    for task in spec.inputs.upstream:
        lines.extend(_upstream_lines(task, upstream[task], (audits or {}).get(task)))
    lines.extend(render_attempts(history))
    if answer is not None:
        lines.extend(render_answer(answer))
    if retry is not None:
        lines.extend(render_retry(retry))
    lines.extend(("", "Follow the rules in .orchestra-task/contract.md.", ""))
    return "\n".join(lines)
