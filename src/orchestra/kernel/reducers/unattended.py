"""The unattended run: plan, start, end (T-054a).

A plan is put to the user as a night-plan approval; the run may start only after the user has
approved that card. Time never enters here: the end is an event written when the ``ends_at``
timer has fired (ADR-08).
"""

from datetime import timedelta

from orchestra.kernel.reducers.context import Ctx
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    ApprovalState,
    ApprovalStatus,
    BudgetChange,
    Deferral,
    KernelState,
    UnattendedRun,
)
from orchestra.schemas.common import ApprovalId, TaskId
from orchestra.schemas.events import BrainActor, KernelActor, UserActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    PlanDraftRef,
    UnattendedBudgetChanged,
    UnattendedDeferred,
    UnattendedDraftDropped,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UnattendedStatus,
)


def _project_scope(ctx: Ctx) -> None:
    if ctx.mission is not None or ctx.branch is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"{ctx.type} does not belong to a mission or branch",
            "Omit mission and branch from the event envelope",
        )


def _may_command(ctx: Ctx, what: str) -> None:
    if not isinstance(ctx.actor, UserActor | BrainActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the user or a commander session can {what}",
            "Ask through the console, the CLI or a commander session",
        )


def pending_drafts(run: UnattendedRun) -> tuple[int, ...]:
    """The approved drafts that are neither submitted nor given up yet, in plan order (T-060)."""
    done = {index for index, _ in run.submitted} | set(run.dropped)
    return tuple(index for index in run.selected or () if index not in done)


def refuse_if_active(state: KernelState) -> None:
    """A project has one run at a time: a plan cannot be put while one is running."""
    run = state.unattended
    if run is not None and run.status is UnattendedStatus.ACTIVE:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"an unattended run is already active (plan {run.approval}, ends at {run.ends_at})",
            "End it with the unattended tool (op=end), then plan again",
        )


def request_budget_card(state: KernelState, ctx: Ctx, p: ApprovalRequested) -> KernelState:
    """The card of a commander's budget change (T-054b): project-wide, for a run that is planned
    or active. A newer card for the same run replaces a pending older one."""
    _project_scope(ctx)
    if not isinstance(ctx.actor, BrainActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only a commander session asks the user for a budget change this way",
            "The user changes the budget directly (unattended tool, op=budget)",
        )
    proposal = p.night_budget
    if (
        proposal is None
        or p.task is not None
        or p.decision is not None
        or p.mission_update is not None
    ):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "night_budget approval needs night_budget and nothing that names a task or decision",
            "Provide night_budget (plan, budget_pct) only",
        )
    run = state.unattended
    if run is None or run.approval != proposal.plan or run.status is UnattendedStatus.ENDED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"there is no planned or running unattended run for {proposal.plan}",
            "A budget change applies to one run only; plan a new run with the budget wanted",
        )
    state = withdraw_budget_cards(state, proposal.plan, "replaced by a newer budget request")
    card = ApprovalState(
        mission=None,
        kind=p.kind,
        question=p.question,
        night_budget=proposal,
        proposer=ctx.actor,
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: card}})


def _plan_approval(state: KernelState, approval: ApprovalId) -> ApprovalState:
    found = state.approvals.get(approval)
    if found is None or found.kind is not ApprovalKind.NIGHT_PLAN:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"approval {approval} is not a night plan",
            "Plan with the unattended tool (op=plan); it opens the approval",
        )
    return found


def _withdraw(state: KernelState, approval: ApprovalId, reason: str) -> KernelState:
    """Close a night-plan card that is still pending; the kernel, not the user, rejects it."""
    found = state.approvals.get(approval)
    if found is None or found.status is not ApprovalStatus.PENDING:
        return state
    closed = found.model_copy(update={"status": ApprovalStatus.REJECTED, "closed_reason": reason})
    return state.model_copy(update={"approvals": {**state.approvals, approval: closed}})


def planned(state: KernelState, ctx: Ctx, p: UnattendedPlanned) -> KernelState:
    _project_scope(ctx)
    _may_command(ctx, "put an unattended plan to the user")
    refuse_if_active(state)
    card = _plan_approval(state, p.approval)
    if card.status is not ApprovalStatus.PENDING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was already {card.status}",
            "Plan again; that opens a new approval",
        )
    missing = [task for task in p.tickets if task not in state.tasks]
    if missing:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"the plan lists work orders that do not exist: {', '.join(missing)}",
            "Plan with work order drafts (tasks); the kernel submits them after the approval",
        )
    previous = state.unattended
    if previous is not None and previous.status is UnattendedStatus.PLANNED:
        state = _withdraw(state, previous.approval, "replaced by a newer unattended plan")
    run = UnattendedRun(
        status=UnattendedStatus.PLANNED,
        approval=p.approval,
        tickets=p.tickets,
        drafts=p.drafts,
        budget_pct=p.budget_pct,
        ends_at=p.ends_at,
        duration_minutes=p.duration_minutes,
        thread=p.thread,
    )
    return state.model_copy(update={"unattended": run})


def select_drafts(state: KernelState, p: ApprovalResolved) -> KernelState:
    """The user approved the night-plan card ``p.approval``: record which drafts to submit (all
    of them unless the answer names some), apply the changes the approval carries (budget, end)
    and fix the end time of a plan written as a duration, counted from the approval (T-064). A
    plan of older logs has no drafts (T-060)."""
    run = state.unattended
    if run is None or run.approval != p.approval or run.status is not UnattendedStatus.PLANNED:
        return state
    update: dict[str, object] = {}
    if run.drafts:
        chosen = tuple(range(len(run.drafts))) if p.selected is None else p.selected
        if (
            not chosen
            or len(set(chosen)) != len(chosen)
            or any(index >= len(run.drafts) for index in chosen)
        ):
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"selected must name at least one of the {len(run.drafts)} drafts of plan "
                f"{p.approval}, each once (got {list(chosen)})",
                "Tick at least one work order, or reject the plan",
            )
        update["selected"] = tuple(sorted(chosen))
    elif p.selected is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"plan {p.approval} lists work orders, not drafts, so there is nothing to tick",
            "Approve without selected",
        )
    update.update(_approved_end(run, p))
    if p.budget_pct is not None:
        update["budget_pct"] = p.budget_pct
    return state.model_copy(update={"unattended": run.model_copy(update=update)})


def _approved_end(run: UnattendedRun, p: ApprovalResolved) -> dict[str, object]:
    """The end time the run has once approved: a duration counts from the approval, a clock time
    stays what it was written as, and an approval may change either (T-064)."""
    duration = run.duration_minutes
    ends_at = run.ends_at
    if p.ends_at is not None:
        duration, ends_at = None, p.ends_at
    elif p.ends_in_minutes is not None:
        duration = p.ends_in_minutes
    if duration is not None:
        if p.at is None:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"the approval of plan {p.approval} does not say when it was given, so a "
                "duration cannot be counted from it",
                "Approve through the kernel's API, which adds the time",
            )
        ends_at = p.at + timedelta(minutes=duration)
    elif p.at is not None and ends_at <= p.at:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"the plan's end time {ends_at.isoformat(timespec='minutes')} has already passed "
            f"({p.at.isoformat(timespec='minutes')} now)",
            "Approve again with ends_in_minutes (counted from the approval), or reject the plan",
        )
    return {"ends_at": ends_at, "duration_minutes": None}


def note_submission(state: KernelState, ctx: Ctx, ref: PlanDraftRef, task: TaskId) -> KernelState:
    """A work order was submitted from draft ``ref`` of the running plan: record it, and let the
    plan own the work order. Only the kernel submits drafts, each once (T-060)."""
    _kernel_only(ctx)
    run = state.unattended
    if run is None or run.approval != ref.approval or run.status is not UnattendedStatus.ACTIVE:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"there is no running unattended plan {ref.approval} to submit a draft of",
            "Drafts are submitted by the kernel once the user has approved the plan",
        )
    if ref.index not in pending_drafts(run):
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"draft {ref.index} of plan {ref.approval} was not approved, or is already settled",
            "Nothing to do: the kernel submits each approved draft once",
        )
    update = {"tickets": (*run.tickets, task), "submitted": (*run.submitted, (ref.index, task))}
    return state.model_copy(update={"unattended": run.model_copy(update=update)})


def _kernel_only(ctx: Ctx) -> None:
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the kernel submits the drafts of an approved plan",
            "Plan with the unattended tool; approving the plan submits the drafts",
        )


def draft_dropped(state: KernelState, ctx: Ctx, p: UnattendedDraftDropped) -> KernelState:
    """The kernel gave up on an approved draft that cannot be submitted (T-060)."""
    _project_scope(ctx)
    _kernel_only(ctx)
    run = state.unattended
    if run is None or run.approval != p.approval or run.status is not UnattendedStatus.ACTIVE:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"there is no running unattended plan {p.approval} to give up a draft of",
            "Nothing to do",
        )
    if p.index not in pending_drafts(run):
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"draft {p.index} of plan {p.approval} was not approved, or is already settled",
            "Nothing to do",
        )
    item = Deferral(at=p.at, kind="dropped_draft", task=None, subject=p.title, reason=p.reason)
    update = {"dropped": (*run.dropped, p.index), "deferred": (*run.deferred, item)}
    return state.model_copy(update={"unattended": run.model_copy(update=update)})


def started(state: KernelState, ctx: Ctx, p: UnattendedStarted) -> KernelState:
    _project_scope(ctx)
    if not isinstance(ctx.actor, KernelActor):  # the kernel starts an approved plan (T-060)
        _may_command(ctx, "start an unattended run")
    run = state.unattended
    if run is None or run.status is UnattendedStatus.ENDED or run.approval != p.approval:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"there is no planned unattended run for {p.approval}",
            "Plan one with the unattended tool (op=plan) and wait for the user's approval",
        )
    if run.status is UnattendedStatus.ACTIVE:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"the unattended run for {p.approval} is already active",
            "Nothing to do; end it with op=end when it should stop",
        )
    card = state.approvals.get(p.approval)
    if card is None or card.status is not ApprovalStatus.APPROVED:
        shown = "missing" if card is None else str(card.status)
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"the plan {p.approval} is not approved (its approval is {shown})",
            "Ask the user whether they approve the plan; record their answer with approval_record",
        )
    if run.drafts and run.selected is None:
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"the plan {p.approval} has drafts and the user has not chosen which to run",
            "Ask the user whether they approve the plan",
        )
    active = run.model_copy(update={"status": UnattendedStatus.ACTIVE, "baseline": p.baseline})
    return state.model_copy(update={"unattended": active})


def ended(state: KernelState, ctx: Ctx, p: UnattendedEnded) -> KernelState:
    _project_scope(ctx)
    run = state.unattended
    if run is None or run.approval != p.approval or run.status is UnattendedStatus.ENDED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"there is no running or planned unattended run for {p.approval}",
            "Nothing to end; GET /api/v1/status shows the current run",
        )
    card = state.approvals.get(p.approval)
    unstarted_expiry = (
        p.reason == "expired"
        and run.status is UnattendedStatus.PLANNED
        and card is not None
        and card.status is ApprovalStatus.APPROVED
    )
    if p.reason != "requested":
        # The kernel also ends a plan whose time ran out before the user approved it (T-060).
        if not isinstance(ctx.actor, KernelActor) or (
            run.status is not UnattendedStatus.ACTIVE and not unstarted_expiry
        ):
            raise InvalidEventError(
                RejectCode.NOT_AUTHORIZED,
                f"only the kernel ends an active run because of '{p.reason}'",
                "End it early with op=end",
            )
    else:
        _may_command(ctx, "end an unattended run")
    if run.status is UnattendedStatus.PLANNED:
        state = _withdraw(state, p.approval, "the plan was withdrawn before it started")
    state = withdraw_budget_cards(state, p.approval, "the run it concerned has ended")
    over = run.model_copy(
        update={
            "status": UnattendedStatus.ENDED,
            "end_reason": p.reason,
            "end_spent": dict(p.spent),
            "end_started": p.started,
        }
    )
    return state.model_copy(update={"unattended": over})


def deferred(state: KernelState, ctx: Ctx, p: UnattendedDeferred) -> KernelState:
    """Put an item off until morning (T-055). Only the kernel writes this (the scheduler for a
    dispatch, the command layer for an approval request outside the plan), and only while the
    run is active; whether it was already put off is the writer's question."""
    _project_scope(ctx)
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the kernel puts something off until morning",
            "Ask the user through an approval request when no unattended run is active",
        )
    run = state.unattended
    if run is None or run.approval != p.approval or run.status is not UnattendedStatus.ACTIVE:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"there is no active unattended run for {p.approval} to put anything off in",
            "Deferral applies only while the run is active; outside it, ask the user directly",
        )
    if p.task is not None and p.task not in state.tasks:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"work order {p.task} does not exist",
            "Check the work order id",
        )
    item = Deferral(at=p.at, kind=p.kind, task=p.task, subject=p.subject, reason=p.reason)
    return state.model_copy(
        update={"unattended": run.model_copy(update={"deferred": (*run.deferred, item)})}
    )


def withdraw_budget_cards(state: KernelState, plan: ApprovalId, reason: str) -> KernelState:
    """Close the pending ``night_budget`` cards of the run of ``plan``; the kernel rejects them."""
    for key, card in state.approvals.items():
        proposal = card.night_budget
        if (
            card.kind is ApprovalKind.NIGHT_BUDGET
            and proposal is not None
            and proposal.plan == plan
            and card.status is ApprovalStatus.PENDING
        ):
            state = _withdraw(state, key, reason)
    return state


def budget_changed(state: KernelState, ctx: Ctx, p: UnattendedBudgetChanged) -> KernelState:
    _project_scope(ctx)
    run = state.unattended
    if run is None or run.approval != p.approval or run.status is UnattendedStatus.ENDED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"there is no planned or running unattended run for {p.approval} to change the "
            "budget of",
            "A budget change applies to one run only; plan a new run with the budget wanted",
        )
    if p.previous_pct != run.budget_pct:
        raise InvalidEventError(
            RejectCode.STALE_STATE,
            f"the budget is {run.budget_pct:g}%, not {p.previous_pct:g}%",
            "Read the run in GET /api/v1/status and ask again",
        )
    if p.requested_by != "commander":
        # Since T-059 every change is written at once: no card, and the field is absent.
        _may_command(ctx, "change the budget of an unattended run")
        if p.card is not None:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                "a budget change the user asked for carries no approval",
                "Omit card, or set requested_by to commander",
            )
    else:
        # Older logs only: a commander's change waited for an approved ``night_budget`` card.
        card = state.approvals.get(p.card) if p.card is not None else None
        proposal = card.night_budget if card is not None else None
        if (
            card is None
            or card.kind is not ApprovalKind.NIGHT_BUDGET
            or card.status is not ApprovalStatus.APPROVED
            or proposal is None
            or proposal.plan != p.approval
            or proposal.budget_pct != p.budget_pct
        ):
            raise InvalidEventError(
                RejectCode.NOT_AUTHORIZED,
                "a budget change the commander asked for needs the user's approval of exactly "
                "that budget",
                "Change the budget with the unattended tool (op=budget, budget_pct, reason)",
            )
    update: dict[str, object] = {"budget_pct": p.budget_pct}
    if run.status is UnattendedStatus.ACTIVE:
        change = BudgetChange(
            at=p.at, previous_pct=p.previous_pct, budget_pct=p.budget_pct, reason=p.reason
        )
        update["budget_changes"] = (*run.budget_changes, change)
    return state.model_copy(update={"unattended": run.model_copy(update=update)})


def drop_rejected(state: KernelState, approval: ApprovalId) -> KernelState:
    """After the user rejected the night-plan card ``approval``: if that plan is still the
    planned run, no run is left."""
    run = state.unattended
    if run is not None and run.approval == approval and run.status is UnattendedStatus.PLANNED:
        return state.model_copy(update={"unattended": None})
    return state
