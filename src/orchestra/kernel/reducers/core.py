"""The reducer: one pure function that both validates an event and applies it.

The command layer calls :func:`check` with an event draft before writing it; replay calls
:func:`reduce` with committed events. Both run :func:`apply`, so a draft that passes
:func:`check` is guaranteed to replay to the same state.
"""

from collections.abc import Iterable

from pydantic import ValidationError

from orchestra.kernel.reducers import (
    asks,
    chat,
    console,
    decisions,
    integration,
    jobs,
    mainline,
    missions,
    tasks,
    unattended,
    vendors,
)
from orchestra.kernel.reducers.context import Ctx, get_mission, get_open_mission, get_task
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.config import ReservePctConfig
from orchestra.schemas.events import BrainActor, Event, EventDraft, UserActor
from orchestra.schemas.payloads import (
    ApprovalRequested,
    ApprovalResolved,
    AskAccepted,
    AskCancelRequested,
    AskDelivered,
    AskFinished,
    AskProgress,
    AskStarted,
    BrainConfigured,
    BrainSessionStarted,
    BrainTurnStopped,
    BrainTurnUsage,
    BrainWakeMoved,
    BranchCompleted,
    BranchCreated,
    BranchHandedOver,
    BranchReopened,
    ChatDelivered,
    ChatMessage,
    ChatProgress,
    ChatRevealed,
    ChatThreadCreated,
    ChatThreadHidden,
    ChatThreadRenamed,
    CommandRejected,
    ConsoleApprovalClosed,
    ConsoleApprovalModeSet,
    ConsoleApprovalOpened,
    ConsoleConversationSaved,
    ConsoleDelegationNoticed,
    ConsoleHistoryReset,
    ConsoleInterjected,
    ConsoleMemberRemoved,
    ConsoleMemberSaved,
    ConsoleMessagePosted,
    ConsoleProjectSaved,
    ConsoleRoundRevealed,
    ConsoleSessionBound,
    ConsoleSessionReleased,
    ConsoleStopRequested,
    ConsoleTurnDispatched,
    ConsoleTurnEnded,
    ConsoleTurnProgress,
    ConsoleTurnStarted,
    DecisionRecorded,
    DecisionSuperseded,
    IntegrationConflict,
    IntegrationMerged,
    IntegrationRequested,
    JobFinished,
    JobReattached,
    JobStarted,
    KnowledgeWritten,
    MainlineMerged,
    MainlineMergeFailed,
    MainlineMergeRequested,
    MissionAbandoned,
    MissionActivated,
    MissionCompleted,
    MissionCreated,
    MissionDocWritten,
    MissionPaused,
    MissionReopened,
    MissionUpdated,
    MissionWorkFinished,
    Payload,
    PlanUpdated,
    PresenceSet,
    ProjectAutonomySet,
    ProjectReserveSet,
    ProposalMade,
    QuotaSnapshot,
    RelayForwarded,
    ReviewCompleted,
    ReviewRequested,
    ScoreboardItemAdded,
    ScoreboardItemRemoved,
    ScoreboardItemUpdated,
    SeatClaimed,
    SeatReleased,
    SeatTransferred,
    TaskAccepted,
    TaskAnswered,
    TaskBlocked,
    TaskCancelled,
    TaskChecksCompleted,
    TaskCostAttributed,
    TaskDeferred,
    TaskDelivered,
    TaskDispatched,
    TaskFailed,
    TaskInterrupted,
    TaskProgress,
    TaskQueued,
    TaskReady,
    TaskRejected,
    TaskReported,
    TaskReworkFlagged,
    TaskStarted,
    TaskSteered,
    TaskSubmitted,
    TaskVerified,
    ToolPermissionDeferred,
    ToolPermissionNotified,
    ToolPermissionReused,
    ToolPermissionReuseGranted,
    UnattendedBudgetChanged,
    UnattendedDeferred,
    UnattendedDraftDropped,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UserUtterance,
    VendorPaused,
    VendorResumed,
    parse_payload,
)


def initial_state() -> KernelState:
    """The state before any event."""
    return KernelState()


def _parse(event: Event | EventDraft) -> Payload | None:
    try:
        return parse_payload(event.type, event.payload)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(part) for part in first["loc"]) or "payload"
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"{event.type} payload is invalid at '{where}': {first['msg']}",
            "Fix the payload to match its schema (orchestra.schemas.payloads)",
        ) from exc


def _autonomy_set(state: KernelState, ctx: Ctx, p: ProjectAutonomySet) -> KernelState:
    if ctx.mission is not None or ctx.branch is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "project.autonomy_set does not belong to a mission or branch",
            "Omit mission and branch from the event envelope",
        )
    if not isinstance(ctx.actor, UserActor | BrainActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the user or a brain session can change the project autonomy level",
            "Switch it from the console or CLI, or ask the commander to do it",
        )
    return state.model_copy(update={"autonomy": p.autonomy})


def _reserve_set(state: KernelState, ctx: Ctx, p: ProjectReserveSet) -> KernelState:
    if ctx.mission is not None or ctx.branch is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "project.reserve_set does not belong to a mission or branch",
            "Omit mission and branch from the event envelope",
        )
    if not isinstance(ctx.actor, UserActor | BrainActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the user or a brain session can change the project quota reserve",
            "Change it from the console or with 'orchestra reserve', or ask the commander",
        )
    reserve = ReservePctConfig(five_hour=p.five_hour, weekly=p.weekly)
    return state.model_copy(update={"reserve": reserve})


def _presence_set(state: KernelState, ctx: Ctx, p: PresenceSet) -> KernelState:
    if ctx.mission is not None or ctx.branch is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "presence.set does not belong to a mission or branch",
            "Omit mission and branch from the event envelope",
        )
    if not isinstance(ctx.actor, UserActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the user says whether they are away",
            "Use the away switch below the message box in the console",
        )
    return state.model_copy(update={"away": p.away})


def _dispatch(state: KernelState, ctx: Ctx, payload: Payload) -> KernelState:  # noqa: PLR0911, PLR0912, PLR0915
    match payload:
        # missions, seats, branches
        case MissionCreated():
            return missions.created(state, ctx, payload)
        case MissionUpdated():
            return missions.updated(state, ctx, payload)
        case MissionActivated():
            return missions.activated(state, ctx)
        case MissionPaused():
            return missions.paused(state, ctx)
        case MissionCompleted():
            return missions.completed(state, ctx)
        case MissionReopened():
            return missions.reopened(state, ctx, payload)
        case MissionAbandoned():
            return missions.abandoned(state, ctx, payload)
        case MissionWorkFinished():
            return missions.work_finished(state, ctx)
        case SeatClaimed():
            return missions.seat_claimed(state, ctx, payload)
        case SeatReleased():
            return missions.seat_released(state, ctx, payload)
        case SeatTransferred():
            return missions.seat_transferred(state, ctx, payload)
        case BranchCreated():
            return missions.branch_created(state, ctx, payload)
        case BranchCompleted():
            return missions.branch_completed(state, ctx)
        case BranchReopened():
            return missions.branch_reopened(state, ctx)
        case BranchHandedOver():
            return missions.branch_handed_over(state, ctx, payload)
        case RelayForwarded():
            return missions.relay_forwarded(state, ctx, payload)
        case PlanUpdated():
            return missions.plan_updated(state, ctx, payload)
        case MissionDocWritten():
            return missions.doc_written(state, ctx, payload)
        case KnowledgeWritten():
            return missions.knowledge_written(state, ctx, payload)
        case ScoreboardItemAdded():
            return missions.scoreboard_item_added(state, ctx, payload)
        case ScoreboardItemUpdated():
            return missions.scoreboard_item_updated(state, ctx, payload)
        case ScoreboardItemRemoved():
            return missions.scoreboard_item_removed(state, ctx, payload)
        # tasks
        case TaskSubmitted():
            return tasks.submitted(state, ctx, payload)
        case TaskRejected():
            return tasks.rejected(state, ctx, payload)
        case TaskQueued():
            return tasks.queued(state, ctx, payload)
        case TaskReady():
            return tasks.ready(state, ctx, payload)
        case TaskDeferred():
            return tasks.deferred(state, ctx, payload)
        case TaskDispatched():
            return tasks.dispatched(state, ctx, payload)
        case TaskAccepted():
            return tasks.accepted(state, ctx, payload)
        case TaskStarted():
            return tasks.started(state, ctx, payload)
        case TaskDelivered():
            return tasks.delivered(state, ctx, payload)
        case TaskProgress():
            return tasks.progress(state, ctx, payload)
        case TaskSteered():
            return tasks.steered(state, ctx, payload)
        case TaskInterrupted():
            return tasks.interrupted(state, ctx, payload)
        case TaskReported():
            return tasks.reported(state, ctx, payload)
        case TaskBlocked():
            return tasks.blocked(state, ctx, payload)
        case TaskAnswered():
            return tasks.answered(state, ctx, payload)
        case TaskChecksCompleted():
            return tasks.checks_completed(state, ctx, payload)
        case TaskVerified():
            return tasks.verified(state, ctx, payload)
        case TaskFailed():
            return tasks.failed(state, ctx, payload)
        case TaskCancelled():
            return tasks.cancelled(state, ctx, payload)
        case TaskCostAttributed():
            return tasks.cost_attributed(state, ctx, payload)
        case TaskReworkFlagged():
            return tasks.rework_flagged(state, ctx, payload)
        case ReviewRequested():
            return tasks.review_requested(state, ctx, payload)
        case ReviewCompleted():
            return tasks.review_completed(state, ctx, payload)
        # integration
        case IntegrationRequested():
            return integration.requested(state, ctx, payload)
        case IntegrationMerged():
            return integration.merged(state, ctx, payload)
        case IntegrationConflict():
            return integration.conflict(state, ctx, payload)
        # mainline
        case MainlineMergeRequested():
            return mainline.requested(state, ctx, payload)
        case MainlineMerged():
            return mainline.merged(state, ctx, payload)
        case MainlineMergeFailed():
            return mainline.merge_failed(state, ctx, payload)
        # jobs
        case JobStarted():
            return jobs.started(state, ctx, payload)
        case JobFinished():
            return jobs.finished(state, ctx, payload)
        case JobReattached():
            return jobs.reattached(state, ctx, payload)
        # decisions, approvals
        case DecisionRecorded():
            return decisions.recorded(state, ctx, payload)
        case DecisionSuperseded():
            return decisions.superseded(state, ctx, payload)
        case ApprovalRequested():
            return decisions.approval_requested(state, ctx, payload)
        case ApprovalResolved():
            return decisions.approval_resolved(state, ctx, payload)
        # quota
        case QuotaSnapshot():
            return vendors.snapshot(state, ctx, payload)
        case VendorPaused():
            return vendors.paused(state, ctx, payload)
        case VendorResumed():
            return vendors.resumed(state, ctx, payload)
        case ProposalMade():
            mission, _ = get_open_mission(state, ctx)
            if payload.task is not None:
                get_task(state, ctx, payload.task)
            if payload.decision is not None:
                decision = state.decision_version(payload.decision)
                if decision is None or decision.record.mission != mission:
                    raise InvalidEventError(
                        RejectCode.UNKNOWN_OBJECT,
                        f"decision {payload.decision} does not exist in mission {mission}",
                        "Use a decision of the same mission",
                    )
            return state
        case UserUtterance():
            if ctx.mission is not None:
                get_mission(state, ctx)
            return state
        # group chat
        case ChatThreadCreated():
            return chat.thread_created(state, ctx, payload)
        case ChatThreadRenamed():
            return chat.thread_renamed(state, ctx, payload)
        case ChatThreadHidden():
            return chat.thread_hidden(state, ctx, payload)
        case ChatMessage():
            return chat.message(state, ctx, payload)
        case ChatProgress():
            return chat.progress(state, ctx, payload)
        case ChatDelivered():
            return chat.delivered(state, ctx, payload)
        case ChatRevealed():
            return chat.revealed(state, ctx, payload)
        case BrainConfigured():
            return chat.brain_configured(state, ctx, payload)
        case BrainSessionStarted():
            return chat.brain_session_started(state, ctx, payload)
        case BrainWakeMoved():
            return chat.brain_wake_moved(state, ctx, payload)
        case BrainTurnUsage():
            return chat.turn_usage(state, ctx, payload)
        case BrainTurnStopped():
            return chat.turn_stopped(state, ctx, payload)
        case ProjectAutonomySet():
            return _autonomy_set(state, ctx, payload)
        case ProjectReserveSet():
            return _reserve_set(state, ctx, payload)
        case PresenceSet():
            return _presence_set(state, ctx, payload)
        case ToolPermissionDeferred():
            return decisions.tool_permission_deferred(state, ctx, payload)
        case ToolPermissionNotified():
            return decisions.tool_permission_notified(state, ctx, payload)
        case ToolPermissionReuseGranted():
            return decisions.tool_permission_reuse_granted(state, ctx, payload)
        case ToolPermissionReused():
            return decisions.tool_permission_reused(state, ctx, payload)
        case UnattendedPlanned():
            return unattended.planned(state, ctx, payload)
        case UnattendedStarted():
            return unattended.started(state, ctx, payload)
        case UnattendedBudgetChanged():
            return unattended.budget_changed(state, ctx, payload)
        case UnattendedDeferred():
            return unattended.deferred(state, ctx, payload)
        case UnattendedDraftDropped():
            return unattended.draft_dropped(state, ctx, payload)
        case UnattendedEnded():
            return unattended.ended(state, ctx, payload)
        case AskAccepted():
            return asks.accepted(state, ctx, payload)
        case AskStarted():
            return asks.started(state, ctx, payload)
        case AskProgress():
            return asks.progress(state, ctx, payload)
        case AskCancelRequested():
            return asks.cancel_requested(state, ctx, payload)
        case AskFinished():
            return asks.finished(state, ctx, payload)
        case AskDelivered():
            return asks.delivered(state, ctx, payload)
        case CommandRejected():
            return state
        # personal console V2
        case ConsoleProjectSaved():
            return console.project_saved(state, ctx, payload)
        case ConsoleConversationSaved():
            return console.conversation_saved(state, ctx, payload)
        case ConsoleMemberSaved():
            return console.member_saved(state, ctx, payload)
        case ConsoleMemberRemoved():
            return console.member_removed(state, ctx, payload)
        case ConsoleMessagePosted():
            return console.message_posted(state, ctx, payload)
        case ConsoleSessionBound():
            return console.session_bound(state, ctx, payload)
        case ConsoleSessionReleased():
            return console.session_released(state, ctx, payload)
        case ConsoleTurnDispatched():
            return console.turn_dispatched(state, ctx, payload)
        case ConsoleTurnStarted():
            return console.turn_started(state, ctx, payload)
        case ConsoleTurnProgress():
            return console.turn_progress(state, ctx, payload)
        case ConsoleDelegationNoticed():
            return console.delegation_noticed(state, ctx, payload)
        case ConsoleInterjected():
            return console.interjected(state, ctx, payload)
        case ConsoleStopRequested():
            return console.stop_requested(state, ctx, payload)
        case ConsoleTurnEnded():
            return console.turn_ended(state, ctx, payload)
        case ConsoleHistoryReset():
            return console.history_reset(state, ctx, payload)
        case ConsoleRoundRevealed():
            return console.round_revealed(state, ctx, payload)
        case ConsoleApprovalOpened():
            return console.approval_opened(state, ctx, payload)
        case ConsoleApprovalClosed():
            return console.approval_closed(state, ctx, payload)
        case ConsoleApprovalModeSet():
            return console.approval_mode_set(state, ctx, payload)
        case _:  # pragma: no cover - every registered payload type has a case above
            raise AssertionError(f"no reducer for {type(payload).__name__}")


def apply(state: KernelState, event: Event | EventDraft, *, seq: int) -> KernelState:
    """Validate ``event`` against ``state`` and return the state after it, as of ``seq``.

    Pure: no I/O, no clock, no randomness; ``state`` is not modified. Raises
    :class:`InvalidEventError` (with reason and hint) if the event cannot be applied.
    """
    payload = _parse(event)
    if payload is not None:
        ctx = Ctx(
            type=event.type, actor=event.actor, mission=event.mission, branch=event.branch, seq=seq
        )
        state = _dispatch(state, ctx, payload)
    return state.model_copy(update={"seq": seq})


def check(state: KernelState, draft: EventDraft) -> KernelState:
    """What the command layer runs before writing ``draft``: the state it would produce as the
    next event. Raises :class:`InvalidEventError` if the draft must be rejected instead."""
    return apply(state, draft, seq=state.seq + 1)


def reduce(state: KernelState, event: Event) -> KernelState:
    """Apply one committed event. Events must arrive in sequence order with no gaps."""
    if event.seq != state.seq + 1:
        raise InvalidEventError(
            RejectCode.OUT_OF_ORDER,
            f"event {event.seq} cannot follow state at event {state.seq}",
            "Replay the log in order from the snapshot's sequence number",
        )
    return apply(state, event, seq=event.seq)


def replay(events: Iterable[Event], state: KernelState | None = None) -> KernelState:
    """Fold ``events`` into ``state`` (the initial state by default)."""
    current = state if state is not None else initial_state()
    for event in events:
        current = reduce(current, event)
    return current
