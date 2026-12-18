"""Group chat requests, responses and the hand-offs to the brain host (architecture.md 3.12).

The events themselves are the payload models in :mod:`orchestra.schemas.payloads`
(``ChatMessage`` and friends); this module holds what crosses the kernel's edges: the HTTP
bodies, the history the console loads, and the two shapes the brain host (WP4.6) exchanges with
the chat: a :class:`DeliveryPackage` going to a brain and a :class:`BrainTurnOutput` coming back.
"""

from typing import Annotated, Self

from pydantic import AwareDatetime, Field, model_validator

from orchestra.schemas.common import EventId, FrozenModel, MissionId, NonEmptyStr, Text
from orchestra.schemas.payloads import (
    DEFAULT_THREAD_ID,
    BothMode,
    ChatAuthor,
    ChatKind,
    ChatMember,
    ChatReportInfo,
    MessageId,
    ProjectPath,
    ThreadId,
)

CHAT_ENTRY = "console"
"""The entry a user message from the console page comes in through."""

MAX_HISTORY = 2000
DEFAULT_HISTORY = 500


class ChatThreadBody(FrozenModel):
    """``POST /api/v1/chat/threads``: create a new conversation thread (CHT-11)."""

    title: Text | None = None


class ChatThreadRenameBody(FrozenModel):
    """``POST /api/v1/chat/threads/{id}:rename``: the user's own title for a conversation."""

    title: Text


class ChatStopBody(FrozenModel):
    """``POST /api/v1/chat/threads/{id}:stop``: end the turns of the named brains (none named:
    every brain answering in the conversation)."""

    members: tuple[ChatMember, ...] = ()


class ChatStopped(FrozenModel):
    """The brains whose turn was ended; empty when none was answering (nothing is written)."""

    thread: ThreadId
    stopped: tuple[ChatMember, ...] = ()


class ChatThreadView(FrozenModel):
    """Summary of one conversation thread (deleted ones are not listed)."""

    id: ThreadId
    title: str
    last_round: int = 0
    commanding: tuple[MissionId, ...] = ()
    """Missions whose command seat is held by a brain session of this conversation."""
    seat_member: ChatMember | None = None
    """The brain that holds a seat in this conversation (the default recipient), if any."""


class ChatThreadTitled(FrozenModel):
    """``POST /api/v1/chat/threads/{id}:suggest_title`` answer: the title that was set."""

    thread: ChatThreadView
    by: ChatMember
    model: str


class ChatMessageBody(FrozenModel):
    """``POST /api/v1/chat/messages``: the user says something to the group."""

    text: Text
    thread: ThreadId = DEFAULT_THREAD_ID
    mentions: tuple[ChatMember, ...] = ()
    """Who the user addressed with @; empty lets the deterministic rule choose (CHT-03)."""
    both: BothMode | None = None
    """Ask both brains, one after the other or blind (CHT-04); the user's choice only."""
    attachments: tuple[ProjectPath, ...] = ()


class ChatSent(FrozenModel):
    """Response to a user message: the event, and where the message went."""

    seq: int
    id: EventId
    message: MessageId
    thread: ThreadId = DEFAULT_THREAD_ID
    round: int
    to: tuple[ChatMember, ...]
    queued_for: tuple[ChatMember, ...] = ()
    """Receivers still busy; the console shows the message as queued for them (CHT-08)."""
    interjection: bool = False
    """The message joined the round Claude is answering instead of opening a new one."""


class ChatMessageView(FrozenModel):
    """One message of the history, with the envelope facts the console needs."""

    seq: int
    id: MessageId
    ts: AwareDatetime
    thread: ThreadId = DEFAULT_THREAD_ID
    mission: MissionId | None = None
    author: ChatAuthor
    text: str
    kind: ChatKind
    round: int
    mentions: tuple[ChatMember, ...] = ()
    to: tuple[ChatMember, ...] = ()
    both: BothMode | None = None
    attachments: tuple[str, ...] = ()
    sealed: bool = False
    """A blind answer; hidden by the console until its round is in ``revealed``."""
    waiting_for: tuple[ChatMember, ...] = ()
    """Receivers that were busy when it was sent and have not been sent it yet."""
    report: ChatReportInfo | None = None


class ChatProgressView(FrozenModel):
    seq: int
    ts: AwareDatetime
    thread: ThreadId = DEFAULT_THREAD_ID
    round: int
    author: ChatMember
    text: str


class ChatHistory(FrozenModel):
    """``GET /api/v1/chat``: the chat as a projection of the log after ``after`` (CHT-09)."""

    thread: ThreadId = DEFAULT_THREAD_ID
    after: int
    last_seq: int
    """Sequence number of the last chat event in the answer (or ``after`` if there is none)."""
    messages: tuple[ChatMessageView, ...] = ()
    progress: tuple[ChatProgressView, ...] = ()
    revealed: tuple[int, ...] = ()
    """Rounds whose blind answers became public after ``after``."""
    more: bool = False
    """The limit cut the answer short; ask again with ``after=last_seq``."""


# ---------------------------------------------------------------------------- brain host


class DeliveryPackage(FrozenModel):
    """What goes to one brain next: the messages it has not seen, as text (CHT-02).

    The brain host sends ``text`` and, once the transport confirms it, hands the package back
    to :meth:`ChatCommands.confirm_delivery`; only then does the cursor move.
    """

    member: ChatMember
    thread: ThreadId = DEFAULT_THREAD_ID
    round: Annotated[int, Field(ge=0)]
    """The round the brain answers with this package."""
    upto_seq: Annotated[int, Field(ge=1)]
    """The last message in the package."""
    messages: tuple[MessageId, ...]
    text: Text
    uncertain: bool = False
    """The package may have reached the brain before; ``text`` says so at its head."""
    interjection: bool = False
    """The package joins the turn the brain is already in (CHT-08)."""


class BrainTurnOutput(FrozenModel):
    """What the brain host hands back when a brain finishes a turn (CHT-06).

    ``progress`` holds ``<progress>`` contents the host already cut out; ``notes`` is the text
    the brain wrote between tool calls and ``final_text`` its answer. The kernel cuts the
    complete ``<progress>`` tags out of both (:func:`~orchestra.kernel.chat.split_progress`):
    each becomes a progress event, the notes one folded message and the answer one message.
    Progress that arrived while streaming is written one by one with
    :meth:`ChatCommands.write_progress` and does not belong here again.
    """

    member: ChatMember
    thread: ThreadId = DEFAULT_THREAD_ID
    session: NonEmptyStr
    """The brain's session id in its harness."""
    round: Annotated[int, Field(ge=0)]
    progress: tuple[str, ...] = ()
    notes: str = ""
    final_text: str

    @model_validator(mode="after")
    def _brain(self) -> Self:
        if not self.member.is_brain:
            raise ValueError("only a brain hands back a turn")
        return self
