"""Who is calling: brain sessions, seat tokens and how actors are described (architecture 3.8).

A brain session reaches the kernel through ``orchestra mcp``, which sends the harness's own
session id and, for the seat holder, the seat token (``schemas/api.py``, "M3: commander API").
The kernel keeps only the SHA-256 of a token and compares in constant time. Nothing here writes
a token anywhere.
"""

import hashlib
import hmac
import secrets
from dataclasses import dataclass

from orchestra.kernel.reducers.chat import member_of_vendor
from orchestra.kernel.reducers.context import same_session
from orchestra.kernel.reducers.state import KernelState, MissionState
from orchestra.schemas.api import CHAT_BRAIN_ENTRY, ENTRY_FOR_VENDOR
from orchestra.schemas.common import MissionId, Vendor
from orchestra.schemas.events import Actor, BrainActor, KernelActor, UserActor, WorkerActor
from orchestra.schemas.mission import Commander
from orchestra.schemas.payloads import DEFAULT_THREAD_ID, SessionIdentity, ThreadId

UNKNOWN_SESSION = "(unknown session)"
"""The ``session`` of a brain actor whose request carried no session id: it may read, and never
run a commander operation (6.1)."""


def new_seat_token() -> str:
    """A fresh seat token: 32 random bytes, URL-safe."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_matches(token: str | None, sha256: str) -> bool:
    """Whether ``token`` hashes to ``sha256`` (constant time)."""
    if not token:
        return False
    return hmac.compare_digest(hash_token(token).encode("ascii"), sha256.encode("ascii"))


def session_identity(vendor: Vendor, session: str, entry: str | None = None) -> SessionIdentity:
    """The identity of a harness session; ``entry`` overrides the harness's native entry (a
    hosted chat brain's is ``chat``)."""
    return SessionIdentity(
        entry=entry or ENTRY_FOR_VENDOR[vendor], harness=vendor, session_key=session
    )


def is_hosted_brain(state: KernelState, vendor: Vendor, session: str | None) -> bool:
    """Whether ``session`` is a chat brain's session the kernel itself started (CHT-01).

    A session may call itself a chat brain (``orchestra mcp --entry chat``); the kernel believes
    it only when the session id is the one it recorded in ``brain.session_started``."""
    member = member_of_vendor(vendor)
    if member is None or not session:
        return False
    record = state.chat.brains.get(member)
    return record is not None and record.thread_of_session(session) is not None


def hosted_brain_thread(state: KernelState, holder: SessionIdentity) -> ThreadId | None:
    """Return the chat thread a hosted brain session belongs to, or ``None``.

    The entry is not checked: older logs hold a hosted brain's seat under its native entry (a
    Gemini that transferred the seat to itself, T-080), and a session id the kernel recorded for
    a brain is that brain's whatever the holder's entry says."""
    member = member_of_vendor(holder.harness)
    if member is None:
        return None
    record = state.chat.brains.get(member)
    if record is None:
        return None
    return record.thread_of_session(holder.session_key)


def actor_thread(state: KernelState, actor: Actor) -> ThreadId | None:
    """The chat thread a hosted brain actor speaks in, or ``None`` (not a hosted brain)."""
    if not isinstance(actor, BrainActor):
        return None
    member = member_of_vendor(actor.vendor)
    record = None if member is None else state.chat.brains.get(member)
    return None if record is None else record.thread_of_session(actor.session)


def actual_commander(state: KernelState, actor: Actor) -> Commander | None:
    """The brain and model a new mission is commanded with (T-069): what the proposing hosted
    brain's session actually runs on, else what the user configured for that brain. ``None``
    when the proposer is not a hosted brain: its model is not known to the kernel."""
    if not isinstance(actor, BrainActor) or member_of_vendor(actor.vendor) is None:
        return None
    member = member_of_vendor(actor.vendor)
    record = None if member is None else state.chat.brains.get(member)
    thread = None if record is None else record.thread_of_session(actor.session)
    if record is None or thread is None:
        return None
    own = record.overrides.get(thread)
    model = record.session_for(thread).session_model or (own.model if own else record.model)
    if not model:
        return None
    return Commander(brain=actor.vendor, model=model[:64])


def thread_mission(state: KernelState, thread: ThreadId) -> MissionId | None:
    """The active mission whose seat is held by a chat session of ``thread``: the mission the
    conversation commands (T-049), ``None`` when it commands none. A seat held by a hosted
    session without a recorded thread belongs to the default thread."""
    for mission_id in state.active_missions:
        seat = state.missions[mission_id].seat
        if seat is None:
            continue
        holder_thread = hosted_brain_thread(state, seat.holder)
        if seat.holder.entry != CHAT_BRAIN_ENTRY and holder_thread is None:
            continue
        if holder_thread == thread or (holder_thread is None and thread == DEFAULT_THREAD_ID):
            return mission_id
    return None


def conversation_of(state: KernelState, holder: SessionIdentity) -> str:
    """The conversation a session speaks in (T-049): a hosted chat brain's is its chat thread,
    any other session is a conversation of its own."""
    thread = hosted_brain_thread(state, holder)
    if thread is not None:
        return f"thread:{thread}"
    return f"session:{holder.harness.value}:{holder.session_key}"


def commanded_by(state: KernelState, holder: SessionIdentity) -> tuple[MissionId, ...]:
    """The active missions whose seat is held by a session in ``holder``'s conversation."""
    conversation = conversation_of(state, holder)
    return tuple(
        mission_id
        for mission_id in state.active_missions
        if (seat := state.missions[mission_id].seat) is not None
        and conversation_of(state, seat.holder) == conversation
    )


def seat_conflict(
    state: KernelState, mission: MissionId, holder: SessionIdentity
) -> MissionId | None:
    """The other active mission that ``holder``'s conversation already commands, if any: one
    conversation commands one active mission at a time (T-049). Completed missions do not count,
    nor does ``mission`` itself (the holder claiming it again)."""
    return next((m for m in commanded_by(state, holder) if m != mission), None)


def chat_entry_for(
    state: KernelState, vendor: Vendor, session: str | None, claimed: str | None
) -> str | None:
    """``chat`` for a hosted brain that says so, else ``None`` (the native entry)."""
    if claimed == CHAT_BRAIN_ENTRY and is_hosted_brain(state, vendor, session):
        return CHAT_BRAIN_ENTRY
    return None


def missing_session_reason() -> tuple[str, str]:
    return (
        "Orchestra cannot obtain this session id",
        "The harness may not be passing its session id to the MCP service. "
        "Use a session that reports its id or ask the user to run the command in the console.",
    )


def is_unidentified(actor: Actor) -> bool:
    """A brain actor without a session id."""
    return isinstance(actor, BrainActor) and actor.session == UNKNOWN_SESSION


@dataclass(frozen=True, slots=True)
class BrainIdentity:
    """What the request headers said about a brain session, checked against a mission's seat."""

    actor: BrainActor
    token_problem: str | None = None
    """Set when the session holds the mission's seat but did not prove it with the token."""


def resolve_brain(
    vendor: Vendor,
    session: str | None,
    token: str | None,
    mission: MissionState | None,
    mission_id: MissionId | None,
    *,
    hosted: bool = False,
) -> BrainIdentity:
    """The :class:`BrainActor` for a request (6.1, "大脑身份").

    ``seat`` is the mission id only when the session is the seat holder and the token fits.
    ``hosted``: the session is a chat brain the kernel itself started and it says so (see
    :func:`chat_entry_for`). The kernel vouches for such a session, so when it holds the seat as
    a chat session it does not need the token: the token lives in the memory of its ``orchestra
    mcp`` process and is lost whenever that process is replaced, which used to cost the model a
    failed call and a ``seat_claim`` every time (T-045).
    """
    if not session:
        return BrainIdentity(BrainActor(vendor=vendor, session=UNKNOWN_SESSION))
    actor = BrainActor(vendor=vendor, session=session)
    seat = mission.seat if mission is not None else None
    if seat is None or not same_session(actor, seat.holder):
        return BrainIdentity(actor)
    if token_matches(token, seat.token_sha256) or (
        hosted and seat.holder.entry == CHAT_BRAIN_ENTRY
    ):
        return BrainIdentity(actor.model_copy(update={"seat": mission_id}))
    problem = (
        "this session holds the command seat, but the seat token is missing or wrong; "
        "claim the seat again to get a new token"
    )
    return BrainIdentity(actor, problem)


def describe_actor(actor: Actor) -> str:
    """Human-readable author of a record (knowledge entries, event lines)."""
    match actor:
        case UserActor():
            return f"user ({actor.entry})"
        case BrainActor():
            entry = ENTRY_FOR_VENDOR[actor.vendor]
            return f"{entry} session {actor.session}"
        case WorkerActor():
            return f"executor of {actor.task}"
        case KernelActor():
            return "kernel"
