"""Contract of the personal Console V2 (architecture 13, PCH, T-127).

Identifiers, request bodies, the delivery package, the approval binding and the response models
the page reads. Event payloads are in :mod:`orchestra.schemas.payloads` (``Console*``); they
carry ids, enums, counts, times and native session ids only, never a text, a title, a path or an
approval detail (13.4). W0 owns this module: other work packages report a needed change instead
of editing it.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, StringConstraints, model_validator

from orchestra.schemas.common import FrozenModel, NonEmptyStr, Vendor

# ---------------------------------------------------------------------------- identifiers

ProjectId = Annotated[str, StringConstraints(pattern=r"^P-\d{4,}$")]
"""A local directory the user registered, e.g. ``P-0001``."""

ConversationId = Annotated[str, StringConstraints(pattern=r"^C-\d{4,}$")]
"""A conversation, e.g. ``C-0001``."""

MemberId = Annotated[str, StringConstraints(pattern=r"^C-\d{4,}\.m\d+$")]
"""A member of one conversation, e.g. ``C-0001.m1``; also ``SessionSpec.task`` of its session."""

TurnId = Annotated[str, StringConstraints(pattern=r"^C-\d{4,}\.t\d+$")]
"""One answer of one member, e.g. ``C-0001.t7``."""

MessageId = Annotated[str, StringConstraints(pattern=r"^C-\d{4,}\.n\d+$")]
"""A message (the user's, or a member's answer), e.g. ``C-0001.n12``."""

ApprovalRef = Annotated[str, StringConstraints(pattern=r"^C-\d{4,}\.a\d+$")]
"""An approval question of a member, e.g. ``C-0001.a2``."""

UploadId = Annotated[str, StringConstraints(pattern=r"^U-[0-9a-f]{16}$")]
"""An attachment uploaded through ``POST /uploads``; the file stays in the private store."""

ClientKey = Annotated[str, StringConstraints(min_length=1, max_length=200)]
"""The page's idempotency key of one message: a repeat returns the first result."""

USER_AUTHOR = "user"
"""``author`` of a user message; any other author is a :data:`MemberId`."""

SERVICE_AUTHOR = "orchestra"
"""``author`` of a delegation notice (T-181): written by the service, not a member or the user."""

Author = Annotated[str, StringConstraints(pattern=r"^(user|orchestra|C-\d{4,}\.m\d+)$")]


def conversation_of(object_id: str) -> str:
    """The conversation part of a member, turn, message or approval id."""
    return object_id.split(".", 1)[0]


def child_id(conversation: str, kind: Literal["m", "t", "n", "a"], number: int) -> str:
    """The ``number``-th member, turn, message or approval id of ``conversation``."""
    return f"{conversation}.{kind}{number}"


def number_of(object_id: str) -> int:
    """The serial number of a member, turn, message or approval id."""
    return int(object_id.rsplit(".", 1)[1][1:])


# ---------------------------------------------------------------------------- enums


class RoundMode(StrEnum):
    """How the recipients of one user message answer (PCH-03)."""

    SINGLE = "single"
    ORDERED = "ordered"
    RANDOM = "random"
    """Shuffled once at acceptance; the recorded order is final (then it runs as ``ordered``)."""
    BLIND = "blind"
    """Every recipient answers without seeing the others; answers stay sealed until revealed."""


class TurnOutcome(StrEnum):
    """How a turn ended. Unrelated to ``kernel.personal_asks.TurnOutcome``: import qualified."""

    COMPLETED = "completed"
    FAILED = "failed"
    STOPPED = "stopped"
    UNCONFIRMED = "unconfirmed"
    """A stop was asked for and no end was observed in time; the session is not reused."""
    INTERRUPTED = "interrupted"
    """The service stopped while the turn ran (written at the next start); never re-sent."""


class TurnPhase(StrEnum):
    """Where a turn is. ``dispatched``: recorded before the send, not yet confirmed by the
    driver; ``started``: the driver confirmed it (the cursor moved); ``ended``."""

    DISPATCHED = "dispatched"
    STARTED = "started"
    ENDED = "ended"


class TurnEndReason(StrEnum):
    """Machine reason of ``console.turn_ended`` (the page words it; NFR-20)."""

    ANSWERED = "answered"
    RATE_LIMITED = "rate_limited"
    SEND_FAILED = "send_failed"
    """The input never reached the process (write failed); the cursor did not move."""
    RESUME_FAILED = "resume_failed"
    """The vendor could not continue the bound session; the next delivery opens a new one."""
    OPEN_FAILED = "open_failed"
    """No session could be opened or resumed; nothing was sent."""
    DELIVERY_UNKNOWN = "delivery_unknown"
    """Sent, but no confirmation before the end (crash, restart, lost stream): the model may
    have read it. Never re-sent by itself."""
    CRASHED = "crashed"
    STOPPED = "stopped"
    STOP_UNCONFIRMED = "stop_unconfirmed"
    RESTART = "restart"
    FAILED = "failed"


class SteerResult(StrEnum):
    """What an interjection into a running turn came to (PCH-06)."""

    INJECTED = "injected"
    QUEUED = "queued"
    """Certainly not accepted: the message opens a new single round for the member (written
    with the result), answered after its current turn like any other round."""
    UNKNOWN = "unknown"
    """The driver could not say: not re-sent, shown as "结果未确认"."""


ApprovalMode = Literal["manual", "auto"]
"""How a conversation's members are approved (T-158): ``manual`` asks the user item by item;
``auto`` lets the member do what the delegate pre-authorization allows (COOP-16) and still
refuses class 3. The factory default is :data:`DEFAULT_APPROVAL_MODE`."""

DEFAULT_APPROVAL_MODE: ApprovalMode = "auto"
"""The global default until the user saves another one."""


class ReleaseReason(StrEnum):
    """Why a member's process was closed (the native session id is kept)."""

    IDLE = "idle"
    PRESSURE = "pressure"
    """The live-session limit needed the slot."""
    UNCONFIRMED = "unconfirmed"
    """A stop was never confirmed: the process is recycled before the session takes a turn."""
    RESTART = "restart"
    SHUTDOWN = "shutdown"
    CRASHED = "crashed"
    REMOVED = "removed"
    """The user removed the member (T-179)."""


class ApprovalKind(StrEnum):
    COMMAND = "command"
    FILE = "file"
    MCP = "mcp"
    OTHER = "other"


class ApprovalOutcome(StrEnum):
    """How an approval question was closed; everything but ``allowed`` is a refusal (PCH-10)."""

    ALLOWED = "allowed"
    DENIED = "denied"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    """The turn ended, the service restarted or the session closed before an answer."""


class MemberStatus(StrEnum):
    IDLE = "idle"
    QUEUED = "queued"
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    STOPPING = "stopping"
    PAUSED = "paused"
    """The last turn hit a rate limit; ``resets_at`` says until when."""
    UNAVAILABLE = "unavailable"
    """The vendor's direct sessions are not usable here (PCH-15), or the session must be
    recycled first."""


class DelegationStatus(StrEnum):
    """A delegated ``ask`` as the page shows it (13.6, PCH-11)."""

    DISPATCHED = "dispatched"
    RUNNING = "running"
    DONE_UNCLAIMED = "done_unclaimed"
    """Ended; the asking member has not been handed the result (完成待取)."""
    HANDED_BACK = "handed_back"
    """The asking session was handed the result (已交回)."""
    CANCELLED = "cancelled"
    FAILED = "failed"


class Capability(StrEnum):
    """PCH-15: every vendor feature is one of these, never assumed."""

    AVAILABLE = "available"
    UNAVAILABLE = "unavailable"
    UNVERIFIED = "unverified"


# ---------------------------------------------------------------------------- request bodies


Excerpt = Annotated[str, StringConstraints(max_length=200)]


class Quote(FrozenModel):
    """A pointer into an earlier message (PCH-05); it locates, it does not copy."""

    message: MessageId
    author: Author
    round: Annotated[int, Field(ge=1)]
    start: Annotated[int, Field(ge=0)] | None = None
    """Paragraph range, both or neither; ``end`` is inclusive."""
    end: Annotated[int, Field(ge=0)] | None = None
    excerpt: Excerpt

    @model_validator(mode="after")
    def _range(self) -> Self:
        if (self.start is None) != (self.end is None):
            raise ValueError("give both start and end of the paragraph range, or neither")
        if self.start is not None and self.end is not None and self.end < self.start:
            raise ValueError("the paragraph range ends before it starts")
        return self


class MessageBody(FrozenModel):
    """``POST /conversations/{c}/messages``. Mentions in ``text`` are never parsed."""

    client_key: ClientKey
    text: NonEmptyStr
    recipients: Annotated[tuple[MemberId, ...], Field(min_length=1)]
    mode: RoundMode
    quotes: tuple[Quote, ...] = ()
    attachments: tuple[UploadId, ...] = ()

    @model_validator(mode="after")
    def _recipients(self) -> Self:
        if len(set(self.recipients)) != len(self.recipients):
            raise ValueError("a recipient is named twice")
        if self.mode is RoundMode.SINGLE and len(self.recipients) != 1:
            raise ValueError("mode single names exactly one recipient")
        if self.mode is not RoundMode.SINGLE and len(self.recipients) < 2:
            raise ValueError(f"mode {self.mode.value} names at least two recipients")
        return self


class ConsoleUpload(FrozenModel):
    """Reply of POST /console/uploads; the id goes in MessageBody.attachments."""

    id: UploadId
    name: str
    size: Annotated[int, Field(ge=0)]


class ProjectBody(FrozenModel):
    """``POST /projects``: register a local directory (the path stays in the private store)."""

    path: NonEmptyStr
    title: str | None = None


class FolderChoice(FrozenModel):
    """``POST /projects:browse``: the folder the user picked, ``None`` when the dialog was
    cancelled (not an error)."""

    path: str | None = None


class ConversationBody(FrozenModel):
    """``POST /conversations``; ``PATCH /conversations/{c}`` sends only what changes."""

    title: str | None = None
    project: ProjectId | None = None


class ApprovalModeBody(FrozenModel):
    """``PUT /conversations/{c}/approval``: ``None`` follows the global default."""

    mode: ApprovalMode | None = None


class ConsoleSettings(FrozenModel):
    """``GET`` and ``PUT /console/settings`` (T-158): what is true for the whole console."""

    approval_default: ApprovalMode = DEFAULT_APPROVAL_MODE
    """Used by every conversation that follows the global default."""


class SearchConversationHit(FrozenModel):
    """``GET /console/search``: a conversation whose title contains the query."""

    id: ConversationId
    title: str
    project: ProjectId | None = None


class SearchMessageHit(FrozenModel):
    """``GET /console/search``: a public message that contains the query. The snippet is
    ``before + match + after`` (whitespace folded); ``match`` is the text as written, so the
    page can highlight it without matching again."""

    conversation: ConversationId
    conversation_title: str
    message: MessageId
    seq: int
    round: int
    at: AwareDatetime | None = None
    author: Author
    author_label: str
    """``用户``, or the member's name (else its vendor)."""
    before: str
    match: str
    after: str


class SearchResult(FrozenModel):
    """``GET /console/search?q=&limit=``: at most ``limit`` hits per group, newest first.
    Sealed (unrevealed blind) answers and hidden conversations are never searched."""

    query: str
    conversations: tuple[SearchConversationHit, ...] = ()
    messages: tuple[SearchMessageHit, ...] = ()
    more_messages: bool = False
    """More matching messages exist beyond ``limit``."""


class ConversationPatch(FrozenModel):
    title: str | None = None
    project: ProjectId | Literal["none"] | None = None
    """``"none"`` moves the conversation out of its project; ``None`` leaves it."""
    hidden: bool | None = None


class TitleResult(FrozenModel):
    """``POST /conversations/{c}:suggest-title``: the title now stored, and the model key that
    made it."""

    title: str
    model: str


class MemberBody(FrozenModel):
    """``POST /conversations/{c}/members``, ``PATCH /members/{m}`` (next turn on)."""

    vendor: Vendor
    model: str | None = None
    effort: str | None = None
    name: str | None = None


class MemberPatch(FrozenModel):
    model: str | None = None
    effort: str | None = None
    name: str | None = None


class ResolveBody(FrozenModel):
    """``POST /approvals/{a}:resolve``."""

    option_id: NonEmptyStr


# ---------------------------------------------------------------------------- delivery


class PublicMessage(FrozenModel):
    """A message as the delivery function sees it (W1 input)."""

    seq: Annotated[int, Field(ge=1)]
    """Sequence number of the event that made it (message_posted or turn_ended)."""
    id: MessageId
    author: Author
    round: Annotated[int, Field(ge=1)]
    text: str
    quotes: tuple[Quote, ...] = ()
    attachments: tuple[UploadId, ...] = ()
    sealed: bool = False
    """A blind answer not yet revealed: the package stops before it."""
    audience: MemberId | None = None
    """A delegation notice (T-181) is for one member; the others' packages skip it."""


class DeliveryPackage(FrozenModel):
    """What one member is sent at the start of one turn (W1 output, 13.4)."""

    member: MemberId
    generation: Annotated[int, Field(ge=1)]
    round: Annotated[int, Field(ge=1)]
    upto_seq: Annotated[int, Field(ge=0)]
    """The cursor after this package is confirmed."""
    messages: tuple[MessageId, ...]
    text: str
    extra: tuple[MessageId, ...] = ()
    """Messages of this round above ``upto_seq`` (``seq >= bound_seq``) that are in the package
    anyway: an earlier recipient's answer that came after the member's next round opened. The
    cursor stays below that opener; these ids are remembered (``ConsoleMember.beyond``) so a
    later package does not send them twice."""
    omitted: tuple[MessageId, ...] = ()
    """Messages within the range left out for ``max_delivery_chars`` (the gap the page shows)."""
    resent: tuple[MessageId, ...] = ()
    """Messages within the range that an unconfirmed earlier send may already have delivered;
    the text says so instead of pretending they are new."""
    attachments: tuple[UploadId, ...] = ()
    """Attachments of the messages in the package; the session host resolves them to files."""


# ---------------------------------------------------------------------------- approvals


class ApprovalOption(FrozenModel):
    id: NonEmptyStr
    label: NonEmptyStr
    allow: bool


class ApprovalPrompt(FrozenModel):
    """What a driver asks the user (13.5). Kept in the private store, never in an event."""

    kind: ApprovalKind
    title: str
    detail: str
    options: Annotated[tuple[ApprovalOption, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _refusal(self) -> Self:
        if not any(not option.allow for option in self.options):
            raise ValueError("an approval always offers a refusal")
        if len({option.id for option in self.options}) != len(self.options):
            raise ValueError("an option id is used twice")
        return self

    @property
    def refusal(self) -> str:
        """The id of the first refusing option: what every failure path answers."""
        return next(option.id for option in self.options if not option.allow)


class ApprovalBinding(FrozenModel):
    """Who asks: never a bare session id (two members may share a vendor). The session host
    builds it from the member's active turn when the driver calls back; no active turn: the
    callback refuses without opening a question."""

    conversation: ConversationId
    member: MemberId
    generation: Annotated[int, Field(ge=1)]
    turn: TurnId


class AskParent(FrozenModel):
    """The member turn a delegated ``ask`` belongs to (13.6); resolved by the service at
    acceptance from the MCP session id, never taken from the request body."""

    member: MemberId
    turn: TurnId | None = None


# ---------------------------------------------------------------------------- views


class MemberView(FrozenModel):
    id: MemberId
    vendor: Vendor
    model: str | None = None
    effort: str | None = None
    name: str | None = None
    status: MemberStatus
    reason: str | None = None
    """Why ``paused`` or ``unavailable``, in words for the page."""
    resets_at: AwareDatetime | None = None
    generation: int = 0
    delegate: Capability = Capability.UNVERIFIED
    """Whether this member's ``ask`` can be attributed and read back (gate P-A/P-B)."""
    removed: bool = False
    """The user removed it (T-179): only its history remains."""


class NoticeItem(FrozenModel):
    """One request a delegation notice hands back (T-181)."""

    ask: Annotated[str, StringConstraints(pattern=r"^Q-\d+$")]
    target: Vendor
    status: str


class NoticeView(FrozenModel):
    """What the page shows of a delegation notice: who is handed what."""

    member: MemberId
    items: tuple[NoticeItem, ...]


class MessageView(FrozenModel):
    """A message. ``sealed``: ``text`` is empty and ``chars`` is ``None`` (no length leaks)."""

    id: MessageId
    seq: int
    author: Author
    round: int
    at: AwareDatetime | None = None
    """When it was written (user message posted / answer turn ended); ``None`` if unknown."""
    text: str
    chars: int | None
    quotes: tuple[Quote, ...] = ()
    attachments: tuple[UploadId, ...] = ()
    recipients: tuple[MemberId, ...] = ()
    """User messages: the recipients in their final answer order."""
    mode: RoundMode | None = None
    turn: TurnId | None = None
    """Member answers: the turn that produced it."""
    sealed: bool = False
    revealed_seq: int | None = None
    """When a sealed answer was revealed; ``after_seq`` reads return it again after that."""
    notice: NoticeView | None = None
    """Delegation notices (author ``orchestra``): the member and the requests handed back."""

    @model_validator(mode="after")
    def _sealed(self) -> Self:
        if self.sealed and (self.text or self.chars is not None or self.quotes):
            raise ValueError("a sealed message carries no text, length or quotes")
        return self


class TurnView(FrozenModel):
    turn: TurnId
    member: MemberId
    round: int
    phase: TurnPhase
    outcome: TurnOutcome | None = None
    reason_code: TurnEndReason | None = None
    resets_at: AwareDatetime | None = None
    stopping: bool = False
    partial_text: str | None = None
    """The checkpointed partial answer (PCH-12); ``None`` while sealed."""
    partial_offset: int | None = None
    """Characters already in ``partial_text``; stream frames below it are duplicates."""
    steps: int | None = None
    """``None`` while the turn is in a blind round that is not revealed."""
    omitted: tuple[MessageId, ...] = ()
    message: MessageId | None = None


class DelegationView(FrozenModel):
    ask_id: Annotated[str, StringConstraints(pattern=r"^Q-\d+$")]
    parent: AskParent
    target: Vendor
    status: DelegationStatus
    model: str | None = None
    effort: str | None = None
    accepted_seq: int | None = None
    """The ``seq`` of the ``ask.accepted`` event: delegations with the same value were started
    together (one call), never grouped by time (T-171)."""
    request_key: str | None = None
    accepted_at: AwareDatetime | None = None
    started_at: AwareDatetime | None = None
    finished_at: AwareDatetime | None = None
    delivered_at: AwareDatetime | None = None
    delivered_seq: int | None = None
    """The ``seq`` of the ``ask.delivered`` event that handed the result over: delegations
    with the same value came back together. ``None``: not delivered, or recorded before
    T-171 (read as one delivery each)."""
    continue_from: Annotated[str, StringConstraints(pattern=r"^Q-\d+$")] | None = None
    denied_count: int = 0
    denied: tuple[str, ...] = ()
    """Short names of the refused actions (at most 3), for the graph's caption."""
    reason: str | None = None


class ApprovalView(FrozenModel):
    approval: ApprovalRef
    binding: ApprovalBinding
    prompt: ApprovalPrompt
    opened_at: AwareDatetime
    expires_at: AwareDatetime


class ConversationSummary(FrozenModel):
    id: ConversationId
    title: str
    project: ProjectId | None = None
    hidden: bool = False
    busy: bool = False
    latest_seq: int = 0
    approval: ApprovalMode | None = None
    """The conversation's own setting; ``None`` follows the global default (T-158)."""
    approval_effective: ApprovalMode = DEFAULT_APPROVAL_MODE
    """What the next turn of its members runs with."""


class ProjectView(FrozenModel):
    id: ProjectId
    title: str
    path: str


class ConversationView(FrozenModel):
    """``GET /conversations/{c}?after_seq=``: full when ``after_seq`` is 0, else what changed
    after it (messages posted or revealed after it, turns touched after it)."""

    conversation: ConversationSummary
    project: ProjectView | None = None
    members: tuple[MemberView, ...] = ()
    messages: tuple[MessageView, ...] = ()
    turns: tuple[TurnView, ...] = ()
    delegations: tuple[DelegationView, ...] = ()
    approvals: tuple[ApprovalView, ...] = ()
    latest_seq: int = 0


class PostResult(FrozenModel):
    """Reply of ``POST /conversations/{c}/messages``."""

    message: MessageId
    round: int
    """For a ``queued`` interjection: the new round it opened (``console.interjected``)."""
    order: tuple[MemberId, ...]
    steer: SteerResult | None = None
    """Set when the message was an interjection into a running turn; a repeat of the
    ``client_key`` reads it back from ``ConsoleMessage.steer``."""
    duplicate: bool = False
    """The ``client_key`` was seen before; this is the first result again."""


class StreamFrame(FrozenModel):
    """One SSE frame of ``GET /conversations/{c}/stream`` (not stored, never sealed text)."""

    turn: TurnId
    offset: Annotated[int, Field(ge=0)]
    """Characters of the answer before ``text``; a client drops what it already has."""
    text: str
    seq: int
    """The latest event the server had applied; reconnect reads the view after it."""


# ---------------------------------------------------------------------------- private store
#
# Files under ``<personal state dir>/console/`` (W2 owns the store, these are its formats).
# Each is written atomically in UTF-8 before the event that refers to it.


class StoredMessage(FrozenModel):
    """``messages/<conversation>/<message>.json``: a user message or a member answer."""

    text: str
    quotes: tuple[Quote, ...] = ()
    attachments: tuple[UploadId, ...] = ()
    partial: bool = False
    """A member answer cut short (failed, stopped, interrupted): what was produced."""


class StoredConversation(FrozenModel):
    """``conversations/<conversation>.json``."""

    title: str
    cwd: str
    """The members' working directory: the project's path, or for a conversation without a
    project the ``chats/<conversation>`` folder under ``%LOCALAPPDATA%/Orchestra`` (outside
    the state dir)."""


class StoredProject(FrozenModel):
    """``projects/<project>.json``."""

    title: str
    path: str


class StoredPartial(FrozenModel):
    """``turns/<turn>.partial.json``: the checkpoint of a running answer (PCH-12), written
    before each ``console.turn_progress`` and kept until the answer message replaces it. A
    restart reads it into the interrupted turn's ``partial_text``."""

    text: str
    steps: int = 0


class ResolveResult(FrozenModel):
    """Reply of ``POST /approvals/{a}:resolve``. A closed approval answers 409 instead
    (``illegal_transition``: already answered, expired, cancelled or of an ended turn)."""

    approval: ApprovalRef
    outcome: ApprovalOutcome
