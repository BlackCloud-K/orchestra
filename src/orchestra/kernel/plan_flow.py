"""What the kernel does next with an unattended plan the user has approved (T-060).

Pure: the state, the configuration and the time in, the next event out. The effect runner calls
:func:`plan_steps` whenever it looks at the state, at start-up too, and commits the one event it
returns; the next look finds the next step. Because the next step is always derived from the
state, a restart in the middle can neither leave a draft unsubmitted nor submit one twice (the
reducer also refuses a second submission of the same draft).

The order, each its own event (ADR-04): ``approval.resolved`` (the user, with the ticks), then
``unattended.started``, then one ``task.submitted`` per ticked draft, in plan order.
"""

from datetime import datetime

from orchestra.kernel.commands import settle_submission
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.redlines import pool_spent_weekly_pct
from orchestra.kernel.reducers import InvalidEventError, KernelState, check
from orchestra.kernel.reducers.state import ApprovalStatus, UnattendedRun
from orchestra.kernel.reducers.unattended import pending_drafts
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventDraft, KernelActor
from orchestra.schemas.payloads import (
    PlanDraftRef,
    TaskSubmitted,
    UnattendedDraftDropped,
    UnattendedEnded,
    UnattendedStarted,
    UnattendedStatus,
    typed_draft,
)


def _start(
    state: KernelState, run: UnattendedRun, configs: LoadedConfigs, now: datetime
) -> EventDraft | None:
    card = state.approvals.get(run.approval)
    if not run.drafts or card is None or card.status is not ApprovalStatus.APPROVED:
        return None  # a plan of older logs is started by the commander (op=start)
    if run.selected is None:
        return None
    if run.ends_at <= now:
        # The user approved after the end time: there is no run to start.
        return typed_draft(
            UnattendedEnded(approval=run.approval, reason="expired", started=False),
            actor=KernelActor(),
        )
    baseline = {vendor: pool_spent_weekly_pct(state, vendor, configs) for vendor in Vendor}
    return typed_draft(
        UnattendedStarted(approval=run.approval, baseline=baseline), actor=KernelActor()
    )


def _submit(state: KernelState, run: UnattendedRun, index: int, now: datetime) -> EventDraft:
    draft = run.drafts[index]
    try:
        spec = settle_submission(state, draft)
        submit = typed_draft(
            TaskSubmitted(spec=spec, plan_draft=PlanDraftRef(approval=run.approval, index=index)),
            actor=KernelActor(),
            mission=spec.mission,
            branch=spec.branch,
        )
        check(state, submit)
    except InvalidEventError as exc:
        return typed_draft(
            UnattendedDraftDropped(
                approval=run.approval,
                index=index,
                title=draft.title,
                reason=f"{exc.reason}. {exc.hint}",
                at=now,
            ),
            actor=KernelActor(),
        )
    return submit


def plan_steps(state: KernelState, configs: LoadedConfigs, now: datetime) -> tuple[EventDraft, ...]:
    """The next event of the approved plan, or nothing: ``unattended.started``, then the next
    draft's ``task.submitted`` (or ``unattended.draft_dropped`` when it cannot be submitted)."""
    run = state.unattended
    if run is None:
        return ()
    if run.status is UnattendedStatus.PLANNED:
        step = _start(state, run, configs, now)
        return () if step is None else (step,)
    if run.status is UnattendedStatus.ACTIVE and (pending := pending_drafts(run)):
        return (_submit(state, run, pending[0], now),)
    return ()
