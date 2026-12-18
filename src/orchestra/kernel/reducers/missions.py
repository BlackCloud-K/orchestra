"""Missions (PRJ-04, PRJ-05), command seats (AUT-01..03) and branches (AUT-04..06)."""

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from orchestra.kernel.reducers.context import (
    Ctx,
    authorize_command,
    describe,
    get_branch,
    get_mission,
    get_open_mission,
    need_mission_id,
    same_session,
)
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    ApprovalStatus,
    BranchState,
    BranchStatus,
    IntegrationStatus,
    KernelState,
    MissionState,
    MissionStatus,
    Seat,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.reducers.tasks import LIVE, NON_TERMINAL, put_tasks, step
from orchestra.schemas.common import ApprovalId, MissionId, TaskId
from orchestra.schemas.events import Actor, BrainActor, EventType, UserActor, WorkerActor
from orchestra.schemas.mission import SCOREBOARD_LIMIT, ScoreboardItem
from orchestra.schemas.payloads import (
    ApprovalKind,
    BranchCreated,
    BranchHandedOver,
    ConsentChannel,
    KnowledgeWritten,
    MissionAbandoned,
    MissionCreated,
    MissionDocWritten,
    MissionReopened,
    MissionUpdated,
    PlanUpdated,
    RelayForwarded,
    ScoreboardItemAdded,
    ScoreboardItemRemoved,
    ScoreboardItemUpdated,
    SeatClaimed,
    SeatReleased,
    SeatTransferred,
)

M = MissionStatus

MISSION_EDGES: Mapping[EventType, tuple[frozenset[MissionStatus], MissionStatus | None]] = (
    MappingProxyType(
        {
            # event                      from                                    to
            EventType.MISSION_UPDATED:   (frozenset({M.DRAFT, M.ACTIVE, M.PAUSED}), None),
            EventType.MISSION_ACTIVATED: (frozenset({M.DRAFT, M.PAUSED}),           M.ACTIVE),
            EventType.MISSION_PAUSED:    (frozenset({M.ACTIVE}),                    M.PAUSED),
            EventType.MISSION_COMPLETED: (frozenset({M.ACTIVE, M.PAUSED}),          M.COMPLETED),
            EventType.MISSION_REOPENED:  (frozenset({M.COMPLETED}),                  M.PAUSED),
            EventType.MISSION_ABANDONED: (frozenset({M.DRAFT, M.ACTIVE, M.PAUSED}), M.COMPLETED),
        }
    )
)  # fmt: skip
"""Mission lifecycle (PRJ-05). ``mission.created`` makes a ``draft``; completed missions can
be reopened to ``paused``. Legacy ``mission.abandoned`` replays as ``completed``."""


def _from_console(actor: Actor) -> bool:
    return isinstance(actor, UserActor) and actor.entry == "console"


def put_mission(state: KernelState, mission_id: MissionId, mission: MissionState) -> KernelState:
    return state.model_copy(update={"missions": {**state.missions, mission_id: mission}})


def _move(mission_id: MissionId, mission: MissionState, event: EventType) -> MissionState:
    sources, target = MISSION_EDGES[event]
    if mission.status not in sources:
        allowed = ", ".join(sorted(sources))
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"mission {mission_id} is {mission.status}; {event} not allowed",
            f"{event} applies only to missions that are: {allowed}",
        )
    if target is None:
        return mission
    return mission.model_copy(update={"status": target})


# ---------------------------------------------------------------------------- missions


def created(state: KernelState, ctx: Ctx, p: MissionCreated) -> KernelState:
    mission_id = need_mission_id(ctx)
    if p.spec.id != mission_id:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"mission spec {p.spec.id} does not match the envelope's mission {mission_id}",
            "Make the envelope's mission the spec's id",
        )
    if mission_id in state.missions:
        raise InvalidEventError(
            RejectCode.DUPLICATE, f"mission {mission_id} already exists", "Use a new mission id"
        )
    if p.active:
        mission = MissionState(spec=p.spec, status=M.ACTIVE, activated_seq=ctx.seq)
    else:
        mission = MissionState(spec=p.spec, status=M.DRAFT)
    return put_mission(state, mission_id, mission)


def updated(state: KernelState, ctx: Ctx, p: MissionUpdated) -> KernelState:
    mission_id, mission = get_mission(state, ctx)
    mission = _move(mission_id, mission, ctx.type)
    authorize_command(mission_id, mission, ctx.actor, what="change the mission description")
    if p.spec.id != mission_id:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"mission spec {p.spec.id} does not match the envelope's mission {mission_id}",
            "A mission's id cannot change",
        )
    return put_mission(state, mission_id, mission.model_copy(update={"spec": p.spec}))


def activated(state: KernelState, ctx: Ctx) -> KernelState:
    """Several missions can be active at once (T-049); each notes when it became so."""
    mission_id, mission = get_mission(state, ctx)
    mission = _move(mission_id, mission, ctx.type)
    return put_mission(state, mission_id, mission.model_copy(update={"activated_seq": ctx.seq}))


def paused(state: KernelState, ctx: Ctx) -> KernelState:
    mission_id, mission = get_mission(state, ctx)
    return put_mission(state, mission_id, _move(mission_id, mission, ctx.type))


def _unfinished(state: KernelState, mission_id: MissionId) -> dict[TaskId, TaskRecord]:
    return {
        task_id: task
        for task_id, task in state.tasks.items()
        if task.spec.mission == mission_id
        and (
            task.status in NON_TERMINAL
            or (
                task.status is TaskStatus.VERIFIED
                and task.integration is IntegrationStatus.REQUESTED
            )
        )
    }


def unfinished_orders(state: KernelState, mission_id: MissionId) -> tuple[TaskId, ...]:
    """The mission's work orders that have not reached an end: everything but verified (and not
    waiting for a merge it asked for), failed, cancelled and rejected. The same rule as the
    completion impact (T-047)."""
    return tuple(_unfinished(state, mission_id))


def work_just_finished(before: KernelState, after: KernelState, mission_id: MissionId) -> bool:
    """Whether the step from ``before`` to ``after`` ended the last unfinished work order of an
    active mission (T-049): it had some, and has none now. Pure; it is true once per run of
    work, at the moment the last order ends."""
    mission = after.missions.get(mission_id)
    return (
        mission is not None
        and mission.status is MissionStatus.ACTIVE
        and bool(unfinished_orders(before, mission_id))
        and not unfinished_orders(after, mission_id)
    )


WITHDRAWN_TASK = "任务即将完成，工单撤回"  # noqa: RUF001
CLOSED_APPROVAL = "任务即将标记为完成，此工单不再派出"  # noqa: RUF001
_MISSION_FREE_APPROVALS = frozenset(
    {ApprovalKind.SEAT_TRANSFER, ApprovalKind.REPO_INIT, ApprovalKind.MISSION_PROPOSAL}
)
"""Approvals that are about something other than the mission's work: completing the mission
leaves them open."""


@dataclass(frozen=True, slots=True)
class CompletionImpact:
    """What completing a mission does to its work orders and approvals (T-047)."""

    blocking: tuple[TaskId, ...]
    """Orders in the active pipeline (and verified ones whose merge was asked for): they refuse
    the completion."""
    withdrawn: tuple[TaskId, ...]
    """Orders that have not started: cancelled in the completing event."""
    closed_approvals: tuple[ApprovalId, ...]
    """Pending approvals of the mission's work: rejected in the completing event."""


def mission_completion_impact(state: KernelState, mission_id: MissionId) -> CompletionImpact:
    """Pure: the effect of ``mission.completed`` on ``state``."""
    mine = {tid: t for tid, t in state.tasks.items() if t.spec.mission == mission_id}
    blocking = tuple(
        tid
        for tid, t in mine.items()
        if t.status in LIVE
        or (t.status is TaskStatus.VERIFIED and t.integration is IntegrationStatus.REQUESTED)
    )
    withdrawn = tuple(tid for tid, t in mine.items() if t.status in NON_TERMINAL - LIVE)
    closed = tuple(
        aid
        for aid, a in state.approvals.items()
        if a.status is ApprovalStatus.PENDING
        and a.kind not in _MISSION_FREE_APPROVALS
        and (a.mission == mission_id or a.task in mine)
    )
    return CompletionImpact(blocking, withdrawn, closed)


def completed(state: KernelState, ctx: Ctx) -> KernelState:
    mission_id, mission = get_mission(state, ctx)
    mission = _move(mission_id, mission, ctx.type)
    plan = mission_completion_impact(state, mission_id)
    if plan.blocking:
        listed = ", ".join(f"{tid} ({state.tasks[tid].status.value})" for tid in plan.blocking[:5])
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"mission {mission_id} still has {len(plan.blocking)} task(s) in progress: {listed}",
            "Wait for them to finish or cancel them, then complete the mission; orders that "
            "have not started are withdrawn with the mission",
        )
    state = put_tasks(
        state,
        {
            task_id: step(task_id, state.tasks[task_id], "mission.completed").model_copy(
                update={"end_reason": WITHDRAWN_TASK, "blocked_by_approval": None}
            )
            for task_id in plan.withdrawn
        },
    )
    closed = {
        approval_id: state.approvals[approval_id].model_copy(
            update={"status": ApprovalStatus.REJECTED, "closed_reason": CLOSED_APPROVAL}
        )
        for approval_id in plan.closed_approvals
    }
    state = state.model_copy(update={"approvals": {**state.approvals, **closed}})
    # Completing the mission closes the branches still open, in this one event (T-047); they are
    # marked so that reopening the mission opens exactly those again.
    branches = {
        bid: (
            branch
            if branch.status is BranchStatus.COMPLETED
            else branch.model_copy(
                update={"status": BranchStatus.COMPLETED, "closed_with_mission": True}
            )
        )
        for bid, branch in mission.branches.items()
    }
    return put_mission(
        state, mission_id, mission.model_copy(update={"seat": None, "branches": branches})
    )


def reopened(state: KernelState, ctx: Ctx, p: MissionReopened) -> KernelState:
    mission_id, mission = get_mission(state, ctx)
    mission = _move(mission_id, mission, ctx.type)
    if p.activate:  # since T-049 a reopened mission is active at once; old logs reopen to paused
        mission = mission.model_copy(update={"status": M.ACTIVE, "activated_seq": ctx.seq})
    branches = {
        bid: (
            branch.model_copy(update={"status": BranchStatus.ACTIVE, "closed_with_mission": False})
            if branch.closed_with_mission
            else branch
        )
        for bid, branch in mission.branches.items()
    }
    return put_mission(state, mission_id, mission.model_copy(update={"branches": branches}))


def work_finished(state: KernelState, ctx: Ctx) -> KernelState:
    """A notice for the commander (T-049); the state does not change."""
    get_mission(state, ctx)
    return state


def abandoned(state: KernelState, ctx: Ctx, p: MissionAbandoned) -> KernelState:
    """Legacy replay support: ``mission.abandoned`` maps to ``completed`` (PRJ-05)."""
    mission_id, mission = get_mission(state, ctx)
    mission = _move(mission_id, mission, ctx.type)
    reason = f"mission abandoned: {p.reason}"
    changed = {
        task_id: step(task_id, task, "mission.abandoned").model_copy(update={"end_reason": reason})
        for task_id, task in _unfinished(state, mission_id).items()
    }
    state = put_tasks(state, changed)
    return put_mission(state, mission_id, mission.model_copy(update={"seat": None}))


# ---------------------------------------------------------------------------- seats


def seat_claimed(state: KernelState, ctx: Ctx, p: SeatClaimed) -> KernelState:
    mission_id, mission = get_open_mission(state, ctx)
    held = mission.seat
    reissue = (
        held is not None
        and isinstance(ctx.actor, BrainActor)
        and same_session(ctx.actor, held.holder)
    )
    if held is not None and not reissue:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"the seat of mission {mission_id} is held by {describe(held.holder)}",
            "Work as an advisor. If the user agrees to hand you the seat, call "
            "seat_transfer(mission_id, question, answer) with their words; leave 'to' out",
        )
    if reissue:
        # The holder claims again (or the receiver of a transfer fetches its token): only the
        # token changes (6.1, "大脑身份").
        assert held is not None  # noqa: S101 - ``reissue`` implies a held seat
        seat = held.model_copy(update={"token_sha256": p.token_sha256})
        return put_mission(state, mission_id, mission.model_copy(update={"seat": seat}))
    if isinstance(ctx.actor, WorkerActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "an executor cannot claim a command seat",
            "Only a brain session or the user can claim the seat",
        )
    seat = Seat(holder=p.holder, token_sha256=p.token_sha256, since_seq=ctx.seq)
    return put_mission(state, mission_id, mission.model_copy(update={"seat": seat}))


def seat_released(state: KernelState, ctx: Ctx, p: SeatReleased) -> KernelState:
    mission_id, mission = get_mission(state, ctx)
    seat = mission.seat
    if seat is None:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"nobody holds the seat of mission {mission_id}",
            "There is nothing to release",
        )
    actor = ctx.actor
    if isinstance(actor, WorkerActor) or (
        isinstance(actor, BrainActor) and not same_session(actor, seat.holder)
    ):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the holder ({describe(seat.holder)}) or the user may release the seat of "
            f"mission {mission_id}",
            "Ask the holder or the user to release it",
        )
    return put_mission(state, mission_id, mission.model_copy(update={"seat": None}))


def seat_transferred(state: KernelState, ctx: Ctx, p: SeatTransferred) -> KernelState:
    """Consent is checked by the payload model (AUT-03); the reducer checks the scope."""
    mission_id, mission = get_open_mission(state, ctx)
    if isinstance(ctx.actor, WorkerActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "an executor cannot transfer a command seat",
            "Only the user, directly or through a brain session, can transfer the seat",
        )
    if p.consent.channel is ConsentChannel.CONSOLE and not _from_console(ctx.actor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "a transfer through the console channel must come from the console itself",
            "Ask the user to transfer the seat in the console, or to agree explicitly in this "
            "session and record the question and the answer verbatim (AUT-03)",
        )
    seat = Seat(holder=p.to, token_sha256=p.token_sha256, since_seq=ctx.seq)
    return put_mission(state, mission_id, mission.model_copy(update={"seat": seat}))


# ---------------------------------------------------------------------------- branches


def _need_branch_id(ctx: Ctx) -> str:
    if ctx.branch is None:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"{ctx.type} must name its branch in the event envelope",
            "Set 'branch' on the event",
        )
    return ctx.branch


def branch_created(state: KernelState, ctx: Ctx, p: BranchCreated) -> KernelState:
    mission_id, mission = get_open_mission(state, ctx)
    branch_id = _need_branch_id(ctx)
    if branch_id in mission.branches:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"branch {branch_id} already exists in mission {mission_id}",
            "Use a new branch id",
        )
    branches = {**mission.branches, branch_id: BranchState(id=branch_id, title=p.title)}
    return put_mission(state, mission_id, mission.model_copy(update={"branches": branches}))


def branch_completed(state: KernelState, ctx: Ctx) -> KernelState:
    mission_id, mission = get_open_mission(state, ctx)
    branch = get_branch(mission_id, mission, _need_branch_id(ctx))
    authorize_command(mission_id, mission, ctx.actor, branch=branch, what="complete branches")
    if branch.status is BranchStatus.COMPLETED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"branch {branch.id} is already completed",
            "Reopen the branch if more work is needed on it",
        )
    open_tasks = [
        f"{tid} ({t.status.value})"
        for tid, t in state.tasks.items()
        if t.spec.mission == mission_id
        and t.spec.branch == branch.id
        and (
            t.status in NON_TERMINAL
            or (t.status is TaskStatus.VERIFIED and t.integration is IntegrationStatus.REQUESTED)
        )
    ]
    if open_tasks:
        listed = ", ".join(open_tasks)
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"branch {branch.id} still has unfinished task(s): {listed}",
            "Wait for them to finish or cancel them before completing the branch",
        )
    branches = {
        **mission.branches,
        branch.id: branch.model_copy(update={"status": BranchStatus.COMPLETED}),
    }
    return put_mission(state, mission_id, mission.model_copy(update={"branches": branches}))


def branch_reopened(state: KernelState, ctx: Ctx) -> KernelState:
    mission_id, mission = get_open_mission(state, ctx)
    branch = get_branch(mission_id, mission, _need_branch_id(ctx))
    authorize_command(mission_id, mission, ctx.actor, branch=branch, what="reopen branches")
    if branch.status is not BranchStatus.COMPLETED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"branch {branch.id} is already active",
            "Only completed branches can be reopened",
        )
    branches = {
        **mission.branches,
        branch.id: branch.model_copy(update={"status": BranchStatus.ACTIVE}),
    }
    return put_mission(state, mission_id, mission.model_copy(update={"branches": branches}))


def branch_handed_over(state: KernelState, ctx: Ctx, p: BranchHandedOver) -> KernelState:
    mission_id, mission = get_open_mission(state, ctx)
    branch = get_branch(mission_id, mission, _need_branch_id(ctx))
    authorize_command(mission_id, mission, ctx.actor, what="hand over branches")
    new = branch.model_copy(update={"owner": p.to, "handover_quote": p.user_quote})
    branches = {**mission.branches, branch.id: new}
    return put_mission(state, mission_id, mission.model_copy(update={"branches": branches}))


def relay_forwarded(state: KernelState, ctx: Ctx, p: RelayForwarded) -> KernelState:
    mission_id, mission = get_mission(state, ctx)
    get_branch(mission_id, mission, _need_branch_id(ctx))
    return state


def plan_updated(state: KernelState, ctx: Ctx, p: PlanUpdated) -> KernelState:
    mission_id, mission = get_open_mission(state, ctx)
    branch = get_branch(mission_id, mission, _need_branch_id(ctx))
    authorize_command(mission_id, mission, ctx.actor, branch=branch, what="update the plan")
    return state


def doc_written(state: KernelState, ctx: Ctx, p: MissionDocWritten) -> KernelState:
    """Only the commander (or the user) writes the mission's documents (T-071)."""
    mission_id, mission = get_open_mission(state, ctx)
    authorize_command(mission_id, mission, ctx.actor, what=f"write the document {p.name}")
    return state


def knowledge_written(state: KernelState, ctx: Ctx, p: KnowledgeWritten) -> KernelState:
    """Everybody who is part of the project may write knowledge (PRJ-07); the entry must point
    at things that exist."""
    mission_id, _ = get_open_mission(state, ctx)
    task = state.tasks.get(p.source_task) if p.source_task else None
    if p.source_task is not None and (task is None or task.spec.mission != mission_id):
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"source task {p.source_task} is not a task of mission {mission_id}",
            "Name a task of this mission, or leave the source out",
        )
    if p.source_decision is not None and state.decision_version(p.source_decision) is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"source decision {p.source_decision} does not exist",
            "Check the decision id and version, or leave the source out",
        )
    if isinstance(ctx.actor, WorkerActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "an executor does not write the shared knowledge directly",
            "Put the finding in the report; the commander records it",
        )
    return state


def _scoreboard_mission(state: KernelState, ctx: Ctx) -> tuple[MissionId, MissionState]:
    mission_id, mission = get_open_mission(state, ctx)
    authorize_command(mission_id, mission, ctx.actor, what="change the scoreboard")
    return mission_id, mission


def _scoreboard_index(mission_id: MissionId, mission: MissionState, item: str) -> int:
    for index, entry in enumerate(mission.scoreboard):
        if entry.id == item:
            return index
    known = ", ".join(entry.id for entry in mission.scoreboard) or "none yet"
    raise InvalidEventError(
        RejectCode.UNKNOWN_OBJECT,
        f"scoreboard item {item} does not exist in mission {mission_id}",
        f"Use one of its ids ({known}); mission_status lists them",
    )


def scoreboard_item_added(state: KernelState, ctx: Ctx, p: ScoreboardItemAdded) -> KernelState:
    mission_id, mission = _scoreboard_mission(state, ctx)
    if len(mission.scoreboard) >= SCOREBOARD_LIMIT:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"the scoreboard of mission {mission_id} already has {SCOREBOARD_LIMIT} items",
            "Remove finished or obsolete items first, or merge several into one",
        )
    expected = f"s{mission.scoreboard_counter + 1}"
    if p.item != expected:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"scoreboard item id {p.item} is not the next one ({expected})",
            "Send the command again; the kernel picks the id",
        )
    item = ScoreboardItem(id=p.item, title=p.title, note=p.note or None)
    return put_mission(
        state,
        mission_id,
        mission.model_copy(
            update={
                "scoreboard": (*mission.scoreboard, item),
                "scoreboard_counter": mission.scoreboard_counter + 1,
            }
        ),
    )


def scoreboard_item_updated(state: KernelState, ctx: Ctx, p: ScoreboardItemUpdated) -> KernelState:
    mission_id, mission = _scoreboard_mission(state, ctx)
    index = _scoreboard_index(mission_id, mission, p.item)
    old = mission.scoreboard[index]
    if p.title is not None:
        changed = old.model_copy(update={"title": p.title})
    elif p.note is not None:
        changed = old.model_copy(update={"note": p.note or None})
    else:
        changed = old.model_copy(update={"done": bool(p.done)})
    items = (*mission.scoreboard[:index], changed, *mission.scoreboard[index + 1 :])
    return put_mission(state, mission_id, mission.model_copy(update={"scoreboard": items}))


def scoreboard_item_removed(state: KernelState, ctx: Ctx, p: ScoreboardItemRemoved) -> KernelState:
    mission_id, mission = _scoreboard_mission(state, ctx)
    index = _scoreboard_index(mission_id, mission, p.item)
    items = (*mission.scoreboard[:index], *mission.scoreboard[index + 1 :])
    return put_mission(state, mission_id, mission.model_copy(update={"scoreboard": items}))
