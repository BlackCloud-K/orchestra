"""Seams between the Console V2 work packages (architecture 13, T-127). Owned by W0.

Every package writes events through :class:`orchestra.kernel.ports.EventSink` with
:func:`orchestra.schemas.payloads.typed_draft` and reads :attr:`EventSink.state`; nobody keeps a
second copy of the console state. The pure rules (what is legal, busy, visible, who the parent
is, what a restart writes) are in :mod:`orchestra.kernel.reducers.console`. A package that needs
another package's part before it lands uses the fakes in ``tests/console_support.py``.

==========  ================================  ==========================================
package     provides                          uses
==========  ================================  ==========================================
W1          :class:`DeliveryBuilder`          schemas only
W2          :class:`ConsoleBodies`,           EventSink
            :class:`ConsoleCommands`,
            :class:`ConsoleQueries`
W3          :class:`SessionHost`              W1, W2 bodies, :class:`MemberDriverFactory`,
                                              :class:`ApprovalBroker`
W4a-c       :class:`MemberDriverFactory`      ``drivers/member.py``
W5          :data:`ParentResolver` wiring     ``reducers.console.parent_for``
W6          :class:`ConsoleParts` assembly    all of the above
W7          :class:`ApprovalBroker`           EventSink, W2 bodies
==========  ================================  ==========================================
"""

from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from orchestra.drivers.base import Driver, SessionSpec
from orchestra.drivers.member import MemberApproval
from orchestra.drivers.preauth import DelegateGrant
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalMode,
    ApprovalOutcome,
    ApprovalPrompt,
    ApprovalRef,
    ApprovalView,
    AskParent,
    ConsoleSettings,
    ConversationBody,
    ConversationId,
    ConversationPatch,
    ConversationSummary,
    ConversationView,
    DeliveryPackage,
    MemberBody,
    MemberId,
    MemberPatch,
    MemberView,
    MessageBody,
    MessageId,
    PostResult,
    ProjectBody,
    ProjectId,
    ProjectView,
    PublicMessage,
    ReleaseReason,
    SteerResult,
    StoredConversation,
    StoredMessage,
    StoredPartial,
    StoredProject,
    TitleResult,
    TurnId,
    UploadId,
)
from orchestra.schemas.personal import AskSource

# ---------------------------------------------------------------------------- W1


class DeliveryBuilder(Protocol):
    """W1 ``kernel/console/delivery.py::build_delivery`` (13.4). Pure.

    Inputs come from the state of the generation just bound (``ConsoleMember``): ``cursor``,
    ``unconfirmed_upto``, ``beyond``, ``beyond_unconfirmed``; ``bound_seq`` is
    ``reducers.console.delivery_bound`` (the opener of the member's next waiting round, ``None``
    for none; a future round opened while this one runs moves it down).

    1. In range: the public messages with ``cursor < seq < bound_seq``, minus ``beyond``.
    2. ``extra``: this round's public messages (``round == round_number``) of other authors
       with ``seq >= bound_seq``, minus ``beyond`` (an earlier recipient that answered after
       the next round opened). They go into the text in seq order; ``upto_seq`` stays below
       ``bound_seq``, the kernel remembers them in ``beyond`` once confirmed.
    3. Stop before the first sealed message of another author (``upto_seq`` below it); a
       revealed answer keeps its seq and is in range again on the next package.
    4. ``omitted``: over ``max_chars`` (the newest are kept). ``resent``: messages with
       ``seq <= unconfirmed_upto`` or in ``beyond_unconfirmed`` (an unconfirmed earlier send).
    Quotes render as locators; a quoted text is copied only if it is neither in this package
    nor at or below ``cursor`` nor in ``beyond``. ``None``: nothing new to send."""

    def __call__(
        self,
        member: MemberId,
        generation: int,
        cursor: int,
        round_number: int,
        messages: Sequence[PublicMessage],
        *,
        bound_seq: int | None,
        max_chars: int,
        unconfirmed_upto: int = 0,
        beyond: Collection[MessageId] = (),
        beyond_unconfirmed: Collection[MessageId] = (),
        names: Mapping[str, str] | None = None,
    ) -> DeliveryPackage | None: ...


# ---------------------------------------------------------------------------- W2


class ConsoleBodies(Protocol):
    """W2: the private store under ``<personal state dir>/console/`` (formats in
    ``schemas/console.py``). Writes are atomic and happen before the event naming them."""

    def write_project(self, project: ProjectId, body: StoredProject) -> None: ...
    def read_project(self, project: ProjectId) -> StoredProject | None: ...
    def write_conversation(
        self, conversation: ConversationId, body: StoredConversation
    ) -> None: ...
    def read_conversation(self, conversation: ConversationId) -> StoredConversation | None: ...
    def write_message(self, message: MessageId, body: StoredMessage) -> None: ...
    def read_message(self, message: MessageId) -> StoredMessage | None: ...
    def write_partial(self, turn: TurnId, body: StoredPartial) -> None: ...
    def read_partial(self, turn: TurnId) -> StoredPartial | None: ...
    def write_package(self, turn: TurnId, package: DeliveryPackage) -> None:
        """Before ``console.turn_dispatched``: what exactly may have been sent."""
        ...

    def read_package(self, turn: TurnId) -> DeliveryPackage | None: ...
    def write_approval(self, approval: ApprovalRef, prompt: ApprovalPrompt) -> None: ...
    def read_approval(self, approval: ApprovalRef) -> ApprovalPrompt | None: ...
    def save_upload(self, name: str, data: bytes) -> UploadId: ...
    def upload_path(self, upload: UploadId) -> Path | None:
        """The stored file, for the session host to hand to the driver (W3 resolves)."""
        ...


class ConsoleCommands(Protocol):
    """W2: what the page changes. Each method writes at most one event (ADR-04) after the
    private body; a rule violation raises ``InvalidEventError`` (W6 maps ``duplicate``,
    ``conflict``, ``illegal_transition`` and ``stale_state`` to 409, ``unknown_object`` to 404).
    ``post`` does not deliver: W6 hands the result to :meth:`SessionHost.deliver`."""

    async def save_project(self, body: ProjectBody) -> ProjectView: ...
    async def create_conversation(self, body: ConversationBody) -> ConversationSummary: ...
    async def patch_conversation(
        self, conversation: ConversationId, patch: ConversationPatch
    ) -> ConversationSummary: ...
    async def add_member(self, conversation: ConversationId, body: MemberBody) -> MemberView: ...
    async def patch_member(self, member: MemberId, patch: MemberPatch) -> MemberView: ...
    async def remove_member(self, member: MemberId) -> None:
        """T-179: one ``console.member_removed``, refused while the member is busy; then its
        process is closed in the background. The member stays for the history."""
        ...

    async def post(self, conversation: ConversationId, body: MessageBody) -> PostResult:
        """A repeated ``client_key`` returns the first result with ``duplicate`` set. A message
        to a single member that is answering (not blind, not stopping) is written with
        ``joins_turn``; its ``steer`` field is filled by :meth:`SessionHost.steer`."""
        ...

    async def stop(self, turn: TurnId) -> None: ...
    async def resend_history(self, member: MemberId) -> None: ...
    async def set_approval_mode(
        self, conversation: ConversationId | None, mode: ApprovalMode | None
    ) -> None:
        """T-158: one ``console.approval_mode_set``. ``conversation=None`` sets the global
        default (``mode`` required); otherwise ``None`` makes the conversation follow it.
        Takes effect from the member's next turn; a running turn is not touched."""
        ...


class ConsoleQueries(Protocol):
    """W2: what the page reads. Never starts a session or calls a driver (PCH-07)."""

    def projects(self) -> tuple[ProjectView, ...]: ...
    def conversations(self) -> tuple[ConversationSummary, ...]: ...
    def conversation(self, conversation: ConversationId, after_seq: int = 0) -> ConversationView:
        """Sealed answers: empty text, no length, no partial text, no steps. ``after_seq``:
        ``reducers.console.changed_messages`` / ``changed_turns`` decide what is included. A
        revealed answer keeps its id and seq and comes back with ``revealed_seq``; its length
        is taken from the stored body (the events never carried it), and the round's turns
        are touched by the reveal so their steps and partials are read again."""
        ...

    def approvals(self) -> tuple[ApprovalView, ...]: ...

    def settings(self) -> ConsoleSettings:
        """T-158: the global default approval mode."""
        ...


# ---------------------------------------------------------------------------- W3


class SessionHost(Protocol):
    """W3: the member sessions. Order of one delivery (13.1, review item 2):

    1. open or resume the member's session -> ``console.session_bound`` (generation known;
       a native session already bound to another member is refused: open a new one);
    2. build the package from the state *of that generation* (``DeliveryBuilder`` inputs),
       store it (bodies); every ``joins_turn`` message of the member's earlier turn must have
       its ``console.interjected`` first (the reducer refuses the dispatch otherwise);
    3. ``console.turn_dispatched``; 4. ``driver.send``; a raise -> ``turn_ended`` send_failed;
    5. ``drivers.member.delivery_of`` on each event until it decides: ``accepted`` ->
       ``turn_started``; ``refused`` -> ``turn_ended`` failed (``resume_failed``: the next
       delivery binds a new generation and builds again from 0, never in the same call,
       PCH-07; else ``send_failed``); ``unknown`` or the stream ending first -> ``turn_ended``
       interrupted/failed with ``delivery_unknown`` or ``rate_limited`` (marked possibly seen);
    6. throttled checkpoint (``write_partial``) then ``turn_progress``; 7. answer body then
       ``turn_ended``. A blind round leaves ``chars``/``steps`` out until revealed. After every
       ``turn_ended`` the host writes ``reducers.console.rounds_to_reveal`` (one event each).
    """

    async def deliver(self, member: MemberId, round_number: int) -> TurnId | None:
        """Start the member's turn for ``round_number``; ``None`` when it must wait (busy,
        no live slot, an earlier recipient of an ordered round has not ended)."""
        ...

    async def steer(self, turn: TurnId, message: MessageId) -> SteerResult:
        """Writes ``console.interjected``. ``True`` from the driver counts as ``injected`` only
        when the vendor's profile says ``confirmed``; an exception is ``unknown``. ``queued``
        (``False``, or the turn ended before attempting, or a later round is already waiting:
        ``delivery_bound`` below the message) opens a new single round the member answers
        next; ``deliver`` picks it up through ``pending_rounds``. A repeat reads
        ``ConsoleMessage.steer`` instead of steering again."""
        ...

    async def stop(self, turn: TurnId) -> None:
        """Closes the turn's open approvals (cancelled), asks the driver, and ends the turn as
        ``unconfirmed`` after ``stop_confirm_seconds`` without an end."""
        ...

    async def release(self, member: MemberId, reason: ReleaseReason) -> None: ...
    async def recover(self) -> None:
        """At start: write ``reducers.console.restart_payloads`` (approvals cancelled, turns
        interrupted, unrecorded interjections marked unknown, completed blind rounds revealed,
        processes released); no driver call."""
        ...

    async def close(self) -> None: ...


# ---------------------------------------------------------------------------- W4


@dataclass(frozen=True, slots=True)
class MemberLaunch:
    """What W3 asks W4 for: the member's driver and session spec. The environment is the
    delegate's cleaned one without ``ORCHESTRA_DELEGATED``; one ``orchestra`` MCP server."""

    vendor: Vendor
    member: MemberId
    cwd: Path
    model: str | None
    effort: str | None
    approval: MemberApproval
    mode: ApprovalMode = "auto"
    """The conversation's effective approval mode for this process (T-158); the host restarts
    the process before the next turn when it changes."""
    grant: DelegateGrant | None = None
    """What the member may do without asking, built by the composition root from ``mode``
    (:func:`orchestra.drivers.preauth.member_grant`); ``None``: the user's own settings only."""


@dataclass(frozen=True, slots=True)
class MemberSession:
    driver: Driver
    spec: SessionSpec


class MemberDriverFactory(Protocol):
    """W4a-c, one per vendor. Raises with reason and hint when the vendor's direct mode is not
    usable (gate P-C); W3 then ends the turn as ``open_failed``."""

    def __call__(self, launch: MemberLaunch) -> MemberSession: ...


# ---------------------------------------------------------------------------- W5

ParentResolver = Callable[[AskSource], AskParent | None]
"""W5 injects ``lambda source: reducers.console.parent_for(sink.state, source)`` into the ask
service and puts the result into ``AskAccepted.parent``; the reducer refuses any other value."""


# ---------------------------------------------------------------------------- W7


class ApprovalClosedError(Exception):
    """``resolve`` on an approval that already has its answer (W6: 409)."""


class ApprovalBroker(Protocol):
    """W7. Binds every question to conversation, member, generation and turn; the answer is
    the option id. Expiry (``approval_minutes``), a closed turn, a restart and any error are
    the refusal. Waiting never blocks other members or conversations."""

    async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str:
        """Store the prompt, write ``approval_opened``, wait for the one answer."""
        ...

    async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome:
        """The user's answer. Raises :class:`ApprovalClosedError` if already closed (also for
        an answer to an older turn's approval), ``KeyError``-like 404 for an unknown one."""
        ...

    async def cancel_turn(self, turn: TurnId) -> None:
        """Close the turn's open approvals as cancelled (before ``turn_ended``)."""
        ...


# ---------------------------------------------------------------------------- T-168


class ConsoleTitles(Protocol):
    """Naming a conversation with a model (``kernel/console/titles.py``)."""

    async def suggest(self, conversation: ConversationId) -> TitleResult:
        """Name it now and write the title; raises ``TitleError`` with the status to answer."""
        ...

    async def auto(self, conversation: ConversationId) -> None:
        """The automatic title after the first message; never raises."""
        ...


# ---------------------------------------------------------------------------- W6


@dataclass(frozen=True, slots=True)
class ConsoleParts:
    """W6 assembles the personal service's console from these. Until W3, W4 and W7 land it
    wires the fakes of ``tests/console_support.py``; the real wiring and its acceptance are
    W6's (and W11's for the end-to-end run)."""

    commands: ConsoleCommands
    queries: ConsoleQueries
    bodies: ConsoleBodies
    host: SessionHost
    broker: ApprovalBroker
    resolve_parent: ParentResolver
    titles: ConsoleTitles | None = None
    """T-168: ``None`` when no model can name a conversation (the route answers 503)."""
