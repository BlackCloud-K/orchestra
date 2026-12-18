"""The group chat (CHT-02, CHT-03, CHT-04, CHT-08, CHT-09, CHT-10).

The reducer checks that every chat event fits the rounds the log has built so far and keeps the
few facts delivery needs: which brain was asked in which round, who has been sent it and who has
answered, each brain's cursor, and which source events already have a system report. The texts
stay in the log; the chat's history is a projection of it.

Two rules keep a round from closing badly. A brain cannot hand back its answer while the user
has added a message to the round that the brain was not sent (the host sends it first, CHT-08).
And the kernel may close a brain's part of a round with a placeholder answer when the brain will
not answer it: its turn failed, or its session could not start and the other brain of a blind or
sequential round waits for it.
"""

from orchestra.kernel.reducers.context import Ctx, get_mission
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    BrainOverride,
    BrainRecord,
    BrainSessionRecord,
    ChatRound,
    ChatState,
    ChatThreadRecord,
    KernelState,
)
from orchestra.schemas.api import CHAT_BRAIN_ENTRY
from orchestra.schemas.common import MissionId, Vendor
from orchestra.schemas.events import Actor, BrainActor, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BothMode,
    BrainConfigured,
    BrainSessionStarted,
    BrainTurnStopped,
    BrainTurnUsage,
    BrainWakeMoved,
    ChatAuthor,
    ChatDelivered,
    ChatKind,
    ChatMember,
    ChatMessage,
    ChatProgress,
    ChatRevealed,
    ChatThreadCreated,
    ChatThreadHidden,
    ChatThreadRenamed,
    SessionIdentity,
    ThreadId,
)

_VENDOR_OF = {
    ChatMember.CLAUDE: Vendor.CLAUDE,
    ChatMember.GEMINI: Vendor.AGY,
    ChatMember.CODEX: Vendor.CODEX,
}

STEERABLE_MEMBERS = frozenset({ChatMember.CLAUDE, ChatMember.CODEX})
"""The brains whose running turn takes a message from the user (CHT-08); Gemini's messages wait
for its next round."""


def brain_vendor(member: ChatMember) -> Vendor:
    """The harness that hosts ``member``."""
    return _VENDOR_OF[member]


def member_of_vendor(vendor: Vendor) -> ChatMember | None:
    """The chat member a harness hosts, or ``None`` for a harness that hosts none."""
    for member, found in _VENDOR_OF.items():
        if found is vendor:
            return member
    return None


def _put(state: KernelState, chat: ChatState) -> KernelState:
    return state.model_copy(update={"chat": chat})


def _put_thread(chat: ChatState, rec: ChatThreadRecord) -> ChatState:
    return chat.model_copy(update={"threads": {**chat.threads, rec.id: rec}})


def _get_thread(chat: ChatState, thread_id: ThreadId) -> ChatThreadRecord:
    found = chat.threads.get(thread_id)
    if found is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"chat thread '{thread_id}' does not exist",
            "Create the thread first or use an existing thread id",
        )
    return found


def _put_round(chat: ChatState, thread_id: ThreadId, round_: ChatRound) -> ChatState:
    rec = _get_thread(chat, thread_id)
    return _put_thread(
        chat, rec.model_copy(update={"rounds": {**rec.rounds, round_.number: round_}})
    )


def thread_created(state: KernelState, ctx: Ctx, payload: ChatThreadCreated) -> KernelState:
    _scope(state, ctx)
    if not isinstance(ctx.actor, UserActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the user can create a chat thread",
            "Create a thread from the console or CLI",
        )
    if payload.thread in state.chat.threads:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"chat thread '{payload.thread}' already exists",
            "Use a new thread id",
        )
    rec = ChatThreadRecord(id=payload.thread, title=payload.title)
    return _put(state, _put_thread(state.chat, rec))


def _user_only(ctx: Ctx, what: str) -> None:
    if not isinstance(ctx.actor, UserActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the user can {what}",
            "Do it from the console page",
        )


def hosted_seats(state: KernelState) -> list[tuple[MissionId, ThreadId, ChatMember]]:
    """Per mission whose command seat a hosted chat brain holds: the mission, the thread of the
    holding session and the brain (T-044: the sidebar's "commanding" line, the delete guard)."""
    found: list[tuple[MissionId, ThreadId, ChatMember]] = []
    for mission_id, mission in state.missions.items():
        seat = mission.seat
        if seat is None:
            continue
        member = member_of_vendor(seat.holder.harness)
        record = state.chat.brains.get(member) if member is not None else None
        if member is None or record is None:
            continue
        thread = record.thread_of_session(seat.holder.session_key)
        if thread is not None:
            found.append((mission_id, thread, member))
    return found


def _hosted_in_thread(state: KernelState, thread_id: ThreadId) -> list[str]:
    """Missions whose command seat is held by a hosted brain session of ``thread_id``."""
    return [m for m, thread, _ in hosted_seats(state) if thread == thread_id]


def thread_renamed(state: KernelState, ctx: Ctx, payload: ChatThreadRenamed) -> KernelState:
    _scope(state, ctx)
    _user_only(ctx, "rename a chat thread")
    rec = _get_thread(state.chat, payload.thread)
    if rec.hidden:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"chat thread '{payload.thread}' was deleted",
            "Rename a conversation that is still listed",
        )
    return _put(state, _put_thread(state.chat, rec.model_copy(update={"title": payload.title})))


def thread_hidden(state: KernelState, ctx: Ctx, payload: ChatThreadHidden) -> KernelState:
    """Delete = hide (T-044). A thread that commands a mission or has a brain answering in it
    stays: the user moves the seat first or waits for the answer."""
    _scope(state, ctx)
    _user_only(ctx, "delete a chat thread")
    rec = _get_thread(state.chat, payload.thread)
    if rec.hidden:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"chat thread '{payload.thread}' is already deleted",
            "Nothing to do",
        )
    commanding = _hosted_in_thread(state, payload.thread)
    if commanding:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"chat thread '{payload.thread}' commands {', '.join(commanding)}",
            "Transfer the command seat to another conversation first, then delete this one",
        )
    busy = [m.value for m in ChatMember if m.is_brain and rec.busy_round(m)]
    if busy:
        raise InvalidEventError(
            RejectCode.CONFLICT,
            f"{', '.join(busy)} is generating an answer in chat thread '{payload.thread}'",
            "Wait for the answer to finish, then delete the conversation",
        )
    return _put(state, _put_thread(state.chat, rec.model_copy(update={"hidden": True})))


def turn_stopped(state: KernelState, ctx: Ctx, payload: BrainTurnStopped) -> KernelState:
    """The user stopped the brains' turns in a thread: a record, no state change (T-050)."""
    _user_only(ctx, "stop a brain's turn")
    _get_thread(state.chat, payload.thread)
    return state


def turn_usage(state: KernelState, ctx: Ctx, payload: BrainTurnUsage) -> KernelState:
    """Tokens of one brain turn: a record for the console's usage view, no state change."""
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the kernel records what a brain's turn used",
            "Let the brain host write the usage",
        )
    _get_thread(state.chat, payload.thread)
    return state


def _scope(state: KernelState, ctx: Ctx) -> None:
    if ctx.mission is not None:
        get_mission(state, ctx)


def _author_member(author: ChatAuthor) -> ChatMember:
    return ChatMember(author.value)


def _check_actor(actor: Actor, author: ChatAuthor, *, placeholder_ok: bool = False) -> None:
    brain = author in (ChatAuthor.CLAUDE, ChatAuthor.GEMINI, ChatAuthor.CODEX)
    ok = (
        (author is ChatAuthor.USER and isinstance(actor, UserActor))
        or (author is ChatAuthor.SYSTEM and isinstance(actor, KernelActor))
        or (
            brain
            and isinstance(actor, BrainActor)
            and actor.vendor is brain_vendor(_author_member(author))
        )
        or (brain and placeholder_ok and isinstance(actor, KernelActor))
    )
    if not ok:
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"a message written as '{author}' cannot come from this actor",
            "Write user messages as the user, brain messages from that brain's own session "
            "(the kernel only closes a brain's round with a placeholder answer), and system "
            "reports as the kernel",
        )


def _round(chat: ChatState, thread_id: ThreadId, number: int) -> ChatRound:
    rec = _get_thread(chat, thread_id)
    found = rec.rounds.get(number)
    if found is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"chat round {number} does not exist in thread {thread_id}",
            f"Use a round from the chat (the latest is {rec.last_round})",
        )
    return found


def _stale(reason: str) -> InvalidEventError:
    return InvalidEventError(
        RejectCode.CONFLICT,
        f"{reason}; the chat changed since the message was prepared",
        "Read the chat state again and send the message again",
    )


# ---------------------------------------------------------------------------- messages


def _user_message(chat: ChatState, ctx: Ctx, payload: ChatMessage) -> ChatState:
    rec = _get_thread(chat, payload.thread)
    if rec.hidden:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"chat thread '{payload.thread}' was deleted",
            "Start a new conversation instead",
        )
    if payload.round == rec.last_round + 1:
        busy = tuple(m for m in payload.to if rec.busy_round(m) is not None)
        if payload.queued_for != busy:
            raise _stale(f"the busy receivers are {list(map(str, busy))}")
        opened = ChatRound(
            number=payload.round,
            opener_seq=ctx.seq,
            receivers=payload.to,
            both=payload.both,
        )
        return _put_thread(
            chat,
            rec.model_copy(
                update={
                    "rounds": {**rec.rounds, payload.round: opened},
                    "last_round": payload.round,
                }
            ),
        )
    if not 1 <= payload.round <= rec.last_round:
        raise InvalidEventError(
            RejectCode.OUT_OF_ORDER,
            f"round {payload.round} cannot follow round {rec.last_round}",
            f"Open the next round, {rec.last_round + 1}, or join one that exists",
        )
    # An interjection joins the round of the brain that is answering (CHT-08).
    current = rec.rounds[payload.round]
    if (
        payload.both is not None
        or len(payload.to) != 1
        or payload.queued_for
        or payload.to[0] not in STEERABLE_MEMBERS
        or not current.busy(payload.to[0])
        or current.both is BothMode.BLIND
    ):
        raise _stale(
            f"round {payload.round} takes no interjection (only a busy Claude or "
            f"Codex can be interrupted, and not in a blind round; Gemini's messages wait for its "
            f"next round)"
        )
    joined = current.model_copy(update={"interjections": (*current.interjections, ctx.seq)})
    return _put_round(chat, payload.thread, joined)


def _report(chat: ChatState, ctx: Ctx, payload: ChatMessage) -> ChatState:
    assert payload.report is not None  # noqa: S101 - the payload model guarantees it
    source = payload.report.source_seq
    if source is None:
        return chat
    if source in chat.reported:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"event {source} already has a system report",
            "Nothing to do; each event is reported once",
        )
    if source >= ctx.seq:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"the report names event {source}, which is not before this one",
            "Name the committed event the report is about",
        )
    return chat.model_copy(update={"reported": (*chat.reported, source)})


def _check_sealed(current: ChatRound, payload: ChatMessage) -> None:
    blind = current.both is BothMode.BLIND and not current.revealed
    if payload.sealed != blind:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"round {payload.round} is {'' if blind else 'not '}a blind round awaiting its "
            f"reveal, so the answer must be {'' if blind else 'un'}sealed",
            "Seal the answers of a blind round until chat.revealed, and only those",
        )


def _placeholder(chat: ChatState, payload: ChatMessage) -> ChatState:
    """The kernel closes a brain's part of a round the brain will not answer: its turn failed,
    or its session could not start. The brain counts as sent the round (its cursor stays, so
    what it missed goes with its next package) and as having answered it."""
    member = _author_member(payload.author)
    if payload.kind is not ChatKind.MESSAGE or payload.round == 0:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            "the kernel writes for a brain only the placeholder answer that closes its round",
            "Write the placeholder as a message of the round the brain will not answer",
        )
    current = _round(chat, payload.thread, payload.round)
    if member not in current.receivers or member in current.done:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"{member} {'already answered' if member in current.done else 'was not asked in'} "
            f"round {payload.round}",
            "Close only a round the brain was asked and has not answered",
        )
    _check_sealed(current, payload)
    delivered = current.delivered if member in current.delivered else (*current.delivered, member)
    closed = current.model_copy(update={"delivered": delivered, "done": (*current.done, member)})
    return _put_round(chat, payload.thread, closed)


def _brain_message(chat: ChatState, payload: ChatMessage) -> ChatState:
    member = _author_member(payload.author)
    if payload.round == 0:
        if payload.sealed:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                "a message outside any round cannot be sealed",
                "Seal only the answers of a blind round",
            )
        _get_thread(chat, payload.thread)
        return chat
    current = _round(chat, payload.thread, payload.round)
    if member not in current.receivers:
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"{member} was not asked in round {payload.round}",
            "Answer only the rounds that were sent to you",
        )
    if not current.busy(member):
        what = "already answered" if member in current.done else "was not sent this round yet"
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"{member} {what} (round {payload.round})",
            "Confirm the delivery of the round first (chat.delivered); answer a round once",
        )
    if payload.kind is ChatKind.NOTES:
        return chat
    _check_sealed(current, payload)
    if chat.unsent_interjection(member, current, payload.thread):
        raise _stale(
            f"the user added to round {payload.round} after {member} was last sent it, so "
            "the answer would leave that message unanswered (send it to the brain first)"
        )
    answered = current.model_copy(update={"done": (*current.done, member)})
    return _put_round(chat, payload.thread, answered)


def message(state: KernelState, ctx: Ctx, payload: ChatMessage) -> KernelState:
    _scope(state, ctx)
    _check_actor(ctx.actor, payload.author, placeholder_ok=True)
    chat = state.chat
    number = int(payload.id[2:])
    if number != chat.messages + 1:
        raise InvalidEventError(
            RejectCode.DUPLICATE if number <= chat.messages else RejectCode.OUT_OF_ORDER,
            f"message {payload.id} cannot be written; the next id is C-{chat.messages + 1:04d}",
            "Take the id from the current chat state",
        )
    match payload.author:
        case ChatAuthor.USER:
            chat = _user_message(chat, ctx, payload)
        case ChatAuthor.SYSTEM:
            chat = _report(chat, ctx, payload)
        case _ if isinstance(ctx.actor, KernelActor):
            chat = _placeholder(chat, payload)
        case _:
            chat = _brain_message(chat, payload)
    # Away is the user's switch alone (12-12): a message of theirs does not end it.
    return _put(state, chat.model_copy(update={"messages": chat.messages + 1}))


# ---------------------------------------------------------------------------- the rest


def progress(state: KernelState, ctx: Ctx, payload: ChatProgress) -> KernelState:
    _scope(state, ctx)
    _check_actor(ctx.actor, ChatAuthor(payload.author.value))
    _get_thread(state.chat, payload.thread)
    if payload.round == 0:
        return state
    current = _round(state.chat, payload.thread, payload.round)
    if not current.busy(payload.author):
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"{payload.author} is not answering round {payload.round}",
            "Report progress only while answering a round that was delivered",
        )
    return state


def delivered(state: KernelState, ctx: Ctx, payload: ChatDelivered) -> KernelState:
    _scope(state, ctx)
    chat = state.chat
    rec = _get_thread(chat, payload.thread)
    if payload.upto_seq >= ctx.seq:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"event {payload.upto_seq} does not exist yet, so it cannot have been delivered",
            "Confirm the sequence number of the last message in the package",
        )
    member = payload.member
    rounds = {
        number: current.model_copy(update={"delivered": (*current.delivered, member)})
        if (
            member in current.receivers
            and member not in current.delivered
            and current.opener_seq <= payload.upto_seq
        )
        else current
        for number, current in rec.rounds.items()
    }
    cursor = max(rec.cursor(member), payload.upto_seq)
    updated = rec.model_copy(update={"rounds": rounds, "cursors": {**rec.cursors, member: cursor}})
    return _put(state, _put_thread(chat, updated))


def revealed(state: KernelState, ctx: Ctx, payload: ChatRevealed) -> KernelState:
    _scope(state, ctx)
    current = _round(state.chat, payload.thread, payload.round)
    if current.both is not BothMode.BLIND:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"round {payload.round} is not a blind round",
            "Only a blind round has answers to reveal",
        )
    if current.revealed or set(current.done) != set(current.receivers):
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"round {payload.round} "
            + ("is already revealed" if current.revealed else "still waits for an answer"),
            "Reveal a blind round once, after both brains have answered",
        )
    return _put(
        state,
        _put_round(state.chat, payload.thread, current.model_copy(update={"revealed": True})),
    )


# ---------------------------------------------------------------------------- brains


def _put_brain(state: KernelState, member: ChatMember, record: BrainRecord) -> KernelState:
    chat = state.chat
    return _put(state, chat.model_copy(update={"brains": {**chat.brains, member: record}}))


def brain_configured(state: KernelState, ctx: Ctx, payload: BrainConfigured) -> KernelState:
    """The user chose a brain's model and effort; only a person at an entry may."""
    if not isinstance(ctx.actor, UserActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the user can choose a brain's model and effort",
            "Choose it on the console page (POST /api/v1/brains/<member>)",
        )
    record = state.chat.brains.get(payload.member, BrainRecord())
    if payload.thread is None:
        changed = record.model_copy(update={"model": payload.model, "effort": payload.effort})
        return _put_brain(state, payload.member, changed)
    _get_thread(state.chat, payload.thread)
    overrides = dict(record.overrides)
    if payload.reset:
        overrides.pop(payload.thread, None)
    else:
        overrides[payload.thread] = BrainOverride(model=payload.model, effort=payload.effort)
    return _put_brain(state, payload.member, record.model_copy(update={"overrides": overrides}))


def brain_session_started(
    state: KernelState, ctx: Ctx, payload: BrainSessionStarted
) -> KernelState:
    """The kernel started a brain's session; the id is kept per (member, thread) (CHT-11)."""
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the kernel starts a brain's session",
            "Let the brain host open the session",
        )
    _get_thread(state.chat, payload.thread)
    record = state.chat.brains.get(payload.member, BrainRecord())
    old_session = record.sessions.get(payload.thread)
    new_session = (old_session or BrainSessionRecord()).model_copy(
        update={
            "session_id": payload.session_id,
            "session_model": payload.model,
            "session_effort": payload.effort,
            "session_instructions": payload.instructions,
        }
    )
    started = record.model_copy(
        update={"sessions": {**record.sessions, payload.thread: new_session}}
    )
    state = _put_brain(state, payload.member, started)
    if (
        old_session is None
        or old_session.session_id is None
        or old_session.session_id == payload.session_id
    ):
        return state
    return _move_seats(
        state, brain_vendor(payload.member), old_session.session_id, payload.session_id
    )


def _move_seats(state: KernelState, vendor: Vendor, old: str, new: str) -> KernelState:
    """A new session replaced a hosted brain's old one (it could not be resumed): the seats the
    old session held as a chat brain go to the new one, so the commander keeps its seat and its
    wakes. The token stays with the seat; the new session fetches its own by claiming again."""
    before = SessionIdentity(entry=CHAT_BRAIN_ENTRY, harness=vendor, session_key=old)
    after = before.model_copy(update={"session_key": new})
    missions = {
        mission_id: mission.model_copy(
            update={"seat": mission.seat.model_copy(update={"holder": after})}
        )
        if mission.seat is not None and mission.seat.holder == before
        else mission
        for mission_id, mission in state.missions.items()
    }
    return state.model_copy(update={"missions": missions})


def brain_wake_moved(state: KernelState, ctx: Ctx, payload: BrainWakeMoved) -> KernelState:
    """The host woke a brain, or first saw it hold a seat: where its wakes stand (CHT-10)."""
    if not isinstance(ctx.actor, KernelActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            "only the kernel wakes a brain",
            "Let the brain host record the wake",
        )
    _get_thread(state.chat, payload.thread)
    for mission_id, seq in payload.cursors.items():
        if mission_id not in state.missions or seq >= ctx.seq:
            raise InvalidEventError(
                RejectCode.UNKNOWN_OBJECT,
                f"the wake of mission {mission_id} cannot stop at event {seq}",
                "Name missions that exist and events that come before this one",
            )
    record = state.chat.brains.get(payload.member, BrainRecord())
    sess = record.session_for(payload.thread).model_copy(
        update={"wake_cursors": dict(payload.cursors)}
    )
    moved = record.model_copy(update={"sessions": {**record.sessions, payload.thread: sess}})
    return _put_brain(state, payload.member, moved)
