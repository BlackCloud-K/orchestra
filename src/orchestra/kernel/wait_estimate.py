"""How long ``orchestra wait --timeout auto`` should wait (T-061).

Pure: the state and a point in time go in, a :class:`WaitEstimate` comes out. The estimate is the
time the work orders on their way are expected to need, from the durations of attempts that
already ended; it is the safety net of a wait, not a promise, because any wake-worthy event ends
the wait earlier.
"""

from datetime import datetime
from statistics import median

from orchestra.kernel.reducers.state import (
    ApprovalStatus,
    AttemptOutcome,
    KernelState,
    TaskRecord,
    TaskStatus,
)
from orchestra.schemas.api import WaitEstimate
from orchestra.schemas.common import MissionId
from orchestra.schemas.payloads import UnattendedStatus

MIN_SECONDS = 300
"""The shortest estimate: a wait is not worth a model turn more often than this."""
MAX_SECONDS = 3600
"""The longest estimate: the commander looks in at least this often."""
DEFAULT_TASK_SECONDS = 15 * 60
"""Typical length of an attempt when none has ended yet."""
_MIN_REMAINING = 120
_HELD_REASON = 140
"""The most characters of a held work order's reason shown in the progress line."""
_RUNNING = frozenset(
    {
        TaskStatus.DISPATCHED,
        TaskStatus.ACCEPTED,
        TaskStatus.RUNNING,
        TaskStatus.REPORTED,
        TaskStatus.VERIFYING,
    }
)
_QUEUED = frozenset(
    {TaskStatus.SUBMITTED, TaskStatus.QUEUED, TaskStatus.WAITING_DEPS, TaskStatus.READY}
)


def typical_seconds(state: KernelState) -> int:
    """The median length of the attempts that ended with a report, any mission."""
    spans = [
        (a.ended_at - a.started_at).total_seconds()
        for record in state.tasks.values()
        for a in record.attempt_log
        if a.outcome is AttemptOutcome.REPORTED and a.started_at is not None and a.ended_at
    ]
    spans = [s for s in spans if s > 0]
    return int(median(spans)) if spans else DEFAULT_TASK_SECONDS


def _remaining(record: TaskRecord, typical: int, now: datetime) -> int:
    started = record.attempt_log[-1].started_at if record.attempt_log else None
    elapsed = 0 if started is None else max(0, int((now - started).total_seconds()))
    cap = max(60, record.spec.constraints.max_minutes * 60 - elapsed)
    return min(max(typical - elapsed, _MIN_REMAINING), cap)


def _is_held(record: TaskRecord) -> bool:
    return record.status is TaskStatus.READY and bool(record.deferred_reason)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def estimate_wait(state: KernelState, now: datetime, mission: MissionId | None) -> WaitEstimate:
    """The wait for the work orders of ``mission`` (all missions when ``None``)."""
    scope = [r for r in state.tasks.values() if mission is None or r.spec.mission == mission]
    running = [r for r in scope if r.status in _RUNNING]
    # A ready work order the scheduler has put off says why; it does not start by itself, so it
    # is reported with its reason instead of counting towards the expected time (INT-02).
    held = [r for r in scope if _is_held(r)]
    queued = [r for r in scope if r.status in _QUEUED and not _is_held(r)]
    typical = typical_seconds(state)
    seconds = max((_remaining(r, typical, now) for r in running), default=0)
    if queued:
        seconds += typical
    asking = sum(
        1
        for a in state.approvals.values()
        if a.status is ApprovalStatus.PENDING and (mission is None or a.mission in (None, mission))
    )
    if asking:
        # The user may take a while to answer, and the answer wakes the wait at once: give them
        # the longest wait rather than ending it at 5 minutes with nothing to show (T-064).
        seconds = MAX_SECONDS
    run = state.unattended
    if run is not None and run.status is UnattendedStatus.ACTIVE:
        seconds = min(seconds or MAX_SECONDS, max(0, int((run.ends_at - now).total_seconds())) + 60)
    seconds = min(max(seconds, MIN_SECONDS), MAX_SECONDS)
    minutes = max(1, round(seconds / 60)) if running or queued else None
    if running:
        text = f"{len(running)} 张在跑" + (f", {len(queued)} 张排队" if queued else "")
        text += f", 预计还要 {minutes} 分钟"
    elif queued:
        text = f"{len(queued)} 张排队, 还没开跑, 预计要 {minutes} 分钟"
    else:
        text = "没有在跑的工单"
    if held:
        text += f"; {len(held)} 张就绪但没有开跑: " + "; ".join(
            f"{r.spec.id} ({_clip(r.deferred_reason or '', _HELD_REASON)})" for r in held[:3]
        )
        if len(held) > 3:
            text += f"; 另有 {len(held) - 3} 张, 用 mission_status 查看"
    if asking:
        text += f", {asking} 项审批等用户回复"
    return WaitEstimate(
        seconds=seconds,
        running=len(running),
        queued=len(queued),
        held=len(held),
        minutes_left=minutes,
        text=text,
    )
