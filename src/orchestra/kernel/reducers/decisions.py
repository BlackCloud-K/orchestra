"""Decisions with versions and the supersede cascade (DEC-01, INT-01..03), and approvals
(DEC-05..07)."""

from orchestra.kernel.reducers import unattended
from orchestra.kernel.reducers.context import (
    MISSION_FINISHED,
    Ctx,
    authorize_command,
    get_mission,
    get_open_mission,
    get_task,
    require_active_decision,
    same_session,
)
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    ApprovalState,
    ApprovalStatus,
    DecisionState,
    DecisionVersion,
    IntegrationStatus,
    KernelState,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.reducers.tasks import (
    FINISHED,
    IN_FLIGHT,
    NON_TERMINAL,
    NOT_STARTED,
    put_task,
    put_tasks,
    settle,
    step,
)
from orchestra.schemas.common import MissionId, TaskId
from orchestra.schemas.decision import DecisionLevel, DecisionRecord
from orchestra.schemas.events import BrainActor, KernelActor, UserActor
from orchestra.schemas.payloads import (
    SPOKEN_CHANNELS,
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    ConsentChannel,
    DecisionRecorded,
    DecisionSuperseded,
    ToolPermissionDeferred,
    ToolPermissionNotified,
    ToolPermissionReused,
    ToolPermissionReuseGranted,
)
from orchestra.schemas.spec import SupersedeAction


def _check_record_scope(record: DecisionRecord, mission_id: MissionId) -> None:
    if record.mission != mission_id:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"decision {record.ref} is for mission {record.mission}, but the event envelope "
            f"names {mission_id}",
            "Make the envelope's mission match the record",
        )


def recorded(state: KernelState, ctx: Ctx, p: DecisionRecorded) -> KernelState:
    record = p.record
    mission_id, mission = get_open_mission(state, ctx)
    _check_record_scope(record, mission_id)
    if record.supersedes is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"decision {record.ref} supersedes {record.supersedes}",
            "Use decision.superseded to replace a decision, so its tasks are handled",
        )
    if record.id in state.decisions:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"decision {record.id} already exists",
            "Use a new decision id, or supersede the existing decision",
        )
    if record.level is not DecisionLevel.L0:
        authorize_command(mission_id, mission, ctx.actor, what=f"record {record.level} decisions")
    decisions = {
        **state.decisions,
        record.id: DecisionState(versions=(DecisionVersion(record=record),)),
    }
    return state.model_copy(update={"decisions": decisions})


def _cascade_trigger(
    task: TaskRecord, actions: dict[TaskId, SupersedeAction], task_id: TaskId
) -> str | None:
    """Which supersede edge applies to a task of the old decision version (INT-02)."""
    status = task.status
    if status in NOT_STARTED or (status is TaskStatus.BLOCKED and task.blocked_by_approval):
        return "decision.superseded:cancel"
    if status in IN_FLIGHT:
        action = actions.get(task_id, task.spec.on_superseded)
        return f"decision.superseded:{action.value}"
    if status in FINISHED:
        return "decision.superseded:mark"
    return None  # cancelled or rejected: nothing left to do


def superseded(state: KernelState, ctx: Ctx, p: DecisionSuperseded) -> KernelState:
    record, old = p.record, p.old
    mission_id, mission = get_open_mission(state, ctx)
    _check_record_scope(record, mission_id)
    require_active_decision(state, mission_id, old)
    if record.id != old.id and record.id in state.decisions:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"decision {record.id} already exists",
            f"Record the replacement as {old.id} v{old.version + 1} or under a new id",
        )
    authorize_command(mission_id, mission, ctx.actor, what="supersede decisions")

    affected = {
        task_id: task for task_id, task in state.tasks.items() if task.spec.from_decision == old
    }
    actions = {d.task: d.action for d in p.dispositions}
    for task_id in actions:
        task = affected.get(task_id)
        if task is None or task.status not in IN_FLIGHT or task.blocked_by_approval:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"disposition for {task_id}: only running tasks of {old} take a disposition",
                "List only tasks of the superseded version that are dispatched, running, "
                "delivered or being verified",
            )

    changed: dict[TaskId, TaskRecord] = {}
    for task_id, task in affected.items():
        trigger = _cascade_trigger(task, actions, task_id)
        if trigger is None:
            continue
        new = step(task_id, task, trigger).model_copy(update={"superseded": True})
        if new.status is TaskStatus.CANCELLED:
            new = new.model_copy(update={"end_reason": f"decision {old} was superseded"})
        changed[task_id] = new
    state = put_tasks(state, changed)

    new_ref = record.ref
    old_state = state.decisions[old.id]
    versions = list(old_state.versions)
    versions[old.version - 1] = versions[old.version - 1].model_copy(
        update={"superseded_by": new_ref}
    )
    decisions = dict(state.decisions)
    if record.id == old.id:
        versions.append(DecisionVersion(record=record))
        decisions[old.id] = DecisionState(versions=tuple(versions))
    else:
        decisions[old.id] = DecisionState(versions=tuple(versions))
        decisions[record.id] = DecisionState(versions=(DecisionVersion(record=record),))
    return state.model_copy(update={"decisions": decisions})


# ---------------------------------------------------------------------------- approvals


def _request_mission_lifecycle(state: KernelState, ctx: Ctx, p: ApprovalRequested) -> KernelState:
    if p.mission_lifecycle is None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "mission_lifecycle approval requires mission_lifecycle details",
            "Provide mission_lifecycle in the payload",
        )
    if p.mission_lifecycle.action == "reopen":
        mission_id, mission = get_mission(state, ctx)
        if mission.seat is not None:
            authorize_command(mission_id, mission, ctx.actor, what="reopen mission")
    else:
        mission_id, mission = get_open_mission(state, ctx)
        if p.mission_lifecycle.action != "complete":
            # Any brain may ask the user to complete a mission (T-049); the user decides.
            authorize_command(
                mission_id, mission, ctx.actor, what=f"{p.mission_lifecycle.action} mission"
            )
    approval = ApprovalState(
        mission=mission_id,
        kind=p.kind,
        question=p.question,
        mission_lifecycle=p.mission_lifecycle,
        # The brain that asks to reopen or activate commands the mission once it is approved
        # and nobody commands it (T-075).
        proposer=(
            ctx.actor
            if isinstance(ctx.actor, BrainActor) and p.mission_lifecycle.action != "complete"
            else None
        ),
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: approval}})


def _request_night_plan(state: KernelState, ctx: Ctx, p: ApprovalRequested) -> KernelState:
    """The card of an unattended plan (T-054a): project-wide, so no mission. The plan itself is
    in the ``unattended.planned`` event that follows; the question lists it for the user."""
    if ctx.mission is not None or ctx.branch is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "night_plan approvals do not belong to a mission or branch",
            "Omit mission and branch from the event envelope",
        )
    if not isinstance(ctx.actor, UserActor | BrainActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the user or a commander session can put an unattended plan to the user",
            "Plan with the unattended tool from a commander session",
        )
    if p.task is not None or p.decision is not None or p.mission_update is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "night_plan cannot reference task, decision, or mission_update",
            "Remove task, decision, and mission_update from night_plan",
        )
    unattended.refuse_if_active(state)
    approval = ApprovalState(
        mission=None,
        kind=p.kind,
        question=p.question,
        proposer=ctx.actor if isinstance(ctx.actor, BrainActor) else None,
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: approval}})


def _request_tool_permission(state: KernelState, ctx: Ctx, p: ApprovalRequested) -> KernelState:
    """A chat brain's CLI asks to use a tool (T-079): project-wide, so no mission; the brain
    that asked is the proposer, so it may record the user's answer given in the chat."""
    if ctx.mission is not None or ctx.branch is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "tool_permission approvals do not belong to a mission or branch",
            "Omit mission and branch from the event envelope",
        )
    if not isinstance(ctx.actor, BrainActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only a brain session can ask to use a tool",
            "Ask from the session whose CLI wants to run the tool",
        )
    if p.tool_permission is None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "tool_permission approval requires tool_permission details",
            "Provide tool_permission in the payload",
        )
    if p.task is not None or p.decision is not None or p.mission_update is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "tool_permission cannot reference task, decision, or mission_update",
            "Remove task, decision, and mission_update from tool_permission",
        )
    approval = ApprovalState(
        mission=None,
        kind=p.kind,
        question=p.question,
        tool_permission=p.tool_permission,
        proposer=ctx.actor,
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: approval}})


_SPECIAL_REQUESTERS = {
    ApprovalKind.TOOL_PERMISSION: _request_tool_permission,
    ApprovalKind.MISSION_LIFECYCLE: _request_mission_lifecycle,
    ApprovalKind.NIGHT_PLAN: _request_night_plan,
    ApprovalKind.NIGHT_BUDGET: unattended.request_budget_card,
}


def _check_merge_mission(state: KernelState, p: ApprovalRequested) -> None:
    """``merge_mission`` belongs to a ``merge_main`` approval and names a mission that exists."""
    if p.merge_mission is not None and (
        p.kind is not ApprovalKind.MERGE_MAIN or p.merge_mission not in state.missions
    ):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"merge_mission {p.merge_mission} is not a mission of a merge_main approval",
            "Name an existing mission, and only on a merge_main approval",
        )


def approval_requested(state: KernelState, ctx: Ctx, p: ApprovalRequested) -> KernelState:
    if p.approval in state.approvals:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"approval {p.approval} already exists",
            "Use a new approval id",
        )
    if p.kind is ApprovalKind.MISSION_PROPOSAL:
        if ctx.mission is not None:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                "mission_proposal approvals do not belong to an existing mission",
                "Omit the envelope mission for mission_proposal",
            )
        if p.proposed_mission is None:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                "mission_proposal approval requires proposed_mission",
                "Provide proposed_mission in the payload",
            )
        if p.task is not None or p.decision is not None or p.mission_update is not None:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                "mission_proposal cannot reference task, decision, or mission_update",
                "Remove task, decision, and mission_update from mission_proposal",
            )
        approval = ApprovalState(
            mission=None,
            kind=p.kind,
            question=p.question,
            proposed_mission=p.proposed_mission,
            budget_warnings=p.budget_warnings,
            proposer=ctx.actor if isinstance(ctx.actor, BrainActor) else None,
        )
        return state.model_copy(update={"approvals": {**state.approvals, p.approval: approval}})

    if (request := _SPECIAL_REQUESTERS.get(p.kind)) is not None:
        return request(state, ctx, p)

    mission_id, mission = get_open_mission(state, ctx)
    if p.kind is ApprovalKind.SEAT_TRANSFER:
        if p.seat_transfer is None or p.seat_transfer.mission != mission_id:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                "seat_transfer approval requires seat_transfer matching the envelope mission",
                "Provide seat_transfer with matching mission id",
            )
        approval = ApprovalState(
            mission=mission_id,
            kind=p.kind,
            question=p.question,
            seat_transfer=p.seat_transfer,
        )
        return state.model_copy(update={"approvals": {**state.approvals, p.approval: approval}})

    authorize_command(mission_id, mission, ctx.actor, what="ask for approvals")
    if p.kind is ApprovalKind.REPO_INIT:
        return _request_repo_init(state, mission_id, p)
    if p.mission_update is not None and p.mission_update.id != mission_id:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"the proposed mission description is for {p.mission_update.id}, not {mission_id}",
            "A mission's id cannot change",
        )
    if p.decision is not None and state.decision_version(p.decision) is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"decision {p.decision} does not exist",
            "Check the decision id and version",
        )
    _check_merge_mission(state, p)
    if p.task is not None:
        task = step(p.task, get_task(state, ctx, p.task), "approval.requested")
        state = put_task(state, p.task, task.model_copy(update={"blocked_by_approval": p.approval}))
    approval = ApprovalState(
        mission=mission_id,
        kind=p.kind,
        question=p.question,
        task=p.task,
        decision=p.decision,
        mission_update=p.mission_update,
        requirements_sha256=p.requirements_sha256,
        merge_mission=p.merge_mission,
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: approval}})


def _same_brain(actor: BrainActor, other: BrainActor) -> bool:
    return actor.vendor is other.vendor and actor.session == other.session


def _brain_may_answer(state: KernelState, actor: BrainActor, approval: ApprovalState) -> bool:
    """Whether a brain session is one the user's answer may be recorded through (T-064): the one
    that asked, a party of the seat transfer, or the commander of the mission concerned (for a
    project-wide approval, of any active mission)."""
    if approval.proposer is not None and _same_brain(actor, approval.proposer):
        return True
    transfer = approval.seat_transfer
    if transfer is not None:
        return same_session(actor, transfer.to_holder) or same_session(actor, transfer.from_holder)
    missions = (approval.mission,) if approval.mission is not None else state.active_missions
    for mission_id in missions:
        mission = state.missions.get(mission_id)
        if (
            mission is not None
            and mission.seat is not None
            and same_session(actor, mission.seat.holder)
        ):
            return True
    return False


def _authorize_resolution(
    state: KernelState, ctx: Ctx, p: ApprovalResolved, approval: ApprovalState, what: str
) -> None:
    """Who may resolve a night plan, mission proposal, seat transfer or repo init. The user does,
    in the console or the CLI. Since T-064 a brain may too, when it records the user's own words
    (native consent): approving is the user's decision, wherever they say it. A brain that
    cannot be shown to be the one concerned is refused."""
    actor = ctx.actor
    if isinstance(actor, UserActor) and actor.entry in ("console", "cli"):
        return
    if isinstance(actor, BrainActor):
        if p.consent.channel not in SPOKEN_CHANNELS:
            raise InvalidEventError(
                RejectCode.NOT_AUTHORIZED,
                f"{what} {p.approval} cannot be resolved through the console channel from a "
                "brain session",
                "Ask the user in this conversation, then record the question and the user's "
                "answer verbatim with approval_record",
            )
        if not _brain_may_answer(state, actor, approval):
            raise InvalidEventError(
                RejectCode.NOT_AUTHORIZED,
                f"{what} {p.approval} concerns another session than this one",
                "Ask the session that proposed it, or its commander, to record the user's answer",
            )
        asked = (p.consent.question or "").strip()
        if asked != approval.question.strip():
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"the question put to the user does not match approval {p.approval}'s question",
                "Ask the user the exact question of the approval request and record their answer",
            )
        return
    raise InvalidEventError(
        RejectCode.NOT_AUTHORIZED,
        f"{what} {p.approval} can only be resolved by the user or by a brain session that "
        "records the user's own words",
        "Ask the user in the conversation and record the answer verbatim with approval_record, "
        "or let the user answer in the console or the CLI",
    )


def _resolve_mission_proposal(
    state: KernelState, ctx: Ctx, p: ApprovalResolved, approval: ApprovalState
) -> KernelState:
    if ctx.mission is not None:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"mission_proposal {p.approval} does not belong to mission {ctx.mission}",
            "Omit the envelope mission when resolving a mission_proposal",
        )
    if approval.status is not ApprovalStatus.PENDING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was already {approval.status}",
            "Request a new approval if the matter must be decided again",
        )
    _authorize_resolution(state, ctx, p, approval, "mission proposal")
    status = ApprovalStatus.APPROVED if p.approved else ApprovalStatus.REJECTED
    resolved = approval.model_copy(
        update={"status": status, "consent": p.consent, "utterance_seq": p.utterance_seq}
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: resolved}})


def _active_mission_tasks(
    state: KernelState, mission_id: MissionId
) -> list[tuple[TaskId, TaskRecord]]:
    return [
        (tid, t)
        for tid, t in state.tasks.items()
        if t.spec.mission == mission_id
        and (
            t.status in NON_TERMINAL
            or (t.status is TaskStatus.VERIFIED and t.integration is IntegrationStatus.REQUESTED)
        )
    ]


def _resolve_seat_transfer(
    state: KernelState, ctx: Ctx, p: ApprovalResolved, approval: ApprovalState
) -> KernelState:
    mission_id, _ = get_mission(state, ctx)
    if approval.mission != mission_id:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"approval {p.approval} does not exist in mission {mission_id}",
            "Check the approval id",
        )
    if approval.status is not ApprovalStatus.PENDING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was already {approval.status}",
            "Request a new approval if the matter must be decided again",
        )
    _authorize_resolution(state, ctx, p, approval, "seat transfer")
    if p.approved:
        busy = _active_mission_tasks(state, mission_id)
        if busy:
            listed = ", ".join(f"{tid} ({t.status.value})" for tid, t in busy)
            raise InvalidEventError(
                RejectCode.CONFLICT,
                f"mission {mission_id} has unfinished tasks: {listed}",
                "Wait for them to finish or cancel them before transferring the command seat",
            )
    status = ApprovalStatus.APPROVED if p.approved else ApprovalStatus.REJECTED
    resolved = approval.model_copy(
        update={"status": status, "consent": p.consent, "utterance_seq": p.utterance_seq}
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: resolved}})


def _request_repo_init(
    state: KernelState, mission_id: MissionId, p: ApprovalRequested
) -> KernelState:
    if p.repo_init is None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "repo_init approval requires repo_init details",
            "Provide repo_init in the payload",
        )
    if p.task is not None or p.decision is not None or p.mission_update is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "repo_init cannot reference task, decision, or mission_update",
            "Remove task, decision, and mission_update from repo_init",
        )
    approval = ApprovalState(
        mission=mission_id,
        kind=p.kind,
        question=p.question,
        repo_init=p.repo_init,
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: approval}})


def _resolve_repo_init(
    state: KernelState, ctx: Ctx, p: ApprovalResolved, approval: ApprovalState
) -> KernelState:
    mission_id, _ = get_mission(state, ctx)
    if approval.mission != mission_id:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"approval {p.approval} does not exist in mission {mission_id}",
            "Check the approval id",
        )
    if approval.status is not ApprovalStatus.PENDING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was already {approval.status}",
            "Request a new approval if the matter must be decided again",
        )
    _authorize_resolution(state, ctx, p, approval, "repo init")
    status = ApprovalStatus.APPROVED if p.approved else ApprovalStatus.REJECTED
    resolved = approval.model_copy(
        update={"status": status, "consent": p.consent, "utterance_seq": p.utterance_seq}
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: resolved}})


def _resolve_night_plan(
    state: KernelState, ctx: Ctx, p: ApprovalResolved, approval: ApprovalState
) -> KernelState:
    if ctx.mission is not None:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"{approval.kind} {p.approval} does not belong to mission {ctx.mission}",
            f"Omit the envelope mission when resolving a {approval.kind}",
        )
    if approval.status is not ApprovalStatus.PENDING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was already {approval.status}",
            "Plan again if the matter must be decided again",
        )
    _authorize_resolution(state, ctx, p, approval, "night plan")
    status = ApprovalStatus.APPROVED if p.approved else ApprovalStatus.REJECTED
    resolved = approval.model_copy(
        update={"status": status, "consent": p.consent, "utterance_seq": p.utterance_seq}
    )
    after = state.model_copy(update={"approvals": {**state.approvals, p.approval: resolved}})
    if p.approved:
        if approval.kind is ApprovalKind.NIGHT_PLAN:
            return unattended.select_drafts(after, p)
        return after
    if approval.kind is ApprovalKind.NIGHT_BUDGET:
        return after  # a rejected budget card leaves the run as it was
    return unattended.drop_rejected(after, p.approval)


def _resolve_tool_permission(
    state: KernelState, ctx: Ctx, p: ApprovalResolved, approval: ApprovalState
) -> KernelState:
    if ctx.mission is not None:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"tool_permission {p.approval} does not belong to mission {ctx.mission}",
            "Omit the envelope mission when resolving a tool_permission",
        )
    if approval.status is not ApprovalStatus.PENDING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was already {approval.status}",
            "The brain asks again if it still needs the tool",
        )
    _authorize_resolution(state, ctx, p, approval, "tool permission")
    status = ApprovalStatus.APPROVED if p.approved else ApprovalStatus.REJECTED
    resolved = approval.model_copy(
        update={"status": status, "consent": p.consent, "utterance_seq": p.utterance_seq}
    )
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: resolved}})


def _tool_permission_of(state: KernelState, approval_id: str, what: str) -> ApprovalState:
    found = state.approvals.get(approval_id)
    if found is None or found.kind is not ApprovalKind.TOOL_PERMISSION:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"approval {approval_id} is not a tool_permission approval; {what} does not apply",
            "Check the approval id",
        )
    return found


def tool_permission_deferred(
    state: KernelState, ctx: Ctx, p: ToolPermissionDeferred
) -> KernelState:
    """The kernel told the CLI no without the user's answer (T-079). The card stays pending
    unless the user stopped the turn, which ends it as rejected."""
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the kernel answers a CLI's question about a tool",
            "The user answers the question themselves",
        )
    found = _tool_permission_of(state, p.approval, "tool_permission.deferred")
    if found.status is not ApprovalStatus.PENDING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was already {found.status}",
            "Nothing is left to defer",
        )
    update: dict[str, object] = {"deferred": p.reason}
    if p.reason == "stopped":
        update.update(status=ApprovalStatus.REJECTED, closed_reason="用户停止了这一轮")
    resolved = found.model_copy(update=update)
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: resolved}})


def tool_permission_notified(
    state: KernelState, ctx: Ctx, p: ToolPermissionNotified
) -> KernelState:
    """The brain was told how the user answered a question it had been refused (T-079)."""
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the kernel tells a brain how the user answered",
            "The kernel does this by itself",
        )
    found = _tool_permission_of(state, p.approval, "tool_permission.notified")
    if found.status is ApprovalStatus.PENDING or found.deferred is None:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} has no answer to tell yet",
            "Tell the brain after the user answered",
        )
    return state.model_copy(
        update={
            "approvals": {
                **state.approvals,
                p.approval: found.model_copy(update={"notified": True}),
            }
        }
    )


def _kernel_only(ctx: Ctx, what: str) -> None:
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the kernel {what}",
            "The kernel does this by itself",
        )


def tool_permission_reuse_granted(
    state: KernelState, ctx: Ctx, p: ToolPermissionReuseGranted
) -> KernelState:
    """An allowed call may run once more, identically, until ``p.until`` (T-080)."""
    _kernel_only(ctx, "decides how long an allowed call may be repeated")
    found = _tool_permission_of(state, p.approval, "tool_permission.reuse_granted")
    if found.status is not ApprovalStatus.APPROVED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was not allowed by the user",
            "Only an allowed call can be repeated",
        )
    granted = found.model_copy(update={"reuse_until": p.until, "reused": False})
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: granted}})


def tool_permission_reused(state: KernelState, ctx: Ctx, p: ToolPermissionReused) -> KernelState:
    """The one repeat of an allowed call is spent (T-080)."""
    _kernel_only(ctx, "spends the repeat of an allowed call")
    found = _tool_permission_of(state, p.approval, "tool_permission.reused")
    if found.reuse_until is None or found.reused:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} has no repeat left",
            "Ask the user again",
        )
    spent = found.model_copy(update={"reused": True})
    return state.model_copy(update={"approvals": {**state.approvals, p.approval: spent}})


_SPECIAL_RESOLVERS = {
    ApprovalKind.TOOL_PERMISSION: _resolve_tool_permission,
    ApprovalKind.NIGHT_PLAN: _resolve_night_plan,
    ApprovalKind.NIGHT_BUDGET: _resolve_night_plan,
    ApprovalKind.MISSION_PROPOSAL: _resolve_mission_proposal,
    ApprovalKind.SEAT_TRANSFER: _resolve_seat_transfer,
    ApprovalKind.REPO_INIT: _resolve_repo_init,
}


def approval_resolved(state: KernelState, ctx: Ctx, p: ApprovalResolved) -> KernelState:
    approval = state.approvals.get(p.approval)
    if approval is not None and (resolver := _SPECIAL_RESOLVERS.get(approval.kind)) is not None:
        return resolver(state, ctx, p, approval)

    mission_id, mission = get_mission(state, ctx)
    if approval is None or approval.mission != mission_id:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"approval {p.approval} does not exist in mission {mission_id}",
            "Check the approval id",
        )
    if approval.status is not ApprovalStatus.PENDING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was already {approval.status}",
            "Request a new approval if the matter must be decided again",
        )
    if p.consent.channel is ConsentChannel.CONSOLE and not (
        isinstance(ctx.actor, UserActor) and ctx.actor.entry == "console"
    ):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"approval {p.approval} cannot be resolved through the console channel from here",
            "Ask the user in this session, then record the question and the answer verbatim "
            "(DEC-06), or let the user answer in the console",
        )
    if approval.requirements_sha256 is not None and p.consent.channel in SPOKEN_CHANNELS:
        authorize_command(mission_id, mission, ctx.actor, what="record requirements review")
    asked = p.consent.question
    if p.consent.channel in SPOKEN_CHANNELS and (asked or "").strip() != approval.question.strip():
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"the question put to the user does not match approval {p.approval}'s question",
            "Ask the user the exact question of the approval request and record their answer",
        )
    status = ApprovalStatus.APPROVED if p.approved else ApprovalStatus.REJECTED
    resolved = approval.model_copy(
        update={"status": status, "consent": p.consent, "utterance_seq": p.utterance_seq}
    )
    state = state.model_copy(update={"approvals": {**state.approvals, p.approval: resolved}})
    if p.approved and approval.mission_update is not None:
        if mission.status in MISSION_FINISHED:
            raise InvalidEventError(
                RejectCode.MISSION_NOT_ACTIVE,
                f"mission {mission_id} is {mission.status}; the approved change cannot take effect",
                "Create a new mission instead",
            )
        updated = mission.model_copy(update={"spec": approval.mission_update})
        state = state.model_copy(update={"missions": {**state.missions, mission_id: updated}})

    task_id = approval.task
    if task_id is None:
        return state
    task = state.tasks[task_id]
    if task.blocked_by_approval != p.approval:
        return state  # the task moved on meanwhile (for example it was cancelled)
    trigger = "approval.resolved:approved" if p.approved else "approval.resolved:rejected"
    update: dict[str, object] = {"blocked_by_approval": None}
    if not p.approved:
        update["end_reason"] = f"approval {p.approval} was rejected"
    state = put_task(state, task_id, step(task_id, task, trigger).model_copy(update=update))
    return settle(state, mission_id)
