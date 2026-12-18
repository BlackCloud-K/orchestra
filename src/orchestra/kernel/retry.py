"""Pure rules for retrying interrupted tasks (TSK-10, NFR-02).

Nothing here reads a clock or a file. The answer depends on committed state and the retry limit
only, so a replay and a restarted kernel reach the same decision.
"""

from orchestra.kernel.reducers.state import KernelState, TaskStatus
from orchestra.schemas.common import TaskId
from orchestra.schemas.events import EventDraft, KernelActor
from orchestra.schemas.mission import Mode
from orchestra.schemas.payloads import InterruptReason, RetryBy, TaskReady, typed_draft


def night_mode(state: KernelState, task: TaskId) -> bool:
    """True if the task's mission runs in night mode (architecture 5.8).

    The mission's ``mode`` is the only marker of night mode the kernel has so far; a mission
    that gets a night plan approved will set it the same way.
    """
    record = state.tasks.get(task)
    mission = state.missions.get(record.spec.mission) if record is not None else None
    return mission is not None and mission.spec.mode is Mode.NIGHT


def auto_retry_reason(state: KernelState, task: TaskId, max_auto: int) -> str | None:
    """Why the kernel should retry ``task`` by itself now, or ``None`` if it should not.

    - ``transient_error``: the vendor or network failed for a moment; try again.
    - ``kernel_restart``: only in night mode and only for a task marked ``idempotent`` (NFR-02),
      because running it twice must do no harm.
    - Every other reason (timeout, stall, crash, user stop) waits for a person.

    A task is retried automatically at most ``max_auto`` times in total.
    """
    record = state.tasks.get(task)
    if (
        record is None
        or record.status is not TaskStatus.INTERRUPTED
        or record.superseded
        or record.auto_retries >= max_auto
    ):
        return None
    attempt = f"automatic retry {record.auto_retries + 1} of {max_auto}"
    detail = record.attempt_log[-1].detail if record.attempt_log else ""
    match record.interrupt_reason:
        case InterruptReason.TRANSIENT_ERROR:
            return f"The vendor reported a transient error ({attempt}). {detail}".strip()
        case InterruptReason.KERNEL_RESTART if record.spec.idempotent and night_mode(state, task):
            return (
                f"The kernel restarted during a night run and the task is idempotent "
                f"({attempt}). Check the worktree for what the earlier attempt already did."
            )
        case _:
            return None


def auto_retry_draft(state: KernelState, task: TaskId, max_auto: int) -> EventDraft | None:
    """The ``task.ready`` of an automatic retry, or ``None`` if none is due."""
    reason = auto_retry_reason(state, task, max_auto)
    if reason is None:
        return None
    spec = state.tasks[task].spec
    return typed_draft(
        TaskReady(task=task, reason=reason, retry=RetryBy.KERNEL),
        actor=KernelActor(),
        mission=spec.mission,
        branch=spec.branch,
    )
