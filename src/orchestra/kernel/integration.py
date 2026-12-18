"""Pure rules of the integration pipeline (architecture.md 3.13, REV-03, REV-04).

Nothing here reads a clock, a file or git. Every function maps committed state to the answer
the scheduler or an effect needs, so a replay of the log derives the same answers.
"""

from orchestra.kernel.reducers.state import (
    IntegrationStatus,
    KernelState,
    TaskRecord,
    TaskStatus,
)
from orchestra.schemas.common import TaskId
from orchestra.schemas.spec import (
    ReviewPolicy,
    TaskConstraints,
    TaskInputs,
    TaskKind,
    TaskSize,
    TaskSpec,
)

_DEAD = frozenset({TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REJECTED})
_CONFLICT_MAX_MINUTES = 45


def needs_merge(record: TaskRecord) -> bool:
    """True if ``record`` is verified work whose changes the integration branch may still lack.

    A review changes nothing, and a task whose delivery shows no changed files has nothing to
    wait for. A task whose delivery was never audited (an old log) is assumed to have changes.
    """
    if record.status is not TaskStatus.VERIFIED or record.spec.kind is TaskKind.REVIEW:
        return False
    if record.integration is IntegrationStatus.MERGED:
        return False
    return record.delivery is None or bool(record.delivery.actual_files)


def _fixes(state: KernelState, task: TaskId) -> list[TaskRecord]:
    """The fix tasks that continue ``task`` after a review asked for changes (REV-02)."""
    return [
        other
        for other in state.tasks.values()
        if other.spec.fix_of == task and other.status not in _DEAD
    ]


def pending_upstream(state: KernelState, task: TaskRecord) -> tuple[TaskId, ...]:
    """The tasks whose work must reach the integration branch before ``task`` starts.

    That is every upstream task with changes that is not merged yet, together with the fix
    tasks of its review chain: a fix that is still under way will change the upstream work.
    """
    pending: list[TaskId] = []
    for dep in task.spec.inputs.upstream:
        record = state.tasks.get(dep)
        if record is None:
            continue
        if needs_merge(record):
            pending.append(dep)
        for fix in _fixes(state, dep):
            if fix.status is not TaskStatus.VERIFIED or needs_merge(fix):
                pending.append(fix.spec.id)
    return tuple(dict.fromkeys(pending))


def _wait_item(state: KernelState, task_id: TaskId) -> tuple[str, str | None]:
    """How ``task_id`` blocks a downstream task, and the command that would unblock it."""
    record = state.tasks[task_id]
    if record.status is not TaskStatus.VERIFIED:
        return f"{task_id} is still {record.status}", None
    match record.integration:
        case IntegrationStatus.REQUESTED:
            return f"{task_id} is being merged", None
        case IntegrationStatus.CONFLICT if record.conflict_task is not None:
            resolver = state.tasks[record.conflict_task]
            if resolver.status not in _DEAD:
                return (
                    f"{task_id} has a merge conflict and {record.conflict_task} resolves it",
                    None,
                )
            return (
                f"{task_id} has a merge conflict and {record.conflict_task} did not resolve it",
                f"orchestra integrate {task_id}",
            )
        case IntegrationStatus.CONFLICT:
            return f"{task_id} could not be merged", f"orchestra integrate {task_id}"
        case _:
            return f"{task_id} is verified but not merged", f"orchestra integrate {task_id}"


def wait_reason(state: KernelState, task: TaskRecord, *, auto: bool) -> str | None:
    """Why ``task`` must wait for upstream work to reach the integration branch (TSK-03).

    ``None`` if it can start. The text names the tasks and, when a person has to act, the
    command; with ``auto`` on, the merge starts by itself.
    """
    pending = pending_upstream(state, task)
    if not pending:
        return None
    items = [_wait_item(state, task_id) for task_id in pending]
    text = "; ".join(item for item, _ in items)
    commands = [command for _, command in items if command is not None]
    if commands and not auto:
        return (
            f"Waiting for upstream work to be merged into the integration branch: {text}. "
            f"Run `{' && '.join(commands)}`, or set integration.auto_on_verified to true."
        )
    return (
        f"Waiting for upstream work to be merged into the integration branch: {text}. "
        "It starts when the merge is done."
    )


# ---------------------------------------------------------------------------- conflicts


def conflict_task_of(state: KernelState, task: TaskId) -> TaskRecord | None:
    """The conflict task already submitted for ``task``, if one is not dead."""
    return next(
        (
            other
            for other in state.tasks.values()
            if other.spec.kind is TaskKind.CONFLICT
            and other.spec.continue_from == task
            and other.status not in _DEAD
        ),
        None,
    )


def _merged_neighbours(state: KernelState, record: TaskRecord, files: set[str]) -> list[str]:
    """Merged tasks whose changes touch the conflicting files: the other side's intent."""
    lines: list[str] = []
    for other in state.tasks.values():
        if (
            other.spec.id == record.spec.id
            or other.spec.mission != record.spec.mission
            or other.integration is not IntegrationStatus.MERGED
            or other.delivery is None
        ):
            continue
        touched = sorted(files.intersection(other.delivery.actual_files))
        if touched:
            summary = other.report.summary if other.report is not None else other.spec.title
            lines.append(f"- {other.spec.id} ({other.spec.title}) changed {', '.join(touched)}.")
            lines.append(f"  {summary}")
    return lines


def build_conflict_spec(
    state: KernelState, record: TaskRecord, conflict_id: TaskId, files: tuple[str, ...]
) -> TaskSpec:
    """The task that resolves the merge conflict of ``record`` (REV-04).

    It goes to the vendor that wrote the work, continues from it and carries the conflicting
    files and what each side meant to do. The kernel begins the merge in its worktree, so the
    conflicts are in place with their markers; the worker resolves them and delivers.
    """
    spec = record.spec
    summary = record.report.summary if record.report is not None else spec.title
    other_side = _merged_neighbours(state, record, set(files))
    lines = [
        f"Merging {spec.id} ({spec.title}) into the integration branch conflicted. Resolve the "
        "conflicts so that the result keeps the intent of both sides, and keep the acceptance "
        "commands passing.",
        "",
        "## Conflicting files",
        *(f"- {path}" for path in files),
        "",
        "## What this side meant to do",
        f"{spec.id}: {spec.objective}",
        "",
        f"What it delivered: {summary}",
        "",
        "## What the other side did",
        *(other_side or ["- Work already on the integration branch changed the same files."]),
        "",
        "## Where to look",
        f"- This worktree is on the integration branch with the merge of {spec.id} in progress: "
        "the conflicting files hold <<<<<<< ======= >>>>>>> markers.",
        "- Edit those files so that no marker is left, then write your report. Do not run "
        "`git commit`; the kernel completes the merge when you deliver.",
    ]
    checks = spec.checks
    return TaskSpec(
        id=conflict_id,
        mission=spec.mission,
        branch=spec.branch,
        from_decision=spec.from_decision,
        kind=TaskKind.CONFLICT,
        title=f"Resolve merge conflict of {spec.id}: {spec.title}",
        objective="\n".join(lines),
        inputs=TaskInputs(files=tuple(files)),
        constraints=TaskConstraints(
            paths_allowed=spec.constraints.paths_allowed,
            max_minutes=min(spec.constraints.max_minutes, _CONFLICT_MAX_MINUTES),
            network=False,
            extra_writable=(),
        ),
        checks=checks,
        routing=spec.routing.model_copy(update={"pin_vendor": record.vendor}),
        size=TaskSize.S,
        continue_from=spec.id,
        review=ReviewPolicy.NONE if checks else ReviewPolicy.AUTO,
        on_superseded=spec.on_superseded,
        idempotent=spec.idempotent,
        declares=spec.declares,
    )
