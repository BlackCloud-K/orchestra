"""Read models of the HTTP API, computed from the kernel state (OBS-03).

Pure functions: state in, :mod:`orchestra.schemas.api` view out.
"""

from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from orchestra.drivers.process import raw_stream_path
from orchestra.kernel.commands import resolve_mission
from orchestra.kernel.identity import commanded_by, is_hosted_brain, session_identity
from orchestra.kernel.morning_report import ended_run_report
from orchestra.kernel.presence import away_reason
from orchestra.kernel.reducers.state import (
    ApprovalState,
    ApprovalStatus,
    IntegrationStatus,
    JobState,
    KernelState,
    MissionState,
    TaskRecord,
    TaskStatus,
    UnattendedRun,
    VendorState,
)
from orchestra.schemas.api import (
    CHAT_BRAIN_ENTRY,
    ApprovalSummary,
    JobSummary,
    MissionSummary,
    PresenceView,
    QuotaView,
    RawStreamLine,
    ScoreboardView,
    StatusView,
    TaskDetail,
    TaskRawResponse,
    TaskSummary,
    UnattendedDeferralView,
    UnattendedDraftView,
    UnattendedView,
    VendorQuota,
)
from orchestra.schemas.common import ApprovalId, JobId, MissionId, TaskId, Vendor
from orchestra.schemas.config import QuotaConfig
from orchestra.schemas.payloads import ApprovalKind, SessionIdentity


def quota_view(state: KernelState, config: QuotaConfig, *, opened_seq: int) -> QuotaView:
    vendors: list[VendorQuota] = []
    for vendor in Vendor:
        pool = state.vendors.get(vendor, VendorState())
        vendors.append(
            VendorQuota(
                vendor=vendor,
                windows=pool.windows,
                read_at=pool.read_at if pool.read_seq > opened_seq else None,
                paused_until=pool.paused_until,
                deferring=any(
                    window.used_percent >= config.pause_at_used_pct for window in pool.windows
                ),
            )
        )
    return QuotaView(vendors=tuple(vendors))


def holder_text(identity: SessionIdentity) -> str:
    """E.g. ``claude-code session a1b2``."""
    return f"{identity.entry} session {identity.session_key}"


def latest_reason(record: TaskRecord) -> str | None:
    """The most telling reason a work order is where it is: why it ended, was deferred or
    was interrupted, or what it asks."""
    if record.end_reason:
        return record.end_reason
    if record.deferred_reason:
        return record.deferred_reason
    if record.status is TaskStatus.BLOCKED and record.questions:
        return record.questions[0]
    last = record.attempt_log[-1] if record.attempt_log else None
    if record.status in (TaskStatus.INTERRUPTED, TaskStatus.FAILED) and last and last.detail:
        return last.detail
    if record.integration is IntegrationStatus.CONFLICT:
        return record.integration_note or "merge conflict"
    return record.integration_note


def task_summary(record: TaskRecord) -> TaskSummary:
    spec = record.spec
    return TaskSummary(
        id=spec.id,
        mission=spec.mission,
        branch=spec.branch,
        title=spec.title,
        kind=spec.kind.value,
        status=record.status.value,
        vendor=record.vendor,
        model=record.model,
        effort=record.effort,
        pin_vendor=spec.routing.pin_vendor,
        min_tier=spec.routing.min_tier.value if spec.routing.min_tier is not None else None,
        max_tier=spec.routing.max_tier.value if spec.routing.max_tier is not None else None,
        pin_model=spec.routing.pin_model,
        pin_effort=spec.routing.effort,
        confirm_cautious=spec.routing.confirm_cautious,
        cautious_reason=spec.routing.cautious_reason,
        superseded=record.superseded,
        rework=record.rework,
        deferred_reason=record.deferred_reason,
        end_reason=record.end_reason,
        reason=latest_reason(record),
        integration=record.integration.value if record.integration is not None else None,
        self_run=spec.routing.self_run,
        worktree=record.worktree if record.status is TaskStatus.RUNNING else None,
    )


def task_detail(record: TaskRecord) -> TaskDetail:
    return TaskDetail(
        summary=task_summary(record),
        spec=record.spec,
        report=record.report,
        checks=record.checks,
        questions=record.questions,
        delivery=record.delivery,
        merge_commit=record.merge_commit,
        conflict_files=record.conflict_files,
        conflict_task=record.conflict_task,
        integration_note=record.integration_note,
    )


def task_raw(
    record: TaskRecord,
    project: Path,
    *,
    attempt: int | None = None,
) -> TaskRawResponse:
    """Read recorded raw CLI output lines for one attempt of ``record`` (OBS-02)."""
    task_id: TaskId = record.spec.id
    resolved_attempt = attempt if attempt is not None else _latest_raw_attempt(record, project)
    stream_file = raw_stream_path(project, task_id, resolved_attempt)
    if not stream_file.is_file():
        return TaskRawResponse(task=task_id, attempt=resolved_attempt, lines=())
    parsed: list[RawStreamLine] = []
    for raw_line in stream_file.read_text(encoding="utf-8", errors="replace").splitlines():
        if not raw_line.strip():
            continue
        try:
            parsed.append(RawStreamLine.model_validate_json(raw_line))
        except (ValidationError, ValueError):
            continue
    return TaskRawResponse(task=task_id, attempt=resolved_attempt, lines=tuple(parsed))


def _latest_raw_attempt(record: TaskRecord, project: Path) -> int:
    runs_dir = project / ".orchestra" / "runs" / record.spec.id
    if runs_dir.is_dir():
        numeric = [
            int(child.name)
            for child in runs_dir.iterdir()
            if child.is_dir() and child.name.isdigit() and int(child.name) >= 1
        ]
        if numeric:
            return max(numeric)
    return max(record.attempts, 1)


def mission_tasks(state: KernelState, mission: MissionId) -> list[TaskRecord]:
    """The mission's tasks in submission order."""
    tasks = [t for t in state.tasks.values() if t.spec.mission == mission]
    return sorted(tasks, key=lambda t: t.submitted_seq)


def _draft_views(run: UnattendedRun) -> tuple[UnattendedDraftView, ...]:
    submitted = dict(run.submitted)
    views: list[UnattendedDraftView] = []
    for index, draft in enumerate(run.drafts):
        state: Literal["pending", "submitted", "dropped", "skipped"] = "pending"
        if index in submitted:
            state = "submitted"
        elif index in run.dropped:
            state = "dropped"
        elif run.selected is not None and index not in run.selected:
            state = "skipped"
        views.append(
            UnattendedDraftView(
                index=index,
                title=draft.title,
                vendor=draft.routing.pin_vendor,
                state=state,
                task=submitted.get(index),
            )
        )
    return tuple(views)


def unattended_view(state: KernelState) -> UnattendedView | None:
    run = state.unattended
    if run is None:
        return None
    card = state.approvals.get(run.approval)
    return UnattendedView(
        status=run.status,
        approval=run.approval,
        approved=card is not None and card.status is ApprovalStatus.APPROVED,
        drafts=_draft_views(run),
        tickets=run.tickets,
        ticket_count=len(run.tickets),
        budget_pct=run.budget_pct,
        ends_at=run.ends_at,
        duration_minutes=run.duration_minutes,
        deferred=tuple(
            UnattendedDeferralView(
                at=d.at, kind=d.kind, task=d.task, subject=d.subject, reason=d.reason
            )
            for d in run.deferred
        ),
        end_reason=run.end_reason,
        morning_report=ended_run_report(state),
    )


def mission_summary(
    state: KernelState, mission_id: MissionId, mission: MissionState
) -> MissionSummary:
    counts = Counter(t.status.value for t in mission_tasks(state, mission_id))
    return MissionSummary(
        id=mission_id,
        title=mission.spec.title,
        status=mission.status.value,
        mode=mission.spec.mode.value,
        seat_holder=holder_text(mission.seat.holder) if mission.seat is not None else None,
        task_counts=dict(sorted(counts.items())),
        branches={bid: branch.title for bid, branch in sorted(mission.branches.items())},
        branch_statuses={
            bid: branch.status.value for bid, branch in sorted(mission.branches.items())
        },
        scoreboard=ScoreboardView(
            items=mission.scoreboard,
            done_count=sum(1 for item in mission.scoreboard if item.done),
            total=len(mission.scoreboard),
        ),
    )


def _proposer_commands(state: KernelState, approval: ApprovalState) -> bool | None:
    """Whether the proposer of a mission would command the mission its approval creates: not when
    its conversation already commands another mission (T-049, T-050)."""
    proposer = approval.proposer
    if approval.kind is not ApprovalKind.MISSION_PROPOSAL or proposer is None:
        return None
    hosted = is_hosted_brain(state, proposer.vendor, proposer.session)
    holder = session_identity(
        proposer.vendor, proposer.session, CHAT_BRAIN_ENTRY if hosted else None
    )
    return not commanded_by(state, holder)


def approval_summary(
    approval_id: ApprovalId, approval: ApprovalState, state: KernelState
) -> ApprovalSummary:
    return ApprovalSummary(
        proposer_commands=_proposer_commands(state, approval),
        id=approval_id,
        mission=approval.mission,
        kind=approval.kind.value,
        question=approval.question,
        task=approval.task,
        proposed_mission=approval.proposed_mission,
        budget_warnings=approval.budget_warnings,
        seat_transfer=approval.seat_transfer,
        repo_init=approval.repo_init,
        mission_lifecycle=approval.mission_lifecycle,
        night_budget=approval.night_budget,
        tool_permission=approval.tool_permission,
        deferred=approval.deferred,
    )


def job_summary(state: KernelState, job_id: JobId, job: JobState) -> JobSummary:
    task = state.tasks.get(job.task)
    hook = task.spec.on_job_done if task is not None else None
    return JobSummary(
        id=job_id,
        mission=job.mission,
        task=job.task,
        name=job.name,
        cmd=job.cmd,
        log_path=job.log_path,
        pid=job.pid,
        status=job.status.value,
        exit_code=job.exit_code,
        on_job_done_action=hook.action if hook is not None else None,
        follow_up_task=hook.task if hook is not None else None,
    )


def presence_view(state: KernelState) -> PresenceView:
    reason = away_reason(state)
    return PresenceView(present=reason is None, away_reason=reason, away_switch=state.away)


def status_view(
    state: KernelState,
    mission: MissionId | None = None,
    *,
    everything: bool = False,
    now: datetime | None = None,
) -> StatusView:
    """``GET /status``: every mission, plus the tasks and pending approvals of ``mission``
    (default: the only active mission; with several active and none named the caller is told to
    name one, T-049). With no mission selected and none active, ``tasks`` is empty and
    ``pending_approvals`` lists the pending approvals of every mission.

    With ``everything`` the tasks, approvals and jobs of every mission are listed (the console's
    task column filters them itself, T-044). The caller checks that ``mission`` exists.
    """
    selected = None if everything else resolve_mission(state, mission)
    if everything:
        tasks = sorted(state.tasks.values(), key=lambda t: t.submitted_seq)
    else:
        tasks = mission_tasks(state, selected) if selected is not None else []
    approvals = [
        approval_summary(approval_id, approval, state)
        for approval_id, approval in state.approvals.items()
        if approval.status is ApprovalStatus.PENDING
        and (selected is None or approval.mission is None or approval.mission == selected)
    ]
    jobs = [
        job_summary(state, job_id, job)
        for job_id, job in state.jobs.items()
        if selected is None or job.mission == selected
    ]
    return StatusView(
        seq=state.seq,
        active_missions=state.active_missions,
        autonomy=state.autonomy,
        missions=tuple(
            mission_summary(state, mission_id, m) for mission_id, m in state.missions.items()
        ),
        tasks=tuple(task_summary(t) for t in tasks),
        pending_approvals=tuple(approvals),
        jobs=tuple(jobs),
        unattended=unattended_view(state),
        presence=presence_view(state),
        kernel_now=now,
    )
