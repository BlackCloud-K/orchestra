"""Reducer rules of the personal Console V2 (architecture 13.4, T-127).

A turn is ``dispatched`` (recorded before the send) -> ``started`` (the driver confirmed it;
the cursor moves) -> ``ended``; or ``dispatched`` -> ``ended`` when the send failed, the session
could not be resumed or nothing confirmed it. The cursor belongs to ``(member, generation)``.
Pure functions, like every reducer: the session host decides when, this module only says
whether the record is consistent. The helpers at the end are the pure queries the work
packages share (busy, parent, delegation status, what changed after a sequence number,
restart).
"""

from collections.abc import Iterable
from datetime import datetime

from orchestra.kernel.reducers.context import Ctx
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    AskRecord,
    ConsoleApproval,
    ConsoleConversation,
    ConsoleMember,
    ConsoleMessage,
    ConsoleProject,
    ConsoleRound,
    ConsoleState,
    ConsoleTurn,
    KernelState,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    SERVICE_AUTHOR,
    USER_AUTHOR,
    ApprovalMode,
    ApprovalOutcome,
    AskParent,
    DelegationStatus,
    MemberStatus,
    ReleaseReason,
    RoundMode,
    SteerResult,
    TurnEndReason,
    TurnOutcome,
    TurnPhase,
    conversation_of,
    number_of,
)
from orchestra.schemas.events import KernelActor, UserActor
from orchestra.schemas.payloads import (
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
    Payload,
)
from orchestra.schemas.personal import TERMINAL_ASK_STATUSES, AskSource, AskStatus

CONSOLE_ENTRY = "console"
"""The only user entry that writes console events: not ``mcp`` (a member must not answer its
own approval or post as the user through its tools), not a native CLI."""

_BEFORE_CONFIRMATION = frozenset(
    {
        TurnEndReason.SEND_FAILED,
        TurnEndReason.RESUME_FAILED,
        TurnEndReason.DELIVERY_UNKNOWN,
        TurnEndReason.RATE_LIMITED,
        TurnEndReason.RESTART,
        TurnEndReason.STOP_UNCONFIRMED,
        TurnEndReason.STOPPED,
        TurnEndReason.CRASHED,
    }
)
"""Reasons a turn may end with before it was confirmed (``drivers.member.Delivery``:
``refused`` -> send_failed / resume_failed, ``unknown`` -> the others)."""

_MAYBE_SENT = frozenset(
    {
        TurnEndReason.DELIVERY_UNKNOWN,
        TurnEndReason.RATE_LIMITED,
        TurnEndReason.RESTART,
        TurnEndReason.STOP_UNCONFIRMED,
        TurnEndReason.STOPPED,
        TurnEndReason.CRASHED,
    }
)
"""Unconfirmed ends after which the model may have read the package."""


# ---------------------------------------------------------------------------- guards


def _no_scope(ctx: Ctx) -> None:
    if ctx.mission is not None or ctx.branch is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"{ctx.type} does not belong to a mission or branch",
            "Omit mission and branch from the event envelope",
        )


def _user(ctx: Ctx) -> None:
    _no_scope(ctx)
    if not isinstance(ctx.actor, UserActor) or ctx.actor.entry != CONSOLE_ENTRY:
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the user at the console page writes {ctx.type}",
            "Do it from the console page; models and other entries cannot",
        )


def _kernel(ctx: Ctx) -> None:
    _no_scope(ctx)
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the kernel writes {ctx.type}",
            "Let the console service record it",
        )


def _unknown(what: str, hint: str) -> InvalidEventError:
    return InvalidEventError(RejectCode.UNKNOWN_OBJECT, f"{what} does not exist", hint)


def _illegal(reason: str, hint: str) -> InvalidEventError:
    return InvalidEventError(RejectCode.ILLEGAL_TRANSITION, reason, hint)


def _conversation(c: ConsoleState, conversation_id: str) -> ConsoleConversation:
    conversation = c.conversations.get(conversation_id)
    if conversation is None:
        raise _unknown(f"conversation {conversation_id}", "Create the conversation first")
    return conversation


def _member(c: ConsoleState, member_id: str) -> ConsoleMember:
    member = c.members.get(member_id)
    if member is None:
        raise _unknown(f"member {member_id}", "Add the member to its conversation first")
    return member


def _live_member(c: ConsoleState, member_id: str, what: str, hint: str) -> ConsoleMember:
    """The member, refused when the user removed it (T-179): a removed member only remains
    for the history, so nothing new may address, change or bind it."""
    member = _member(c, member_id)
    if member.removed:
        raise _illegal(f"member {member_id} was removed; it cannot {what}", hint)
    return member


def _turn(c: ConsoleState, turn_id: str) -> ConsoleTurn:
    turn = c.turns.get(turn_id)
    if turn is None:
        raise _unknown(f"turn {turn_id}", "Use a turn the console dispatched")
    return turn


def _active(turn: ConsoleTurn) -> None:
    if not turn.active:
        raise _illegal(
            f"turn {turn.id} already ended as {turn.outcome}",
            "A late answer for an ended turn is dropped; read the turn instead",
        )


def _new_child(conversation: ConsoleConversation, object_id: str, last: int, what: str) -> int:
    if conversation_of(object_id) != conversation.id:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"{what} {object_id} does not belong to conversation {conversation.id}",
            "Number it within its own conversation",
        )
    number = number_of(object_id)
    if number != last + 1:
        raise InvalidEventError(
            RejectCode.DUPLICATE if number <= last else RejectCode.INVALID_PAYLOAD,
            f"{what} {object_id} is not the next one (expected number {last + 1})",
            "Take the next id from orchestra.kernel.reducers.console.next_id",
        )
    return number


def _put(state: KernelState, console: ConsoleState) -> KernelState:
    return state.model_copy(update={"console": console})


def _with(c: ConsoleState, **update: object) -> ConsoleState:
    return c.model_copy(update=update)


def _set_member(c: ConsoleState, member: ConsoleMember) -> ConsoleState:
    return _with(c, members={**c.members, member.id: member})


def _set_turn(c: ConsoleState, turn: ConsoleTurn) -> ConsoleState:
    return _with(c, turns={**c.turns, turn.id: turn})


def _set_conversation(c: ConsoleState, conversation: ConsoleConversation) -> ConsoleState:
    return _with(c, conversations={**c.conversations, conversation.id: conversation})


def _above(
    c: ConsoleState, cursor: int, *groups: Iterable[str], skip: Iterable[str] = ()
) -> tuple[str, ...]:
    """The ids of ``groups`` (in order, once each) above ``cursor`` and not in ``skip``."""
    skipped = set(skip)
    out: dict[str, None] = {}
    for group in groups:
        for message in group:
            if message not in skipped and c.messages[message].seq > cursor:
                out[message] = None
    return tuple(out)


# ---------------------------------------------------------------------------- objects


def project_saved(state: KernelState, ctx: Ctx, p: ConsoleProjectSaved) -> KernelState:
    _user(ctx)
    c = state.console
    last = c.last_project
    number = int(p.project[2:])
    if p.project not in c.projects and number != last + 1:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"project {p.project} is not the next one (expected number {last + 1})",
            "Take the next id from orchestra.kernel.reducers.console.next_project_id",
        )
    project = ConsoleProject(id=p.project, saved_seq=ctx.seq)
    return _put(
        state,
        _with(c, projects={**c.projects, p.project: project}, last_project=max(last, number)),
    )


def conversation_saved(state: KernelState, ctx: Ctx, p: ConsoleConversationSaved) -> KernelState:
    _user(ctx)
    c = state.console
    if p.project is not None and p.project not in c.projects:
        raise _unknown(f"project {p.project}", "Register the directory first")
    old = c.conversations.get(p.conversation)
    if old is None:
        number = int(p.conversation[2:])
        if number != c.last_conversation + 1:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"conversation {p.conversation} is not the next one "
                f"(expected number {c.last_conversation + 1})",
                "Take the next id from orchestra.kernel.reducers.console.next_conversation_id",
            )
        conversation = ConsoleConversation(
            id=p.conversation, project=p.project, hidden=p.hidden, saved_seq=ctx.seq
        )
        return _put(
            state,
            _set_conversation(c, conversation).model_copy(update={"last_conversation": number}),
        )
    if old.project != p.project:
        reason = busy_reason(state, old.id)
        if reason is not None:
            raise InvalidEventError(
                RejectCode.CONFLICT,
                f"conversation {old.id} cannot move while {reason}",
                "Wait until it is idle, or stop the running work, then move it",
            )
    updated = old.model_copy(
        update={"project": p.project, "hidden": p.hidden, "saved_seq": ctx.seq}
    )
    return _put(state, _set_conversation(c, updated))


def member_saved(state: KernelState, ctx: Ctx, p: ConsoleMemberSaved) -> KernelState:
    _user(ctx)
    c = state.console
    conversation = _conversation(c, conversation_of(p.member))
    old = c.members.get(p.member)
    if old is not None and old.removed:
        raise _illegal(
            f"member {p.member} was removed; it cannot be changed",
            "Add a new member instead; a removed member does not come back",
        )
    if old is None:
        if conversation.hidden:
            raise _illegal(
                f"conversation {conversation.id} is deleted",
                "Start a new conversation instead",
            )
        number = _new_child(conversation, p.member, conversation.last_member, "member")
        member = ConsoleMember(id=p.member, vendor=p.vendor, model=p.model, effort=p.effort)
        conversation = conversation.model_copy(
            update={"members": (*conversation.members, p.member), "last_member": number}
        )
        return _put(state, _set_member(_set_conversation(c, conversation), member))
    if old.vendor is not p.vendor:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"member {p.member} is a {old.vendor.value} member",
            "Add a new member for another vendor",
        )
    return _put(
        state, _set_member(c, old.model_copy(update={"model": p.model, "effort": p.effort}))
    )


def member_removed(state: KernelState, ctx: Ctx, p: ConsoleMemberRemoved) -> KernelState:
    """T-179: mark the member removed. It stays in ``members`` (and in its conversation's list)
    so authors, quotes and the delegation graph still resolve it. Refused while it is busy;
    its running delegations are not touched."""
    _user(ctx)
    c = state.console
    member = _member(c, p.member)
    if member.removed:
        raise _illegal(
            f"member {member.id} was already removed",
            "Nothing to do; add a new member if it is needed again",
        )
    reason = member_busy_reason(state, member.id)
    if reason is not None:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"member {member.id} cannot be removed while {reason}",
            "Stop the current turn (and answer open approvals), then remove the member",
        )
    return _put(state, _set_member(c, member.model_copy(update={"removed": True})))


# ---------------------------------------------------------------------------- messages


def _check_recipients(
    c: ConsoleState, conversation: ConsoleConversation, recipients: tuple[str, ...]
) -> None:
    for recipient in recipients:
        if recipient not in conversation.members:
            raise _unknown(
                f"member {recipient} of conversation {conversation.id}",
                "Address members of this conversation only",
            )
        if c.members[recipient].removed:
            raise _illegal(
                f"member {recipient} was removed; it cannot be addressed",
                "Address the members still in the conversation",
            )


def message_posted(state: KernelState, ctx: Ctx, p: ConsoleMessagePosted) -> KernelState:
    _user(ctx)
    c = state.console
    conversation = _conversation(c, conversation_of(p.message))
    if conversation.hidden:
        raise _illegal(f"conversation {conversation.id} is deleted", "Start a new conversation")
    if p.client_key in conversation.client_keys:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"client_key {p.client_key!r} already made {conversation.client_keys[p.client_key]}",
            "Return the first result to the page instead of posting again",
        )
    number = _new_child(conversation, p.message, conversation.last_message, "message")
    if len(set(p.recipients)) != len(p.recipients):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD, "a recipient is named twice", "Name each member once"
        )
    _check_recipients(c, conversation, p.recipients)
    single = p.mode is RoundMode.SINGLE
    if single != (len(p.recipients) == 1):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"mode {p.mode.value} does not fit {len(p.recipients)} recipient(s)",
            "Single names one member; the other modes name at least two",
        )
    rounds = conversation.rounds
    last_round = conversation.last_round
    if p.joins_turn is None:
        if p.round != last_round + 1:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"a new message opens round {last_round + 1}, not {p.round}",
                "Use orchestra.kernel.reducers.console.next_round",
            )
        rounds = {
            **rounds,
            p.round: ConsoleRound(
                number=p.round,
                opener=p.message,
                opener_seq=ctx.seq,
                mode=p.mode,
                order=p.recipients,
            ),
        }
        last_round = p.round
    else:
        turn = _turn(c, p.joins_turn)
        _active(turn)
        if turn.stopping:
            raise _illegal(f"turn {turn.id} is stopping", "Post a new message instead")
        if not single or p.recipients != (turn.member,) or p.round != turn.round:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"an interjection into {turn.id} names only {turn.member} in round {turn.round}",
                "Address the running member alone, in its round",
            )
        if conversation.rounds[turn.round].mode is RoundMode.BLIND:
            raise _illegal(
                f"turn {turn.id} answers a blind round",
                "Wait until the round is revealed, then post a new message",
            )
    message = ConsoleMessage(
        id=p.message,
        seq=ctx.seq,
        author=USER_AUTHOR,
        round=p.round,
        at=p.at,
        chars=p.chars,
        joins_turn=p.joins_turn,
        recipients=p.recipients,
        mode=p.mode,
    )
    conversation = conversation.model_copy(
        update={
            "rounds": rounds,
            "last_round": last_round,
            "last_message": number,
            "client_keys": {**conversation.client_keys, p.client_key: p.message},
        }
    )
    c = _set_conversation(c, conversation)
    # T-181: writing to a member ends the hold a stop put on its delegation notices.
    released = {
        m: c.members[m].model_copy(update={"wake_held": False})
        for m in p.recipients
        if c.members[m].wake_held
    }
    c = _with(c, messages={**c.messages, p.message: message}, members={**c.members, **released})
    return _put(state, c)


def _noticed_ask(state: KernelState, ask_id: str, member: str) -> AskRecord:
    record = state.asks.get(ask_id)
    if record is None or record.parent is None or record.parent.member != member:
        raise _unknown(
            f"delegated request {ask_id} of {member}",
            "Hand back only requests the member asked as a console member",
        )
    if not record.wake:
        raise _illegal(
            f"{ask_id} was accepted before the console handed results back",
            "Only a request accepted with wake set is handed back by the console",
        )
    if record.status not in TERMINAL_ASK_STATUSES:
        raise _illegal(f"{ask_id} is {record.status.value}, not finished", "Wait until it ends")
    if record.delivered_at is not None or record.notice is not None:
        raise _illegal(
            f"{ask_id} was already handed back"
            + (f" in {record.notice}" if record.notice is not None else ""),
            "Each result is handed back once",
        )
    return record


def delegation_noticed(state: KernelState, ctx: Ctx, p: ConsoleDelegationNoticed) -> KernelState:
    """T-181: the kernel hands finished delegations back to the member that asked, as a message
    of the service. Refused for a removed member, a deleted conversation, while the user's stop
    holds the member, and for a request that is not finished, not the member's, accepted before
    this feature, or already handed back."""
    _kernel(ctx)
    c = state.console
    member = _live_member(
        c, p.member, "be handed delegation results", "Results of a removed member stay unread"
    )
    conversation = _conversation(c, conversation_of(p.member))
    if conversation.hidden:
        raise _illegal(f"conversation {conversation.id} is deleted", "Start a new conversation")
    if member.wake_held:
        raise _illegal(
            f"the user stopped {member.id} and has not written to it since",
            "Hand the results over with the user's next message to the member",
        )
    number = _new_child(conversation, p.message, conversation.last_message, "message")
    if len(set(p.asks)) != len(p.asks):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD, "a request is named twice", "Name each request once"
        )
    records = [_noticed_ask(state, ask_id, member.id) for ask_id in p.asks]
    rounds = conversation.rounds
    last_round = conversation.last_round
    if p.joins_turn is not None:
        turn = _turn(c, p.joins_turn)
        _active(turn)
        if turn.member != member.id or turn.stopping or p.round != turn.round:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"a notice joining {turn.id} names {turn.member} in round {turn.round}, running",
                "Join the member's running turn that is not stopping",
            )
        if rounds[turn.round].mode is RoundMode.BLIND:
            raise _illegal(f"turn {turn.id} answers a blind round", "Open a round of its own")
        mode = None
    elif p.round == last_round + 1:
        rounds = {
            **rounds,
            p.round: ConsoleRound(
                number=p.round,
                opener=p.message,
                opener_seq=ctx.seq,
                mode=RoundMode.SINGLE,
                order=(member.id,),
            ),
        }
        last_round = p.round
        mode = RoundMode.SINGLE
    else:
        if p.round not in pending_rounds(state, member.id) or any(
            t.member == member.id and t.round == p.round for t in c.turns.values()
        ):
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"round {p.round} is not a round {member.id} still has to start",
                "Join a pending round no turn took yet, or open the next round",
            )
        mode = None
    message = ConsoleMessage(
        id=p.message,
        seq=ctx.seq,
        author=SERVICE_AUTHOR,
        round=p.round,
        at=p.at,
        chars=p.chars,
        joins_turn=p.joins_turn,
        recipients=(member.id,),
        mode=mode,
        asks=p.asks,
    )
    conversation = conversation.model_copy(
        update={"rounds": rounds, "last_round": last_round, "last_message": number}
    )
    c = _set_conversation(c, conversation)
    asks = {r.id: r.model_copy(update={"notice": p.message}) for r in records}
    return _put(state, _with(c, messages={**c.messages, p.message: message})).model_copy(
        update={"asks": {**state.asks, **asks}}
    )


# ---------------------------------------------------------------------------- sessions


def session_bound(state: KernelState, ctx: Ctx, p: ConsoleSessionBound) -> KernelState:
    _kernel(ctx)
    c = state.console
    member = _live_member(
        c, p.member, "open a session", "Add a new member instead of binding a removed one"
    )
    if member.vendor is not p.vendor:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"member {member.id} is {member.vendor.value}, not {p.vendor.value}",
            "Bind the member to a session of its own vendor",
        )
    if member.live or member.stale or member.active_turn is not None:
        raise _illegal(
            f"member {member.id} still has a process or a turn",
            "Release the process (console.session_released) before binding again",
        )
    owner = _session_owner(c, p.vendor, p.session, but=member.id)
    if owner is not None:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"{p.vendor.value} session {p.session} is bound to {owner}",
            "One native session belongs to one member; open a new session for this member",
        )
    if p.resumed:
        if member.session_lost or member.session != p.session or p.generation != member.generation:
            raise InvalidEventError(
                RejectCode.STALE_STATE,
                f"member {member.id} cannot resume {p.session} as generation {p.generation}",
                "Resume only the bound session of the current generation; else open a new one",
            )
        updated = member.model_copy(update={"live": True})
    else:
        if p.generation != member.generation + 1:
            raise InvalidEventError(
                RejectCode.STALE_STATE,
                f"a new session of {member.id} is generation {member.generation + 1}, "
                f"not {p.generation}",
                "Read the member again and bind the next generation",
            )
        updated = member.model_copy(
            update={
                "generation": p.generation,
                "session": p.session,
                "live": True,
                "session_lost": False,
                "cursor": 0,
                "unconfirmed_upto": 0,
                "beyond": (),
                "beyond_unconfirmed": (),
            }
        )
    return _put(state, _set_member(c, updated))


def _session_owner(c: ConsoleState, vendor: Vendor, session: str, but: str = "") -> str | None:
    """The member whose current generation holds ``(vendor, session)`` (open or released but
    resumable), other than ``but``."""
    for member in c.members.values():
        if (
            member.id != but
            and member.generation > 0
            and not member.session_lost
            and member.vendor is vendor
            and member.session == session
        ):
            return member.id
    return None


def session_released(state: KernelState, ctx: Ctx, p: ConsoleSessionReleased) -> KernelState:
    _kernel(ctx)
    c = state.console
    member = _member(c, p.member)
    if not member.live or p.generation != member.generation:
        raise _illegal(
            f"member {member.id} has no open process of generation {p.generation}",
            "Release only an open process",
        )
    if member.active_turn is not None:
        raise _illegal(
            f"member {member.id} is answering in {member.active_turn}",
            "End the turn first (console.turn_ended); a running turn is never recycled",
        )
    if member.stale and p.reason not in (
        ReleaseReason.UNCONFIRMED,
        ReleaseReason.RESTART,
        ReleaseReason.SHUTDOWN,
        ReleaseReason.CRASHED,
    ):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"member {member.id} is released for an unconfirmed stop, not {p.reason.value}",
            "Use reason unconfirmed",
        )
    return _put(state, _set_member(c, member.model_copy(update={"live": False, "stale": False})))


def history_reset(state: KernelState, ctx: Ctx, p: ConsoleHistoryReset) -> KernelState:
    _user(ctx)
    c = state.console
    member = _live_member(
        c, p.member, "be sent the history again", "Add a new member to start with the history"
    )
    if member.active_turn is not None:
        raise _illegal(
            f"member {member.id} is answering in {member.active_turn}",
            "Re-send the history after the turn ends",
        )
    reset = {"cursor": 0, "unconfirmed_upto": 0, "beyond": (), "beyond_unconfirmed": ()}
    return _put(state, _set_member(c, member.model_copy(update=reset)))


# ---------------------------------------------------------------------------- turns


def _sealed_before(
    c: ConsoleState, conversation: ConsoleConversation, member: str, upto: int
) -> str | None:
    for message in c.messages.values():
        if (
            message.sealed
            and message.seq <= upto
            and message.author != member
            and conversation_of(message.id) == conversation.id
        ):
            return message.id
    return None


def _unsettled_interjection(c: ConsoleState, member: str) -> str | None:
    for message in c.messages.values():
        if (
            message.joins_turn is not None
            and message.steer is None
            and c.turns[message.joins_turn].member == member
        ):
            return message.id
    return None


def _check_extra(c: ConsoleState, member: ConsoleMember, p: ConsoleTurnDispatched) -> None:
    """``extra``: public messages of the dispatched round above ``upto_seq``, not the member's
    own, not already confirmed to this generation, each once."""
    if len(set(p.extra)) != len(p.extra):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD, "an extra message is named twice", "Name each once"
        )
    for extra in p.extra:
        message = c.messages[extra]
        if (
            message.round != p.round
            or message.sealed
            or message.author == member.id
            or message.seq <= p.upto_seq
            or extra in member.beyond
        ):
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"{extra} is not a public message of round {p.round} above upto_seq that "
                f"{member.id} has not been sent",
                "Carry as extra only this round's later messages (DeliveryBuilder)",
            )


def turn_dispatched(state: KernelState, ctx: Ctx, p: ConsoleTurnDispatched) -> KernelState:
    _kernel(ctx)
    c = state.console
    member = _live_member(
        c, p.member, "take a turn", "Do not deliver to a removed member; add a new one instead"
    )
    conversation = _conversation(c, conversation_of(p.member))
    number = _new_child(conversation, p.turn, conversation.last_turn, "turn")
    if member.active_turn is not None:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"member {member.id} is already answering in {member.active_turn}",
            "One member has one turn at a time; queue the message",
        )
    if not member.live or member.stale:
        raise _illegal(
            f"member {member.id} has no usable process",
            "Open or resume its session (console.session_bound) first",
        )
    if p.generation != member.generation:
        raise InvalidEventError(
            RejectCode.STALE_STATE,
            f"the package was built for generation {p.generation}, "
            f"the session is generation {member.generation}",
            "Drop the package and build it again from the current generation's cursor",
        )
    round_ = conversation.rounds.get(p.round)
    if round_ is None or member.id not in round_.order:
        raise _unknown(
            f"round {p.round} for {member.id}", "Dispatch a round the member was asked in"
        )
    if p.upto_seq < member.cursor or p.upto_seq >= ctx.seq:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"upto_seq {p.upto_seq} is outside [{member.cursor}, {ctx.seq - 1}]",
            "Build the package from the member's cursor up to an event already written",
        )
    bound = delivery_bound(state, member.id, p.round)
    if bound is not None and p.upto_seq >= bound:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"upto_seq {p.upto_seq} would pass the opener of {member.id}'s next round "
            f"(seq {bound})",
            "Keep the cursor below bound_seq; carry later answers of this round as extra",
        )
    sealed = _sealed_before(c, conversation, member.id, p.upto_seq)
    if sealed is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"the package would pass the sealed answer {sealed}",
            "Stop the package before the first sealed message (13.4)",
        )
    unsettled = _unsettled_interjection(c, member.id)
    if unsettled is not None:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"the interjection {unsettled} to {member.id} has no recorded result",
            "Record console.interjected (queued if its turn ended) before the next turn",
        )
    for listed in (*p.omitted, *p.resent, *p.extra):
        known = c.messages.get(listed)
        if known is None or conversation_of(listed) != conversation.id:
            raise _unknown(f"message {listed}", "Name messages of this conversation")
    _check_extra(c, member, p)
    turn = ConsoleTurn(
        id=p.turn,
        member=member.id,
        generation=p.generation,
        round=p.round,
        phase=TurnPhase.DISPATCHED,
        upto_seq=p.upto_seq,
        dispatched_seq=ctx.seq,
        touched_seq=ctx.seq,
        messages=p.messages,
        omitted=p.omitted,
        resent=p.resent,
        extra=p.extra,
    )
    c = _set_conversation(c, conversation.model_copy(update={"last_turn": number}))
    c = _set_member(c, member.model_copy(update={"active_turn": p.turn, "last_turn": p.turn}))
    return _put(state, _set_turn(c, turn))


def turn_started(state: KernelState, ctx: Ctx, p: ConsoleTurnStarted) -> KernelState:
    _kernel(ctx)
    c = state.console
    turn = _turn(c, p.turn)
    if turn.phase is not TurnPhase.DISPATCHED:
        raise _illegal(
            f"turn {turn.id} is {turn.phase.value}, not dispatched",
            "A turn is confirmed once, after it was dispatched",
        )
    member = _member(c, turn.member)
    if member.generation != turn.generation:  # pragma: no cover - binding needs no active turn
        raise InvalidEventError(
            RejectCode.STALE_STATE,
            f"turn {turn.id} belongs to generation {turn.generation}",
            "End the turn; its package was for an older session",
        )
    cursor = max(member.cursor, turn.upto_seq)
    unconfirmed = member.unconfirmed_upto if member.unconfirmed_upto > cursor else 0
    beyond = _above(c, cursor, member.beyond, turn.extra)
    maybe = _above(c, cursor, member.beyond_unconfirmed, skip=beyond)
    update = {
        "cursor": cursor,
        "unconfirmed_upto": unconfirmed,
        "beyond": beyond,
        "beyond_unconfirmed": maybe,
    }
    c = _set_member(c, member.model_copy(update=update))
    started = turn.model_copy(
        update={"phase": TurnPhase.STARTED, "started_seq": ctx.seq, "touched_seq": ctx.seq}
    )
    return _put(state, _set_turn(c, started))


def _sealed_round(c: ConsoleState, turn: ConsoleTurn) -> bool:
    conversation = c.conversations[conversation_of(turn.id)]
    return conversation.rounds[turn.round].sealed


def turn_progress(state: KernelState, ctx: Ctx, p: ConsoleTurnProgress) -> KernelState:
    _kernel(ctx)
    c = state.console
    turn = _turn(c, p.turn)
    if turn.phase is not TurnPhase.STARTED:
        raise _illegal(
            f"turn {turn.id} is {turn.phase.value}, not started",
            "Record progress only between turn_started and turn_ended",
        )
    sealed = _sealed_round(c, turn)
    if sealed and (p.chars is not None or p.steps is not None):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"turn {turn.id} answers a sealed blind round: its length must not be public",
            "Leave chars and steps out until the round is revealed",
        )
    update: dict[str, object] = {"touched_seq": ctx.seq}
    if p.chars is not None:
        update["chars"] = max(turn.chars or 0, p.chars)
    if p.steps is not None:
        update["steps"] = max(turn.steps or 0, p.steps)
    return _put(state, _set_turn(c, turn.model_copy(update=update)))


def interjected(state: KernelState, ctx: Ctx, p: ConsoleInterjected) -> KernelState:
    _kernel(ctx)
    c = state.console
    turn = _turn(c, p.turn)
    message = c.messages.get(p.message)
    if message is None or message.joins_turn != turn.id:
        raise _unknown(f"interjection {p.message} into {turn.id}", "Post the interjection first")
    if message.steer is not None:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"the result of {p.message} was already recorded as {message.steer.value}",
            "An interjection is sent once; read the message",
        )
    if p.result is SteerResult.INJECTED:
        # After the turn ends a missing acknowledgement is not proof of rejection.
        _active(turn)
    member = _member(c, turn.member)
    conversation = c.conversations[conversation_of(turn.id)]
    update: dict[str, object] = {}
    moved: dict[str, object] = {"steer": p.result, "steered_seq": ctx.seq}
    if p.result is SteerResult.INJECTED:
        if turn.phase is not TurnPhase.STARTED or p.upto_seq is None or p.upto_seq < message.seq:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"an injected {p.message} needs a started turn and upto_seq >= {message.seq}",
                "Record the package that carried the interjection",
            )
        bound = delivery_bound(state, member.id, turn.round)
        if bound is not None and p.upto_seq >= bound:
            raise InvalidEventError(
                RejectCode.CONFLICT,
                f"a later round of {member.id} opens at seq {bound}, before {p.message}",
                "Do not steer past a waiting round: record the interjection as queued",
            )
        cursor = max(member.cursor, p.upto_seq)
        update["cursor"] = cursor
        if member.unconfirmed_upto <= p.upto_seq:
            update["unconfirmed_upto"] = 0
        update["beyond"] = _above(c, cursor, member.beyond)
        update["beyond_unconfirmed"] = _above(c, cursor, member.beyond_unconfirmed)
    elif p.upto_seq is not None and p.result is SteerResult.QUEUED:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "a queued interjection moves no cursor",
            "Leave upto_seq out",
        )
    elif p.result is SteerResult.UNKNOWN:
        update["unconfirmed_upto"] = max(member.unconfirmed_upto, p.upto_seq or message.seq)
    else:
        number = conversation.last_round + 1
        opened = ConsoleRound(
            number=number,
            opener=message.id,
            opener_seq=message.seq,
            mode=RoundMode.SINGLE,
            order=(member.id,),
            queued_from=turn.id,
        )
        conversation = conversation.model_copy(
            update={"rounds": {**conversation.rounds, number: opened}, "last_round": number}
        )
        moved["round"] = number
    c = _set_conversation(c, conversation)
    c = _set_member(c, member.model_copy(update=update))
    c = _with(c, messages={**c.messages, message.id: message.model_copy(update=moved)})
    recorded = turn.model_copy(
        update={"interjections": (*turn.interjections, p.message), "touched_seq": ctx.seq}
    )
    return _put(state, _set_turn(c, recorded))


def stop_requested(state: KernelState, ctx: Ctx, p: ConsoleStopRequested) -> KernelState:
    _user(ctx)
    c = state.console
    turn = _turn(c, p.turn)
    _active(turn)
    if turn.stopping:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"the stop of {turn.id} was already asked for",
            "Wait for the turn to end or for 结果未确认",
        )
    # T-181: the user's stop beats the automatic wake until the user writes to the member again.
    c = _set_member(c, c.members[turn.member].model_copy(update={"wake_held": True}))
    return _put(
        state, _set_turn(c, turn.model_copy(update={"stopping": True, "touched_seq": ctx.seq}))
    )


def _end_unsent(state: KernelState, ctx: Ctx, p: ConsoleTurnEnded) -> KernelState:
    """A turn that never got as far as a dispatch: no session could be opened."""
    c = state.console
    member = _member(c, p.member)
    conversation = _conversation(c, conversation_of(p.member))
    if p.outcome is not TurnOutcome.FAILED or p.reason_code is not TurnEndReason.OPEN_FAILED:
        raise _unknown(f"turn {p.turn}", "Only open_failed ends a turn that was not dispatched")
    if p.message is not None or p.chars is not None or p.steps is not None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD, "a turn that was never sent has no answer", "Leave them out"
        )
    number = _new_child(conversation, p.turn, conversation.last_turn, "turn")
    if member.active_turn is not None:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"member {member.id} is answering in {member.active_turn}",
            "End that turn first",
        )
    round_ = conversation.rounds.get(p.round)
    if round_ is None or member.id not in round_.order:
        raise _unknown(f"round {p.round} for {member.id}", "Name a round the member was asked in")
    turn = ConsoleTurn(
        id=p.turn,
        member=member.id,
        generation=member.generation,
        round=p.round,
        phase=TurnPhase.ENDED,
        ended_seq=ctx.seq,
        touched_seq=ctx.seq,
        outcome=p.outcome,
        reason_code=p.reason_code,
    )
    c = _set_conversation(c, conversation.model_copy(update={"last_turn": number}))
    c = _set_member(c, member.model_copy(update={"last_turn": p.turn}))
    return _put(state, _set_turn(c, turn))


def turn_ended(state: KernelState, ctx: Ctx, p: ConsoleTurnEnded) -> KernelState:
    _kernel(ctx)
    c = state.console
    if p.turn not in c.turns:
        return _end_unsent(state, ctx, p)
    turn = c.turns[p.turn]
    _active(turn)
    if p.member != turn.member or p.round != turn.round:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"turn {turn.id} is {turn.member} in round {turn.round}",
            "Copy member and round from the turn",
        )
    still_open = [a.id for a in c.approvals.values() if a.turn == turn.id and a.outcome is None]
    if still_open:
        raise _illegal(
            f"approval {still_open[0]} of {turn.id} is still open",
            "Close it as cancelled (console.approval_closed) before ending the turn",
        )
    confirmed = turn.phase is TurnPhase.STARTED
    if not confirmed and (
        p.outcome is TurnOutcome.COMPLETED
        or p.reason_code not in _BEFORE_CONFIRMATION
        or p.message is not None
    ):
        raise _illegal(
            f"turn {turn.id} was never confirmed, so it cannot end with an answer or "
            f"{p.reason_code.value}",
            "End it as failed (send_failed, resume_failed) or interrupted (delivery_unknown)",
        )
    if p.outcome is TurnOutcome.UNCONFIRMED and not turn.stopping:
        raise _illegal(
            f"no stop was asked for {turn.id}",
            "Only a requested stop that got no answer is unconfirmed",
        )
    sealed = _sealed_round(c, turn)
    if sealed and (p.chars is not None or p.steps is not None):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"turn {turn.id} answers a sealed blind round: its length must not be public",
            "Leave chars and steps out until the round is revealed",
        )
    if p.outcome is TurnOutcome.COMPLETED and p.message is None:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"completed turn {turn.id} has no answer",
            "Store the answer and name its message",
        )
    member = _member(c, turn.member)
    conversation = c.conversations[conversation_of(turn.id)]
    messages = c.messages
    if p.message is not None:
        number = _new_child(conversation, p.message, conversation.last_message, "message")
        conversation = conversation.model_copy(update={"last_message": number})
        messages = {
            **messages,
            p.message: ConsoleMessage(
                id=p.message,
                seq=ctx.seq,
                author=member.id,
                round=turn.round,
                at=p.at,
                chars=None if sealed else p.chars,
                turn=turn.id,
                sealed=sealed,
            ),
        }
    member_update: dict[str, object] = {"active_turn": None}
    if p.reason_code is TurnEndReason.RESUME_FAILED:
        member_update.update(live=False, session_lost=True)
    elif p.reason_code is TurnEndReason.CRASHED:
        member_update["live"] = False
    if p.outcome is TurnOutcome.UNCONFIRMED:
        member_update["stale"] = True
    if not confirmed and p.reason_code in _MAYBE_SENT:
        member_update["unconfirmed_upto"] = max(member.unconfirmed_upto, turn.upto_seq)
        member_update["beyond_unconfirmed"] = _above(
            c, member.cursor, member.beyond_unconfirmed, turn.extra, skip=member.beyond
        )
    ended = turn.model_copy(
        update={
            "phase": TurnPhase.ENDED,
            # A stop is over once its turn ends, however it ended (report #9).
            "stopping": False,
            "ended_seq": ctx.seq,
            "touched_seq": ctx.seq,
            "outcome": p.outcome,
            "reason_code": p.reason_code,
            "resets_at": p.resets_at,
            "message": p.message,
            "chars": None if sealed else (p.chars if p.chars is not None else turn.chars),
            "steps": None if sealed else (p.steps if p.steps is not None else turn.steps),
        }
    )
    c = _set_conversation(c, conversation)
    c = _set_member(c, member.model_copy(update=member_update))
    c = _with(c, messages=messages)
    return _put(state, _set_turn(c, ended))


def round_revealed(state: KernelState, ctx: Ctx, p: ConsoleRoundRevealed) -> KernelState:
    _kernel(ctx)
    c = state.console
    conversation = _conversation(c, p.conversation)
    round_ = conversation.rounds.get(p.round)
    if round_ is None or not round_.sealed:
        raise _illegal(
            f"round {p.round} of {p.conversation} is not a sealed blind round",
            "Reveal a blind round once",
        )
    unfinished = _unfinished(c, conversation.id, round_)
    if unfinished is not None:
        raise _illegal(
            f"{unfinished} has not finished round {p.round}",
            "Reveal when every recipient ended (a failure or a stop counts as ended)",
        )
    revealed = {
        mid: m.model_copy(update={"sealed": False, "revealed_seq": ctx.seq})
        for mid, m in c.messages.items()
        if m.sealed and m.round == p.round and conversation_of(mid) == conversation.id
    }
    # The round's turns are read again after this seq: their steps and partials are public.
    touched = {
        t.id: t.model_copy(update={"touched_seq": ctx.seq})
        for t in c.turns.values()
        if conversation_of(t.id) == conversation.id and t.round == p.round
    }
    rounds = {**conversation.rounds, p.round: round_.model_copy(update={"revealed_seq": ctx.seq})}
    c = _set_conversation(c, conversation.model_copy(update={"rounds": rounds}))
    return _put(state, _with(c, messages={**c.messages, **revealed}, turns={**c.turns, **touched}))


def _unfinished(
    c: ConsoleState, conversation: str, round_: ConsoleRound, ending: frozenset[str] = frozenset()
) -> str | None:
    """The first recipient of ``round_`` without a turn, or with a turn that is still active and
    not in ``ending``; ``None`` when every recipient ended (a failure or a stop counts)."""
    turns = [
        t
        for t in c.turns.values()
        if conversation_of(t.id) == conversation and t.round == round_.number
    ]
    for member in round_.order:
        own = [t for t in turns if t.member == member]
        if not own or any(t.active and t.id not in ending for t in own):
            return member
    return None


# ---------------------------------------------------------------------------- approvals


def approval_opened(state: KernelState, ctx: Ctx, p: ConsoleApprovalOpened) -> KernelState:
    _kernel(ctx)
    c = state.console
    turn = _turn(c, p.turn)
    conversation = c.conversations[conversation_of(turn.id)]
    number = _new_child(conversation, p.approval, conversation.last_approval, "approval")
    if turn.phase is not TurnPhase.STARTED or turn.stopping:
        raise _illegal(
            f"turn {turn.id} is not running", "Refuse the driver's question without asking"
        )
    member = _member(c, turn.member)
    if (
        p.member != turn.member
        or p.generation != turn.generation
        or turn.generation != member.generation
    ):
        raise InvalidEventError(
            RejectCode.STALE_STATE,
            f"approval {p.approval} names {p.member} generation {p.generation}, "
            f"turn {turn.id} is {turn.member} generation {turn.generation}",
            "Bind the approval to the running turn (ApprovalBinding)",
        )
    if p.expires_at <= p.at:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD, "the approval expires before it opens", "Fix expires_at"
        )
    approval = ConsoleApproval(
        id=p.approval,
        turn=turn.id,
        member=turn.member,
        generation=turn.generation,
        kind=p.kind,
        opened_at=p.at,
        expires_at=p.expires_at,
    )
    c = _set_conversation(c, conversation.model_copy(update={"last_approval": number}))
    c = _set_turn(c, turn.model_copy(update={"touched_seq": ctx.seq}))
    return _put(state, _with(c, approvals={**c.approvals, p.approval: approval}))


def approval_closed(state: KernelState, ctx: Ctx, p: ConsoleApprovalClosed) -> KernelState:
    if p.outcome in (ApprovalOutcome.ALLOWED, ApprovalOutcome.DENIED):
        _user(ctx)
    else:
        _kernel(ctx)
    c = state.console
    approval = c.approvals.get(p.approval)
    if approval is None:
        raise _unknown(f"approval {p.approval}", "Answer an approval listed by GET /approvals")
    if approval.outcome is not None:
        raise _illegal(
            f"approval {p.approval} was already closed as {approval.outcome.value}",
            "Each approval takes one answer; a later one changes nothing",
        )
    if (p.option is None) == (p.outcome in (ApprovalOutcome.ALLOWED, ApprovalOutcome.DENIED)):
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "the user's answer names the option, a kernel close does not",
            "Give option for allowed and denied only",
        )
    closed = approval.model_copy(
        update={"outcome": p.outcome, "option": p.option, "closed_seq": ctx.seq}
    )
    turn = c.turns[approval.turn]
    c = _set_turn(c, turn.model_copy(update={"touched_seq": ctx.seq}))
    return _put(state, _with(c, approvals={**c.approvals, p.approval: closed}))


# ---------------------------------------------------------------------------- shared queries


def approval_mode_set(state: KernelState, ctx: Ctx, p: ConsoleApprovalModeSet) -> KernelState:
    """T-158: the user's approval choice, global (no conversation) or per conversation. It
    changes no running turn; the session host reads it before each member's next turn."""
    _user(ctx)
    c = state.console
    if p.conversation is None:
        if p.mode is None:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                "the global default approval mode needs a value",
                "Send 'manual' or 'auto'; only a conversation can follow the global default",
            )
        return _put(state, _with(c, approval_default=p.mode))
    conversation = _conversation(c, p.conversation)
    updated = conversation.model_copy(update={"approval": p.mode, "saved_seq": ctx.seq})
    return _put(state, _set_conversation(c, updated))


def effective_approval(state: KernelState, conversation: str) -> ApprovalMode:
    """The mode the next turn of ``conversation``'s members runs with: its own setting, else
    the global default (``auto`` for a log that never set one)."""
    own = state.console.conversations[conversation].approval
    return own if own is not None else state.console.approval_default


def next_project_id(state: KernelState) -> str:
    return f"P-{state.console.last_project + 1:04d}"


def next_conversation_id(state: KernelState) -> str:
    return f"C-{state.console.last_conversation + 1:04d}"


def next_id(state: KernelState, conversation: str, kind: str) -> str:
    """The next member (``m``), turn (``t``), message (``n``) or approval (``a``) id."""
    record = state.console.conversations[conversation]
    last = {
        "m": record.last_member,
        "t": record.last_turn,
        "n": record.last_message,
        "a": record.last_approval,
    }[kind]
    return f"{conversation}.{kind}{last + 1}"


def next_round(state: KernelState, conversation: str) -> int:
    return state.console.conversations[conversation].last_round + 1


def _open_delegations(state: KernelState, conversation: str) -> list[AskRecord]:
    return [
        r
        for r in state.asks.values()
        if r.parent is not None
        and conversation_of(r.parent.member) == conversation
        and r.status not in TERMINAL_ASK_STATUSES
    ]


def busy_reason(state: KernelState, conversation: str) -> str | None:
    """Why ``conversation`` may not move now (PCH-08), or ``None``: a turn runs or is queued
    to end, an approval is open, or a delegated ask of one of its members has not ended."""
    c = state.console
    for turn in c.turns.values():
        if turn.active and conversation_of(turn.id) == conversation:
            return f"{turn.member} is answering ({turn.id})"
    for approval in c.approvals.values():
        if approval.outcome is None and conversation_of(approval.id) == conversation:
            return f"approval {approval.id} is open"
    asks = _open_delegations(state, conversation)
    if asks:
        return f"delegated request {asks[0].id} has not ended"
    conv = c.conversations.get(conversation)
    if conv is not None:
        for member_id in conv.members:
            queued = pending_rounds(state, member_id)
            if queued:
                return f"{member_id} is queued for round {queued[0]}"
    return None


def member_busy_reason(state: KernelState, member_id: str) -> str | None:
    """Why ``member_id`` may not be removed now (T-179), or ``None``: it is answering, an
    approval of its turn is open, or a round that asked it has no ended turn of its own yet.
    Delegations it started are not a reason: they run to the end without it."""
    c = state.console
    member = c.members[member_id]
    if member.active_turn is not None:
        return f"{member_id} is answering ({member.active_turn})"
    for approval in c.approvals.values():
        if approval.outcome is None and approval.member == member_id:
            return f"approval {approval.id} of {member_id} is open"
    queued = pending_rounds(state, member_id)
    if queued:
        return f"{member_id} is queued for round {queued[0]}"
    return None


def parent_for(state: KernelState, source: AskSource) -> AskParent | None:
    """The member turn an ``ask`` from ``source`` belongs to (13.6), or ``None``: the source is
    an MCP session of known vendor and session id that equals a member's bound session of its
    current generation (open, or released but resumable). The running turn, if any, is named.
    ``session_bound`` keeps that binding unique; should two members still match (an older log),
    the answer is ``None``. Never a guess by time."""
    if source.entry != "mcp" or source.vendor is None or source.session is None:
        return None
    matches = [
        member
        for member in state.console.members.values()
        if member.generation > 0
        and not member.removed
        and not member.session_lost
        and member.vendor is source.vendor
        and member.session == source.session
    ]
    if len(matches) != 1:
        return None
    return AskParent(member=matches[0].id, turn=matches[0].active_turn)


def parent_refusal(state: KernelState, source: AskSource, parent: AskParent) -> str | None:
    """Why ``parent`` cannot be recorded for an ask from ``source`` (``ask.accepted`` checks
    it), or ``None``. The parent must be what :func:`parent_for` resolves now."""
    resolved = parent_for(state, source)
    if resolved is None:
        return "the asking session is not bound to any console member"
    if resolved.member != parent.member:
        return f"the asking session is bound to {resolved.member}, not {parent.member}"
    if parent.turn is not None and parent.turn != resolved.turn:
        return f"{parent.member} is not answering in {parent.turn}"
    return None


def delegation_status(record: AskRecord) -> DelegationStatus:
    """13.6: how the page shows a delegated request. Reading it never claims the result."""
    match record.status:
        case AskStatus.QUEUED:
            return DelegationStatus.DISPATCHED
        case AskStatus.RUNNING:
            return DelegationStatus.RUNNING
        case AskStatus.CANCELLED:
            return DelegationStatus.CANCELLED
        case AskStatus.FAILED:
            return DelegationStatus.FAILED
        case _:
            if record.delivered_at is not None:
                return DelegationStatus.HANDED_BACK
            return DelegationStatus.DONE_UNCLAIMED


def delegations(state: KernelState, conversation: str) -> list[AskRecord]:
    """The asks whose parent is a member of ``conversation``, oldest first."""
    return sorted(
        (
            r
            for r in state.asks.values()
            if r.parent is not None and conversation_of(r.parent.member) == conversation
        ),
        key=lambda r: r.accepted_seq,
    )


def member_status(state: KernelState, member_id: str) -> MemberStatus:  # noqa: PLR0911
    """The member's status for the page (13.7). ``paused`` until the reset of a rate limit is
    left to the view, which knows the time; here the last turn decides."""
    c = state.console
    member = c.members[member_id]
    if member.stale:
        return MemberStatus.UNAVAILABLE
    if member.active_turn is not None:
        turn = c.turns[member.active_turn]
        if turn.stopping:
            return MemberStatus.STOPPING
        if any(a.turn == turn.id and a.outcome is None for a in c.approvals.values()):
            return MemberStatus.AWAITING_APPROVAL
        return MemberStatus.RUNNING
    if member.last_turn is not None:
        last = c.turns[member.last_turn]
        if last.reason_code is TurnEndReason.RATE_LIMITED:
            return MemberStatus.PAUSED
    if pending_rounds(state, member_id):
        return MemberStatus.QUEUED
    return MemberStatus.IDLE


def pending_rounds(state: KernelState, member_id: str) -> tuple[int, ...]:
    """Rounds that asked ``member_id`` and that it has no ended turn in yet, in the order their
    openers were posted (a ``queued`` interjection opens a round numbered after rounds posted
    later). A failed turn counts as ended: the user retries it explicitly (never by itself)."""
    c = state.console
    conversation = c.conversations[conversation_of(member_id)]
    answered = {
        t.round
        for t in c.turns.values()
        if t.member == member_id and t.phase is TurnPhase.ENDED and t.outcome is not None
    }
    waiting = [
        r for n, r in conversation.rounds.items() if member_id in r.order and n not in answered
    ]
    return tuple(r.number for r in sorted(waiting, key=lambda r: (r.opener_seq, r.number)))


def delivery_bound(state: KernelState, member_id: str, round_number: int) -> int | None:
    """``bound_seq`` of :class:`orchestra.kernel.console.ports.DeliveryBuilder`: the opener seq
    of the member's next waiting round after ``round_number`` (``None``: none). A package for
    ``round_number`` keeps ``upto_seq`` below it, so that opener is sent with its own round;
    ``turn_dispatched`` and an ``injected`` interjection are refused past it."""
    conversation = state.console.conversations[conversation_of(member_id)]
    this = conversation.rounds[round_number].opener_seq
    later = [
        conversation.rounds[n].opener_seq
        for n in pending_rounds(state, member_id)
        if n != round_number and conversation.rounds[n].opener_seq > this
    ]
    return min(later, default=None)


def rounds_to_reveal(
    state: KernelState, ending: Iterable[str] = ()
) -> tuple[ConsoleRoundRevealed, ...]:
    """The ``console.round_revealed`` events due now: sealed blind rounds every recipient of
    which ended (or is in ``ending``, the turns about to be ended). W3 writes them after each
    ``turn_ended``; :func:`restart_payloads` uses the same rule, so a crash between the last
    ``turn_ended`` and the reveal is repaired at the next start."""
    c = state.console
    closing = frozenset(ending)
    out: list[ConsoleRoundRevealed] = []
    for conversation in sorted(c.conversations.values(), key=lambda v: v.id):
        for number in sorted(conversation.rounds):
            round_ = conversation.rounds[number]
            if round_.sealed and _unfinished(c, conversation.id, round_, closing) is None:
                out.append(ConsoleRoundRevealed(conversation=conversation.id, round=number))
    return tuple(out)


def changed_messages(state: KernelState, conversation: str, after_seq: int) -> tuple[str, ...]:
    """Message ids an ``after_seq`` read returns: posted after it, revealed after it (the id
    and seq of a revealed answer do not change; the page replaces it by id), or whose
    interjection result was recorded after it (a ``queued`` one moved to its new round). Seq
    order."""

    def changed(m: ConsoleMessage) -> bool:
        return any(s is not None and s > after_seq for s in (m.seq, m.revealed_seq, m.steered_seq))

    messages = [
        m
        for m in state.console.messages.values()
        if conversation_of(m.id) == conversation and changed(m)
    ]
    return tuple(m.id for m in sorted(messages, key=lambda m: m.seq))


def changed_turns(state: KernelState, conversation: str, after_seq: int) -> tuple[str, ...]:
    turns = [
        t
        for t in state.console.turns.values()
        if conversation_of(t.id) == conversation and t.touched_seq > after_seq
    ]
    return tuple(t.id for t in sorted(turns, key=lambda t: number_of(t.id)))


def stream_visible(state: KernelState, turn_id: str) -> bool:
    """Whether text deltas of ``turn_id`` may go out on the conversation stream: never while
    its round is a sealed blind round (not even the length)."""
    turn = state.console.turns[turn_id]
    return not _sealed_round(state.console, turn)


def restart_payloads(state: KernelState, at: datetime) -> tuple[Payload, ...]:
    """What the kernel writes, in order, when it starts on a log whose console was busy
    (13.4): open approvals are cancelled; active turns end as interrupted (``delivery_unknown``
    when the send was never confirmed: the package may have been read, so it is marked as
    possibly seen and never re-sent by itself); interjections without a recorded result are
    ``unknown`` (there may have been a successful send before the crash); sealed rounds whose
    recipients have now all ended are revealed (:func:`rounds_to_reveal`); open processes are
    released. Nothing is sent again. Pure: the caller writes each payload as its own event."""
    c = state.console
    out: list[Payload] = [
        ConsoleApprovalClosed(approval=a.id, outcome=ApprovalOutcome.CANCELLED, at=at)
        for a in _by_number(c.approvals.values())
        if a.outcome is None
    ]
    ending = [t.id for t in c.turns.values() if t.active]
    for turn in _by_number(c.turns.values()):
        if turn.active:
            out.append(
                ConsoleTurnEnded(
                    turn=turn.id,
                    member=turn.member,
                    round=turn.round,
                    outcome=TurnOutcome.INTERRUPTED,
                    reason_code=TurnEndReason.RESTART
                    if turn.phase is TurnPhase.STARTED
                    else TurnEndReason.DELIVERY_UNKNOWN,
                    at=at,
                )
            )
    unsettled = sorted(
        (m for m in c.messages.values() if m.joins_turn is not None and m.steer is None),
        key=lambda m: m.seq,
    )
    out.extend(
        ConsoleInterjected(turn=m.joins_turn, message=m.id, result=SteerResult.UNKNOWN)
        for m in unsettled
        if m.joins_turn is not None
    )
    out.extend(rounds_to_reveal(state, ending))
    out.extend(
        ConsoleSessionReleased(
            member=m.id,
            generation=m.generation,
            reason=ReleaseReason.UNCONFIRMED if m.stale else ReleaseReason.RESTART,
        )
        for m in sorted(c.members.values(), key=lambda m: m.id)
        if m.live
    )
    return tuple(out)


def _by_number[T: (ConsoleTurn, ConsoleApproval)](items: Iterable[T]) -> list[T]:
    return sorted(items, key=lambda item: (conversation_of(item.id), number_of(item.id)))


# ---------------------------------------------------------------------------- T-181: hand-back


def wakeable_asks(state: KernelState, member_id: str) -> tuple[AskRecord, ...]:
    """The finished requests the console still has to hand back to ``member_id`` (T-181), oldest
    first: asked by it with ``wake`` set, ended in any way, neither delivered (``ask_get``, a
    hook) nor carried by a notice yet. Requests accepted before the feature never qualify."""
    return tuple(
        sorted(
            (
                r
                for r in state.asks.values()
                if r.wake
                and r.parent is not None
                and r.parent.member == member_id
                and r.status in TERMINAL_ASK_STATUSES
                and r.delivered_at is None
                and r.notice is None
            ),
            key=lambda r: r.accepted_seq,
        )
    )


def wake_blocker(state: KernelState, member_id: str) -> str | None:
    """Why finished delegations are not handed back to ``member_id`` by themselves now (T-181),
    or ``None``: removed, conversation deleted, held by the user's stop, an open approval, or no
    usable process. The user's own message hands them over regardless (:func:`wakeable_asks`)."""
    c = state.console
    member = c.members.get(member_id)
    if member is None or member.removed:
        return "the member was removed"
    conversation = c.conversations.get(conversation_of(member_id))
    if conversation is None or conversation.hidden:
        return "the conversation is deleted"
    if member.wake_held:
        return "the user stopped the member and has not written to it since"
    if member.stale:
        return "the member's process is not confirmed stopped"
    for approval in c.approvals.values():
        if approval.outcome is None and approval.member == member_id:
            return f"approval {approval.id} is open"
    return None


def notice_placement(state: KernelState, member_id: str) -> tuple[int, str | None]:
    """Where a delegation notice for ``member_id`` goes (T-181): ``(round, joins_turn)``. Its
    running turn when that can take an addition (not stopping, not blind); else a round it
    still has to start and no turn took (the unsent notice or message); else the next round."""
    c = state.console
    member = c.members[member_id]
    conversation = c.conversations[conversation_of(member_id)]
    if member.active_turn is not None:
        turn = c.turns[member.active_turn]
        if not turn.stopping and conversation.rounds[turn.round].mode is not RoundMode.BLIND:
            return turn.round, turn.id
        return conversation.last_round + 1, None
    taken = {t.round for t in c.turns.values() if t.member == member_id}
    for number in pending_rounds(state, member_id):
        if number not in taken:
            return number, None
    return conversation.last_round + 1, None


def handed_notices(state: KernelState, member_id: str) -> tuple[AskRecord, ...]:
    """The requests whose notice reached ``member_id`` (T-181): carried by a notice message the
    member's cursor has passed (and no package left out), not yet recorded as delivered."""
    c = state.console
    member = c.members.get(member_id)
    if member is None:
        return ()
    omitted = {m for t in c.turns.values() if t.member == member_id for m in t.omitted}
    found: list[AskRecord] = []
    for record in state.asks.values():
        if (
            record.notice is not None
            and record.parent is not None
            and record.parent.member == member_id
            and record.delivered_at is None
            and record.status in TERMINAL_ASK_STATUSES
            and record.notice not in omitted
            and member.generation > 0
            and member.cursor >= c.messages[record.notice].seq
        ):
            found.append(record)
    return tuple(sorted(found, key=lambda r: r.accepted_seq))
