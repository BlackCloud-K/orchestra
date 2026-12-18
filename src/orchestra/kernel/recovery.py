"""Resume kernel-owned work after restoring the project log (architecture 5.7)."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from orchestra.kernel.effects.runner import result_cause
from orchestra.kernel.ports import EventSink
from orchestra.kernel.quota import resume_timer
from orchestra.kernel.reducers import KernelState
from orchestra.kernel.reducers.state import IntegrationStatus, TaskStatus
from orchestra.kernel.retry import auto_retry_draft
from orchestra.kernel.scheduler import WORKER_STATES
from orchestra.kernel.timers import unattended_end_timer
from orchestra.schemas.common import EventId, TaskId, Vendor
from orchestra.schemas.events import Event, EventDraft, EventType, KernelActor
from orchestra.schemas.payloads import (
    IntegrationRequested,
    InterruptReason,
    ReviewCompleted,
    ReviewRequested,
    TaskChecksCompleted,
    TaskInterrupted,
    TaskReported,
    TaskSubmitted,
    TaskVerified,
    UnattendedStatus,
    VendorPaused,
    VendorResumed,
    parse_payload,
    typed_draft,
)
from orchestra.schemas.spec import TaskKind

_PENDING_TYPES = frozenset(
    {
        EventType.TASK_SUBMITTED,
        EventType.TASK_REPORTED,
        EventType.TASK_CHECKS_COMPLETED,
        EventType.TASK_INTERRUPTED,
        EventType.REVIEW_REQUESTED,
        EventType.REVIEW_COMPLETED,
        EventType.TASK_VERIFIED,
        EventType.INTEGRATION_REQUESTED,
    }
)
_VENDOR_TYPES = frozenset({EventType.VENDOR_PAUSED, EventType.VENDOR_RESUMED})


@dataclass(frozen=True, slots=True)
class RecoveryPlan:
    interrupted: tuple[EventDraft, ...]
    pending: tuple[Event, ...]
    resolved: frozenset[EventId]
    timers: tuple[tuple[str, datetime], ...] = ()
    """Deadlines to arm again: a ``vendor-resume:<vendor>`` timer per paused vendor."""


def _pending_task(event: Event) -> tuple[TaskId, TaskStatus] | None:  # noqa: PLR0911
    match parse_payload(event.type, event.payload):
        case TaskSubmitted(spec=spec):
            return spec.id, TaskStatus.SUBMITTED
        case TaskReported(report=report):
            return report.task, TaskStatus.REPORTED
        case TaskChecksCompleted(checks=checks):
            return checks.task, TaskStatus.VERIFYING
        case TaskInterrupted(task=task, reason=InterruptReason.RATE_LIMITED):
            return task, TaskStatus.PAUSED_QUOTA
        case TaskInterrupted(task=task, reason=InterruptReason.TRANSIENT_ERROR):
            # An automatic retry may still be owed; the runner decides it from committed state.
            return task, TaskStatus.INTERRUPTED
        case ReviewRequested(task=task) | ReviewCompleted(task=task):
            # Both are handled from committed state, so doing one again never repeats a step.
            return task, TaskStatus.VERIFYING
        case TaskVerified(task=task) | IntegrationRequested(task=task):
            return task, TaskStatus.VERIFIED
        case _:
            return None


def _still_pending(state: KernelState, event: Event, task: TaskId) -> bool:
    """Whether the committed state still owes the effect ``event`` triggers."""
    record = state.tasks[task]
    if event.type is EventType.TASK_VERIFIED:  # a merge may be due, if nothing asked for it yet
        return record.integration is None and record.spec.kind is not TaskKind.REVIEW
    if event.type is EventType.INTEGRATION_REQUESTED:
        return record.integration is IntegrationStatus.REQUESTED
    return True


def plan_recovery(state: KernelState, history: Iterable[Event]) -> RecoveryPlan:
    """Find the latest unfinished kernel effect per task and rebuild its deduplication index."""
    resolved: set[EventId] = set()
    pending: dict[TaskId, Event] = {}
    vendor_events: dict[Vendor, Event] = {}
    for event in history:
        cause = result_cause(event)
        if cause is not None:
            resolved.add(cause)
        if event.type in _VENDOR_TYPES:
            match parse_payload(event.type, event.payload):
                case VendorPaused(vendor=vendor) | VendorResumed(vendor=vendor):
                    vendor_events[vendor] = event
                case _:  # pragma: no cover - the types above always parse to these two
                    pass
            continue
        if event.type not in _PENDING_TYPES:
            continue
        target = _pending_task(event)
        if target is not None:
            task, status = target
            current = state.tasks[task].status
            in_state = current is status or (
                current is TaskStatus.VERIFIED  # an advisory review of a verified task (T-063)
                and event.type is EventType.REVIEW_REQUESTED  # its conclusion owes nothing
            )
            if in_state and _still_pending(state, event, task):
                pending[task] = event

    # A resume that committed before the task.ready fan-out finished: the vendor is not paused
    # and tasks still wait in paused_quota. (A pause interrupted before its vendor.paused was
    # written is the pending rate-limited task.interrupted above.)
    resumed = [
        event
        for vendor, event in vendor_events.items()
        if event.type is EventType.VENDOR_RESUMED
        and (vendor_state := state.vendors.get(vendor)) is not None
        and vendor_state.paused_until is None
        and any(
            record.vendor is vendor and record.status is TaskStatus.PAUSED_QUOTA
            for record in state.tasks.values()
        )
    ]
    timers = tuple(
        (resume_timer(vendor), vendor_state.resume_at)
        for vendor, vendor_state in sorted(state.vendors.items())
        if vendor_state.resume_at is not None
    )
    run = state.unattended
    if run is not None and run.status is UnattendedStatus.ACTIVE:
        timers = (*timers, (unattended_end_timer(run.approval), run.ends_at))

    interrupted = tuple(
        typed_draft(
            TaskInterrupted(
                task=record.spec.id,
                reason=InterruptReason.KERNEL_RESTART,
                detail="The kernel restarted during execution. "
                "Inspect the worktree before retrying.",
            ),
            actor=KernelActor(),
            mission=record.spec.mission,
            branch=record.spec.branch,
        )
        for record in sorted(state.tasks.values(), key=lambda item: item.submitted_seq)
        if record.status in WORKER_STATES
    )
    return RecoveryPlan(
        interrupted,
        tuple(
            sorted(
                [
                    *(event for event in pending.values() if event.id not in resolved),
                    *resumed,
                ],
                key=lambda event: event.seq,
            )
        ),
        frozenset(resolved),
        timers,
    )


async def record_recovery(
    sink: EventSink, plan: RecoveryPlan, *, max_auto: int = 0
) -> Event | None:
    """Record crash interruptions before subscribing effects or accepting HTTP commands.

    A task interrupted by the restart is retried at once if the rules allow it (NFR-02: night
    mode and ``idempotent``, within ``max_auto`` automatic retries); otherwise it waits for a
    person.
    """
    if not sink.state.seq:
        return None
    recovered = await sink.emit(
        EventDraft(
            type=EventType.KERNEL_RECOVERED,
            actor=KernelActor(),
            payload={"previous_seq": sink.state.seq},
        )
    )
    for draft in plan.interrupted:
        interrupted = await sink.emit(draft.model_copy(update={"causation": recovered.id}))
        retry = auto_retry_draft(sink.state, str(draft.payload["task"]), max_auto)
        if retry is not None:
            await sink.emit(retry.model_copy(update={"causation": interrupted.id}))
    return recovered
