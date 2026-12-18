"""The group chat's kernel side (architecture.md 3.12; CHT-02..CHT-09).

What lives here, in the order a message travels:

* :func:`resolve_recipients`: the deterministic rule that decides who answers (CHT-03);
* :class:`ChatCommands`: the commands (user message, progress, a brain's turn, delivery
  confirmation) and the two queries the brain host (WP4.6) needs, :meth:`ChatCommands.next_delivery`
  and :meth:`ChatCommands.take_interjections`;
* :func:`split_progress`: cuts the ``<progress>`` tags out of a brain's output (CHT-06);
* :class:`ChatReporter`: a kernel listener that turns task and approval events into system
  reports in the chat and in ``.orchestra/reports/chat-reports.md`` (CHT-07).

Every command writes one event (ADR-04). The brain's turn is handed back as several commands in a
row (progress, notes, answer, and for a blind round the reveal), each writing its own event;
until the answer is written the turn is not finished, so a crash in between leaves the brain
"still answering" and never half-reveals a blind round (:meth:`ChatCommands.recover` completes a
reveal that a crash left out). A hand-back after such a crash skips the progress and notes the
round already has. The chat history is the log (CHT-09); the texts are read from it, the kernel
state holds only rounds, cursors and counters.

A message the user adds to Claude's round while the answer is being handed back is never lost:
the reducer refuses an answer while the round holds a message the brain was not sent, and
:meth:`ChatCommands.hand_back` then returns the package to send first.
"""

import asyncio
import logging
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from orchestra.kernel.commands import CommandError, Commands, NotFoundError
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.commander import write_text_atomic
from orchestra.kernel.identity import actor_thread, hosted_brain_thread, thread_mission
from orchestra.kernel.morning_report import morning_report
from orchestra.kernel.reducers import InvalidEventError, RejectCode
from orchestra.kernel.reducers.chat import (
    STEERABLE_MEMBERS,
    brain_vendor,
    hosted_seats,
    member_of_vendor,
)
from orchestra.kernel.reducers.state import ChatRound, ChatState, KernelState
from orchestra.schemas.chat import (
    CHAT_ENTRY,
    DEFAULT_HISTORY,
    BrainTurnOutput,
    ChatHistory,
    ChatMessageBody,
    ChatMessageView,
    ChatProgressView,
    ChatSent,
    ChatThreadBody,
    ChatThreadView,
    DeliveryPackage,
)
from orchestra.schemas.config import ChatConfig
from orchestra.schemas.events import (
    Actor,
    BrainActor,
    Event,
    EventDraft,
    EventType,
    KernelActor,
    UserActor,
)
from orchestra.schemas.payloads import (
    DEFAULT_THREAD_ID,
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BothMode,
    BrainTurnStopped,
    ChatAuthor,
    ChatDelivered,
    ChatKind,
    ChatMember,
    ChatMessage,
    ChatProgress,
    ChatReportInfo,
    ChatRevealed,
    ChatThreadCreated,
    ChatThreadHidden,
    ChatThreadRenamed,
    ConsentChannel,
    IntegrationMerged,
    MainlineMerged,
    MainlineMergeFailed,
    MissionCompleted,
    SeatTransferProposal,
    TaskFailed,
    TaskVerified,
    ThreadId,
    UnattendedEnded,
    parse_payload,
    typed_draft,
)

log = logging.getLogger(__name__)

REPORTS_FILE = Path("reports") / "chat-reports.md"
"""Where system reports are also written, under ``.orchestra/`` (CHT-07)."""

_RETRIES = 4
_RETRY_CODES = frozenset({RejectCode.CONFLICT, RejectCode.DUPLICATE, RejectCode.OUT_OF_ORDER})
_LABELS = {
    ChatAuthor.USER: "用户",
    ChatAuthor.CLAUDE: "Claude",
    ChatAuthor.GEMINI: "Gemini",
    ChatAuthor.CODEX: "Codex",
    ChatAuthor.SYSTEM: "系统",
}
CONTEXT_MESSAGES = 20
CONTEXT_CHARS = 8000
CONTEXT_MESSAGE_CHARS = 2000
CONTEXT_ROUNDS = 12
"""What :meth:`ChatCommands.recent_context` carries into a new session: at most this many
messages, from the last rounds, within this many characters (one message cut at its limit)."""


def _hidden(state: KernelState, message: ChatMessage) -> bool:
    """A blind answer that has not been made public yet."""
    if not message.sealed:
        return False
    found = state.chat.thread(message.thread).rounds.get(message.round)
    return found is None or not found.revealed


_UNCERTAIN_NOTICE = "[注意: 这一包可能已经送达过, 其中你已经处理过的内容请忽略.]"
_RESEND_LEAD = (
    "[系统事件 · 来自 Orchestra 内核] 内核重启时你正在回答第 {number} 轮, 这一轮被打断了. "
    "下面是这一轮发给你的消息; 请直接给出你的回答, 已经做完的工具调用不必重做."
)


class ChatError(CommandError):
    """A chat command could not be carried out; nothing (or nothing further) was written."""


def message_id(number: int) -> str:
    return f"C-{number:04d}"


# ---------------------------------------------------------------------------- <progress>

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_TICKS = re.compile(r"`+")
_PARAGRAPH_BREAK = re.compile(r"\n[ \t]*\r?\n")
_TAG = re.compile(r"</?progress>")
_BLANK_RUN = re.compile(r"\n{3,}")


def _inline_spans(text: str, start: int, end: int, spans: list[tuple[int, int]]) -> None:
    """Add the inline code spans of ``text[start:end]``; a span ends in the same paragraph."""
    breaks = [start]
    for found in _PARAGRAPH_BREAK.finditer(text, start, end):
        breaks.extend((found.start(), found.end()))
    breaks.append(end)
    for lo, hi in zip(breaks[0::2], breaks[1::2], strict=True):
        runs = [(m.start(), m.end()) for m in _TICKS.finditer(text, lo, hi)]
        index = 0
        while index < len(runs):
            width = runs[index][1] - runs[index][0]
            closer = next(
                (j for j in range(index + 1, len(runs)) if runs[j][1] - runs[j][0] == width), None
            )
            if closer is None:
                index += 1
                continue
            spans.append((runs[index][0], runs[closer][1]))
            index = closer + 1


def _code_spans(text: str) -> list[tuple[int, int]]:
    """Where ``text`` is Markdown code: fenced blocks (an unclosed one runs to the end) and
    inline spans of backticks."""
    spans: list[tuple[int, int]] = []
    prose_from = 0
    position = 0
    fence: tuple[str, int, int] | None = None  # character, length, start
    for line in text.splitlines(keepends=True):
        stop = position + len(line)
        found = _FENCE.match(line.rstrip("\r\n"))
        if fence is None:
            if found is not None and not (found.group(1)[0] == "`" and "`" in found.group(2)):
                _inline_spans(text, prose_from, position, spans)
                fence = (found.group(1)[0], len(found.group(1)), position)
        elif (
            found is not None
            and found.group(1)[0] == fence[0]
            and len(found.group(1)) >= fence[1]
            and not found.group(2).strip()
        ):
            spans.append((fence[2], stop))
            fence = None
            prose_from = stop
        position = stop
    if fence is not None:
        spans.append((fence[2], len(text)))
    else:
        _inline_spans(text, prose_from, len(text), spans)
    return spans


def split_progress(text: str) -> tuple[list[str], str]:
    """Cut the public progress out of a brain's output (CHT-06).

    Returns the contents of the complete ``<progress>...</progress>`` tags, in order, and the
    rest of the text (the working notes) without them. A tag counts only outside Markdown code:
    neither a fenced block nor an inline span. An opening tag that is never closed stays in the
    rest as plain text, and so does a closing tag with no opening. When an opening tag is
    followed by another before it is closed, the later one pairs with the closing tag.
    """
    code = _code_spans(text)
    progress: list[str] = []
    removed: list[tuple[int, int]] = []
    opened: re.Match[str] | None = None
    for tag in _TAG.finditer(text):
        if any(lo <= tag.start() < hi for lo, hi in code):
            continue
        if tag.group() == "<progress>":
            opened = tag
        elif opened is not None:
            content = text[opened.end() : tag.start()].strip()
            if content:
                progress.append(content)
            removed.append((opened.start(), tag.end()))
            opened = None
    kept: list[str] = []
    cursor = 0
    for lo, hi in removed:
        kept.append(text[cursor:lo])
        cursor = hi
    kept.append(text[cursor:])
    return progress, _BLANK_RUN.sub("\n\n", "".join(kept)).strip()


# ---------------------------------------------------------------------------- who answers


def resolve_recipients(
    state: KernelState,
    mentions: Iterable[ChatMember],
    both: BothMode | None,
    config: ChatConfig,
    *,
    thread: ThreadId = DEFAULT_THREAD_ID,
) -> tuple[ChatMember, ...]:
    """Who a user message is for (CHT-03, CHT-04); a pure rule, no classifier.

    1. the user asked for every brain to answer (the configured ones). A sequential round goes
       in the order the user named them (``mentions`` lists them), else in the configured order; a
       blind one in the configured order (T-075). The order is recorded in the message's ``to``;
    2. the brains the message mentions (in the order mentioned);
    3. the commander, when the seat of an active mission is held by a chat session in ``thread``;
    4. the configured default member.
    """
    asked = tuple(dict.fromkeys(m for m in mentions if m.is_brain))
    if both is not None:
        if both is BothMode.SEQUENTIAL and len(asked) >= 2:
            # The order named is the order of answering; a brain not named follows in the
            # configured order, so the round always asks every brain (any number of them).
            rest = tuple(m for m in config.sequential_order if m not in asked)
            return (*asked, *rest)
        return config.sequential_order
    if asked:
        return asked
    commanded = thread_mission(state, thread)
    seat = state.missions[commanded].seat if commanded is not None else None
    if seat is not None:
        commander = member_of_vendor(seat.holder.harness)
        if commander is not None:
            return (commander,)
    return (config.default_member,)


# ---------------------------------------------------------------------------- packages


def format_message(event: Event, payload: ChatMessage) -> str:
    """One message for a brain: where it came from, when, then the words as written."""
    lines = [f"[{_LABELS[payload.author]} · {event.ts:%H:%M}]", payload.text]
    if payload.attachments:
        lines.append("附件: " + ", ".join(payload.attachments))
    return "\n".join(lines)


def _chat_messages(events: Iterable[Event]) -> Iterable[tuple[Event, ChatMessage]]:
    for event in events:
        if event.type is EventType.CHAT_MESSAGE:
            payload = parse_payload(event.type, event.payload)
            if isinstance(payload, ChatMessage):
                yield event, payload


def _next_opener(
    chat: ChatState, member: ChatMember, after_round: int, thread: ThreadId = DEFAULT_THREAD_ID
) -> int | None:
    """Where the next round that asks ``member`` begins: a package ends before it."""
    return chat.next_opener(member, after_round, thread)


def _pending(
    chat: ChatState,
    member: ChatMember,
    messages: Iterable[tuple[Event, ChatMessage]],
    bound: int | None,
    *,
    after: int | None = None,
    thread: ThreadId = DEFAULT_THREAD_ID,
) -> list[tuple[Event, ChatMessage]]:
    """What ``member`` has not been sent: after its cursor (or ``after``), not its own, not
    working notes, visible to it. The list stops before the first message that is still hidden,
    so the cursor can never move past a message that becomes visible later (a blind answer)."""
    found: list[tuple[Event, ChatMessage]] = []
    rec = chat.thread(thread)
    cursor = rec.cursor(member) if after is None else after
    for event, payload in messages:
        if payload.thread != thread:
            continue
        if event.seq <= cursor:
            continue
        if bound is not None and event.seq >= bound:
            break
        if payload.author.value == member.value or payload.kind is ChatKind.NOTES:
            continue
        current = rec.rounds.get(payload.round)
        if payload.sealed and current is not None and not current.revealed:
            break
        found.append((event, payload))
    return found


def _package(
    member: ChatMember,
    current: ChatRound,
    found: list[tuple[Event, ChatMessage]],
    *,
    uncertain: bool,
    interjection: bool,
    lead: str = "",
    thread: ThreadId = DEFAULT_THREAD_ID,
) -> DeliveryPackage | None:
    if not found:
        return None
    parts = [_UNCERTAIN_NOTICE] if uncertain else []
    parts.extend(filter(None, [lead, *(format_message(e, p) for e, p in found)]))
    return DeliveryPackage(
        member=member,
        thread=thread,
        round=current.number,
        upto_seq=found[-1][0].seq,
        messages=tuple(payload.id for _, payload in found),
        text="\n\n".join(parts),
        uncertain=uncertain,
        interjection=interjection,
    )


def _ready(current: ChatRound, member: ChatMember) -> bool:
    """A sequential round asks its members one after the other."""
    if current.both is not BothMode.SEQUENTIAL:
        return True
    before = current.receivers[: current.receivers.index(member)]
    return all(m in current.done for m in before)


def next_package(
    chat: ChatState,
    member: ChatMember,
    messages: Iterable[tuple[Event, ChatMessage]],
    *,
    uncertain: bool = False,
    thread: ThreadId = DEFAULT_THREAD_ID,
) -> DeliveryPackage | None:
    """The package that starts the oldest round ``member`` has not been sent, or ``None`` when
    the member is still answering (its next round queues), waits for its turn in a sequential
    round, or has nothing new. Pure."""
    rec = chat.thread(thread)
    if rec.busy_round(member) is not None:
        return None
    for number in sorted(rec.rounds):
        current = rec.rounds[number]
        if member not in current.receivers or member in current.delivered:
            continue
        if not _ready(current, member):
            return None
        found = _pending(
            chat, member, messages, _next_opener(chat, member, number, thread), thread=thread
        )
        if not any(event.seq == current.opener_seq for event, _ in found):
            return None
        return _package(
            member, current, found, uncertain=uncertain, interjection=False, thread=thread
        )
    return None


def interjection_package(
    chat: ChatState,
    member: ChatMember,
    messages: Iterable[tuple[Event, ChatMessage]],
    *,
    uncertain: bool = False,
    thread: ThreadId = DEFAULT_THREAD_ID,
) -> DeliveryPackage | None:
    """What the user added while ``member`` answers, to be steered into that turn (CHT-08);
    ``None`` unless the member is answering and a user message joined its round. Pure."""
    rec = chat.thread(thread)
    current = rec.busy_round(member)
    if current is None:
        return None
    found = _pending(
        chat, member, messages, _next_opener(chat, member, current.number, thread), thread=thread
    )
    joined = any(
        payload.author is ChatAuthor.USER
        and payload.round == current.number
        and event.seq != current.opener_seq
        for event, payload in found
    )
    if not joined:
        return None
    return _package(member, current, found, uncertain=uncertain, interjection=True, thread=thread)


def resend_package(
    chat: ChatState,
    member: ChatMember,
    messages: Iterable[tuple[Event, ChatMessage]],
    *,
    thread: ThreadId = DEFAULT_THREAD_ID,
) -> DeliveryPackage | None:
    """The round ``member`` was answering when the kernel went down, sent again (CHT-02)."""
    rec = chat.thread(thread)
    current = rec.busy_round(member)
    if current is None:
        return None
    found = _pending(
        chat,
        member,
        messages,
        _next_opener(chat, member, current.number, thread),
        after=current.opener_seq - 1,
        thread=thread,
    )
    lead = _RESEND_LEAD.format(number=current.number)
    return _package(
        member, current, found, uncertain=True, interjection=False, lead=lead, thread=thread
    )


# ---------------------------------------------------------------------------- history


def project_history(
    events: Iterable[Event],
    chat: ChatState,
    *,
    after: int,
    limit: int = DEFAULT_HISTORY,
    thread: ThreadId = DEFAULT_THREAD_ID,
) -> ChatHistory:
    """The chat as the log tells it, from ``after`` on (CHT-09, CHT-11)."""
    messages: list[ChatMessageView] = []
    progress: list[ChatProgressView] = []
    revealed: list[int] = []
    last = after
    more = False
    count = 0
    for event in events:
        if event.type not in _CHAT_TYPES:
            continue
        payload = parse_payload(event.type, event.payload)
        if getattr(payload, "thread", DEFAULT_THREAD_ID) != thread:
            continue
        if count >= limit:
            more = True
            break
        count += 1
        last = event.seq
        match payload:
            case ChatMessage():
                waiting = tuple(m for m in payload.queued_for if chat.cursor(m, thread) < event.seq)
                messages.append(
                    ChatMessageView(
                        seq=event.seq,
                        id=payload.id,
                        ts=event.ts,
                        thread=payload.thread,
                        mission=event.mission,
                        author=payload.author,
                        text=payload.text,
                        kind=payload.kind,
                        round=payload.round,
                        mentions=payload.mentions,
                        to=payload.to,
                        both=payload.both,
                        attachments=payload.attachments,
                        sealed=payload.sealed,
                        waiting_for=waiting,
                        report=payload.report,
                    )
                )
            case ChatProgress():
                progress.append(
                    ChatProgressView(
                        seq=event.seq,
                        ts=event.ts,
                        thread=payload.thread,
                        round=payload.round,
                        author=payload.author,
                        text=payload.text,
                    )
                )
            case ChatRevealed():
                revealed.append(payload.round)
            case _:
                pass
    return ChatHistory(
        thread=thread,
        after=after,
        last_seq=last,
        messages=tuple(messages),
        progress=tuple(progress),
        revealed=tuple(revealed),
        more=more,
    )


_CHAT_TYPES = frozenset(
    {
        EventType.CHAT_MESSAGE,
        EventType.CHAT_PROGRESS,
        EventType.CHAT_REVEALED,
    }
)


# ---------------------------------------------------------------------------- commands


@dataclass(frozen=True, slots=True)
class HandBack:
    """What became of a turn handed back with :meth:`ChatCommands.hand_back`."""

    written: tuple[Event, ...]
    follow: DeliveryPackage | None = None
    """The user added to the round meanwhile: the progress and notes were written, the answer
    was not. Send this package as a turn of its own, still in the round, and hand back again."""


class ChatCommands:
    """The group chat's commands and queries on a kernel (one chat per project).

    ``config`` is the chat section of ``config.yaml``; the brain host calls
    :meth:`next_delivery` / :meth:`take_interjections` to learn what to send, sends it, and
    confirms with :meth:`confirm_delivery`; it hands a finished turn back with
    :meth:`submit_turn` (and streamed progress with :meth:`write_progress`).
    """

    def __init__(self, commands: Commands, config: ChatConfig | None = None) -> None:
        self._commands = commands
        self._kernel: Kernel = commands.kernel
        self._config = config or ChatConfig()
        self._turns = asyncio.Lock()

    @property
    def kernel(self) -> Kernel:
        return self._kernel

    # ------------------------------------------------------------------ writing

    async def _write(
        self, command: str, build: Callable[[KernelState], EventDraft | None]
    ) -> Event | None:
        """Write the draft ``build`` makes from the state at the time of writing. If the chat
        moved on meanwhile (another message took the id, a brain finished) the draft is made
        again; ``build`` returns ``None`` when there is nothing left to write."""
        for attempt in range(_RETRIES):
            draft = build(self._kernel.state)
            if draft is None:
                return None
            if attempt == _RETRIES - 1:
                return await self._commands.execute(command, draft)
            try:
                return await self._kernel.emit(draft)
            except InvalidEventError as exc:
                if exc.code not in _RETRY_CODES:
                    return await self._commands.execute(command, draft)
        raise AssertionError("unreachable")  # pragma: no cover

    def list_threads(self) -> tuple[ChatThreadView, ...]:
        """The conversations that were not deleted, in creation order."""
        state = self._kernel.state
        seats = hosted_seats(state)
        views: list[ChatThreadView] = []
        for t in state.chat.threads.values():
            if t.hidden:
                continue
            here = [(m, member) for m, thread, member in seats if thread == t.id]
            views.append(
                ChatThreadView(
                    id=t.id,
                    title=t.title,
                    last_round=t.last_round,
                    commanding=tuple(m for m, _ in here),
                    seat_member=here[0][1] if here else None,
                )
            )
        return tuple(views)

    def thread_view(self, thread: ThreadId) -> ChatThreadView:
        for view in self.list_threads():
            if view.id == thread:
                return view
        raise NotFoundError(
            f"chat thread '{thread}' does not exist or was deleted",
            "GET /api/v1/chat/threads lists the conversations",
        )

    async def rename_thread(
        self, thread: ThreadId, title: str, *, actor: Actor | None = None
    ) -> Event:
        """Give a conversation another title (the user's own, or the cheap model's)."""
        self._require_thread(thread)
        draft = typed_draft(
            ChatThreadRenamed(thread=thread, title=title.strip()),
            actor=actor or UserActor(entry=CHAT_ENTRY),
        )
        return await self._commands.execute("chat.thread_rename", draft)

    async def record_turn_stopped(
        self, thread: ThreadId, members: tuple[ChatMember, ...], *, actor: Actor | None = None
    ) -> Event:
        """Write that the user stopped the turns of ``members`` in ``thread`` (T-050)."""
        self._require_thread(thread)
        draft = typed_draft(
            BrainTurnStopped(thread=thread, members=members),
            actor=actor or UserActor(entry=CHAT_ENTRY),
        )
        return await self._commands.execute("chat.turn_stop", draft)

    async def hide_thread(self, thread: ThreadId, *, actor: Actor | None = None) -> Event:
        """Delete a conversation: it is hidden, its messages stay in the log."""
        self._require_thread(thread)
        draft = typed_draft(
            ChatThreadHidden(thread=thread), actor=actor or UserActor(entry=CHAT_ENTRY)
        )
        return await self._commands.execute("chat.thread_hide", draft)

    def _require_thread(self, thread: ThreadId) -> None:
        if thread not in self._kernel.state.chat.threads:
            raise NotFoundError(
                f"chat thread '{thread}' does not exist",
                "GET /api/v1/chat/threads lists the conversations",
            )

    async def create_thread(
        self, body: ChatThreadBody | None = None, *, actor: Actor | None = None
    ) -> tuple[Event, ChatThreadView]:
        """Create a new conversation thread in the group chat (CHT-11)."""
        chosen_actor = actor or UserActor(entry=CHAT_ENTRY)

        def build(state: KernelState) -> EventDraft:
            highest = 1
            for tid in state.chat.threads:
                if tid.startswith("thread-") and tid[7:].isdigit():
                    highest = max(highest, int(tid[7:]))
            num = highest + 1
            thread_id = f"thread-{num}"
            title = (body.title.strip() if body and body.title else "") or f"对话 {num}"
            return typed_draft(
                ChatThreadCreated(thread=thread_id, title=title),
                actor=chosen_actor,
            )

        event = await self._write("chat.thread_create", build)
        assert event is not None  # noqa: S101 - build never returns None
        payload = ChatThreadCreated.model_validate(event.payload)
        return event, ChatThreadView(id=payload.thread, title=payload.title, last_round=0)

    async def send_user_message(self, body: ChatMessageBody) -> ChatSent:
        """The user says something to the group."""
        thread = body.thread

        def build(state: KernelState) -> EventDraft:
            to = resolve_recipients(state, body.mentions, body.both, self._config, thread=thread)
            chat = state.chat
            rec = chat.thread(thread)
            busy = tuple(m for m in to if rec.busy_round(m) is not None)
            current = rec.busy_round(to[0]) if len(to) == 1 else None
            if (
                body.both is None
                and to[0] in STEERABLE_MEMBERS
                and current is not None
                and current.both is not BothMode.BLIND
            ):
                number, queued = current.number, ()
            else:
                number, queued = rec.last_round + 1, busy
            return typed_draft(
                ChatMessage(
                    id=message_id(chat.messages + 1),
                    thread=thread,
                    author=ChatAuthor.USER,
                    text=body.text,
                    mentions=body.mentions,
                    both=body.both,
                    attachments=body.attachments,
                    round=number,
                    queued_for=queued,
                    to=to,
                ),
                actor=UserActor(entry=CHAT_ENTRY),
                mission=thread_mission(state, thread),
            )

        event = await self._write("chat.send", build)
        assert event is not None  # noqa: S101 - build never returns None
        payload = ChatMessage.model_validate(event.payload)
        opened = self._kernel.state.chat.thread(thread).rounds[payload.round].opener_seq
        return ChatSent(
            seq=event.seq,
            id=event.id,
            message=payload.id,
            thread=thread,
            round=payload.round,
            to=payload.to,
            queued_for=payload.queued_for,
            interjection=opened != event.seq,
        )

    def _brain_draft(
        self,
        state: KernelState,
        *,
        member: ChatMember,
        session: str,
        round_: int,
        text: str,
        kind: ChatKind,
        thread: ThreadId = DEFAULT_THREAD_ID,
    ) -> EventDraft:
        current = state.chat.thread(thread).rounds.get(round_)
        blind = current is not None and current.both is BothMode.BLIND and not current.revealed
        return typed_draft(
            ChatMessage(
                id=message_id(state.chat.messages + 1),
                thread=thread,
                author=ChatAuthor(member.value),
                text=text,
                round=round_,
                kind=kind,
                sealed=blind and kind is ChatKind.MESSAGE,
            ),
            actor=BrainActor(vendor=brain_vendor(member), session=session),
            mission=thread_mission(state, thread),
        )

    async def write_progress(
        self,
        member: ChatMember,
        session: str,
        round_: int,
        text: str,
        *,
        thread: ThreadId = DEFAULT_THREAD_ID,
    ) -> Event:
        """One ``<progress>`` content that reached the host while the brain was streaming."""
        stripped = text.strip()
        if not stripped:
            raise ChatError(
                "invalid_request",
                "the progress text is empty",
                "Hand over the text between <progress> and </progress>",
            )
        draft = typed_draft(
            ChatProgress(round=round_, author=member, text=stripped, thread=thread),
            actor=BrainActor(vendor=brain_vendor(member), session=session),
            mission=thread_mission(self._kernel.state, thread),
        )
        return await self._commands.execute("chat.progress", draft)

    async def submit_turn(self, output: BrainTurnOutput) -> tuple[Event, ...]:
        """A brain finished its turn: write its progress, its notes (folded) and its answer.

        Every part is its own command and event; the answer comes last and completes the
        round for that brain. In a blind round the answer is sealed, and when it is the second
        one the round is revealed right after (CHT-04). Raises :class:`ChatError` when the user
        added to the round meanwhile (use :meth:`hand_back` to get that package instead).
        """
        result = await self.hand_back(output)
        if result.follow is not None:
            raise ChatError(
                "conflict",
                f"the user added to round {output.round} while {output.member} answered it; "
                "its progress and notes were written, the answer was not",
                "Send the brain the package take_interjections() gives, then hand back again",
            )
        return result.written

    async def hand_back(self, output: BrainTurnOutput) -> HandBack:
        """Hand back a finished turn (see :meth:`submit_turn`), unless the user added to the
        round a message the brain was not sent (CHT-08): then the progress and notes are
        written, the answer is not, and the result carries the package to send next. Progress
        and notes the round already has from this brain (a hand-back that a crash cut short)
        are not written again."""
        async with self._turns:
            member, session, number, thread = (
                output.member,
                output.session,
                output.round,
                output.thread,
            )
            if number > 0:
                current = self._kernel.state.chat.thread(thread).rounds.get(number)
                if current is None or not current.busy(member):
                    raise ChatError(
                        "conflict",
                        f"{member} is not answering round {number}: it does not exist, was "
                        f"not sent to {member} yet, or was answered already",
                        "Confirm the delivery of the round first (confirm_delivery), and "
                        "hand a turn back once",
                    )
            notes_progress, notes = split_progress(output.notes)
            final_progress, answer = split_progress(output.final_text)
            if not answer:
                raise ChatError(
                    "invalid_request",
                    "the turn has no answer once the <progress> tags are taken out",
                    "Hand back the brain's final answer as text outside <progress> tags",
                )
            had_progress, had_notes = await self._written_in_round(member, number, thread=thread)
            texts = [*(p.strip() for p in output.progress), *notes_progress, *final_progress]
            written: list[Event] = []
            for text in filter(None, texts):
                if text in had_progress:
                    continue
                written.append(
                    await self.write_progress(member, session, number, text, thread=thread)
                )
            if notes and notes not in had_notes:
                folded = await self._write_brain(
                    member, session, number, notes, notes=True, thread=thread
                )
                written.extend([folded] if folded is not None else [])
            event = await self._write_brain(
                member, session, number, answer, notes=False, thread=thread
            )
            if event is None:
                state, messages = await self._messages_after(
                    self._kernel.state.chat.cursor(member, thread), thread=thread
                )
                follow = interjection_package(state.chat, member, messages, thread=thread)
                if follow is None:  # pragma: no cover - the reducer and the package agree
                    raise ChatError(
                        "conflict",
                        f"round {number} holds a message {member} was not sent, and no package "
                        "can carry it",
                        "Restart the kernel; report this as a bug",
                    )
                return HandBack(tuple(written), follow)
            written.append(event)
            written.extend(await self._reveal_complete(thread=thread))
            return HandBack(tuple(written))

    async def _write_brain(
        self,
        member: ChatMember,
        session: str,
        number: int,
        text: str,
        *,
        notes: bool,
        thread: ThreadId = DEFAULT_THREAD_ID,
    ) -> Event | None:
        """Write the brain's notes or answer; ``None`` (nothing written) for an answer while the
        round holds a message the brain was not sent."""
        kind = ChatKind.NOTES if notes else ChatKind.MESSAGE

        def build(state: KernelState) -> EventDraft | None:
            current = state.chat.thread(thread).rounds.get(number)
            if (
                not notes
                and current is not None
                and state.chat.unsent_interjection(member, current, thread)
            ):
                return None
            return self._brain_draft(
                state,
                member=member,
                session=session,
                round_=number,
                text=text,
                kind=kind,
                thread=thread,
            )

        return await self._write("chat.turn", build)

    async def _written_in_round(
        self, member: ChatMember, number: int, *, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> tuple[frozenset[str], frozenset[str]]:
        """The progress texts and notes ``member`` already wrote in round ``number``."""
        current = self._kernel.state.chat.thread(thread).rounds.get(number)
        if number == 0 or current is None:
            return frozenset(), frozenset()
        after = current.opener_seq

        def read() -> tuple[frozenset[str], frozenset[str]]:
            progress: set[str] = set()
            notes: set[str] = set()
            for event in self._kernel.events(after):
                payload = parse_payload(event.type, event.payload)
                if getattr(payload, "thread", DEFAULT_THREAD_ID) != thread:
                    continue
                if isinstance(payload, ChatProgress):
                    if payload.author is member and payload.round == number:
                        progress.add(payload.text)
                elif (
                    isinstance(payload, ChatMessage)
                    and payload.kind is ChatKind.NOTES
                    and payload.author.value == member.value
                    and payload.round == number
                ):
                    notes.add(payload.text)
            return frozenset(progress), frozenset(notes)

        return await asyncio.to_thread(read)

    async def close_round(
        self,
        member: ChatMember,
        number: int,
        text: str,
        *,
        thread: ThreadId = DEFAULT_THREAD_ID,
    ) -> tuple[Event, ...]:
        """The kernel closes ``member``'s part of round ``number`` with ``text`` as a placeholder
        answer."""
        async with self._turns:

            def build(state: KernelState) -> EventDraft | None:
                current = state.chat.thread(thread).rounds.get(number)
                if current is None or member not in current.receivers or member in current.done:
                    return None
                blind = current.both is BothMode.BLIND and not current.revealed
                return typed_draft(
                    ChatMessage(
                        id=message_id(state.chat.messages + 1),
                        thread=thread,
                        author=ChatAuthor(member.value),
                        text=text,
                        round=number,
                        sealed=blind,
                    ),
                    actor=KernelActor(),
                    mission=thread_mission(state, thread),
                )

            event = await self._write("chat.close", build)
            if event is None:
                return ()
            return (event, *await self._reveal_complete(thread=thread))

    async def _reveal_complete(self, *, thread: ThreadId | None = None) -> list[Event]:
        """Reveal every blind round whose answers are all in (CHT-04)."""
        revealed: list[Event] = []
        threads = (
            [self._kernel.state.chat.thread(thread)]
            if thread is not None
            else list(self._kernel.state.chat.threads.values())
        )
        for rec in threads:
            for number, current in sorted(rec.rounds.items()):
                if (
                    current.both is BothMode.BLIND
                    and not current.revealed
                    and set(current.done) == set(current.receivers)
                ):
                    event = await self._commands.execute(
                        "chat.reveal",
                        typed_draft(ChatRevealed(round=number, thread=rec.id), actor=KernelActor()),
                    )
                    revealed.append(event)
        return revealed

    async def recover(self) -> list[Event]:
        """Finish what a crash left half done: reveal blind rounds whose answers are in."""
        async with self._turns:
            return await self._reveal_complete()

    async def confirm_delivery(self, package: DeliveryPackage) -> Event:
        """The transport confirmed ``package`` reached its brain: move the cursor (CHT-02)."""
        draft = typed_draft(
            ChatDelivered(
                member=package.member,
                upto_seq=package.upto_seq,
                uncertain=package.uncertain,
                thread=package.thread,
            ),
            actor=KernelActor(),
        )
        return await self._commands.execute("chat.delivered", draft)

    async def post_report(
        self,
        info: ChatReportInfo,
        text: str,
        *,
        mission: str | None = None,
        thread: ThreadId = DEFAULT_THREAD_ID,
    ) -> Event | None:
        """Write a system report (CHT-07); ``None`` if its source event was reported before."""

        def build(state: KernelState) -> EventDraft | None:
            if info.source_seq is not None and info.source_seq in state.chat.reported:
                return None
            return typed_draft(
                ChatMessage(
                    id=message_id(state.chat.messages + 1),
                    thread=thread,
                    author=ChatAuthor.SYSTEM,
                    text=text,
                    round=0,
                    kind=ChatKind.REPORT,
                    report=info,
                ),
                actor=KernelActor(),
                mission=mission,
            )

        return await self._write("chat.report", build)

    # ------------------------------------------------------------------ reading

    async def _messages_after(
        self, cursor: int, *, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> tuple[KernelState, list[tuple[Event, ChatMessage]]]:
        state = self._kernel.state

        def read() -> list[tuple[Event, ChatMessage]]:
            events = self._kernel.events(cursor)
            return [
                (e, p)
                for e, p in _chat_messages(e for e in events if e.seq <= state.seq)
                if p.thread == thread
            ]

        return state, await asyncio.to_thread(read)

    async def next_delivery(
        self,
        member: ChatMember,
        *,
        uncertain: bool = False,
        thread: ThreadId = DEFAULT_THREAD_ID,
    ) -> DeliveryPackage | None:
        """What to send ``member`` to start its next round in ``thread``, or ``None``."""
        if not member.is_brain:
            raise ChatError(
                "invalid_request",
                "only the chat brains are sent messages",
                "Ask for the delivery of 'claude', 'gemini' or 'codex'",
            )
        async with self._turns:
            await self._reveal_complete(thread=thread)
            state, messages = await self._messages_after(
                self._kernel.state.chat.cursor(member, thread), thread=thread
            )
            return next_package(state.chat, member, messages, uncertain=uncertain, thread=thread)

    async def recent_context(
        self, *, thread: ThreadId = DEFAULT_THREAD_ID, before_seq: int | None = None
    ) -> str:
        """The latest of the conversation, for a session that starts without its memory (T-070):
        the user's messages and the brains' answers (not working notes or system reports),
        at most :data:`CONTEXT_MESSAGES` of them and :data:`CONTEXT_CHARS` characters, the
        newest kept. ``before_seq`` leaves out what the turn about to be sent carries itself.
        Empty when there is nothing to carry over."""
        state = self._kernel.state
        rounds = sorted(state.chat.thread(thread).rounds.values(), key=lambda r: r.number)
        if not rounds:
            return ""
        start = rounds[-CONTEXT_ROUNDS:][0].opener_seq - 1

        def read() -> list[tuple[Event, ChatMessage]]:
            events = (
                e
                for e in self._kernel.events(start)
                if e.seq <= state.seq and (before_seq is None or e.seq < before_seq)
            )
            return [
                (e, p)
                for e, p in _chat_messages(events)
                if p.thread == thread and p.kind is ChatKind.MESSAGE and not _hidden(state, p)
            ]

        found = (await asyncio.to_thread(read))[-CONTEXT_MESSAGES:]
        lines: list[str] = []
        used = 0
        for event, original in reversed(found):
            payload = original
            if len(payload.text) > CONTEXT_MESSAGE_CHARS:
                cut = payload.text[:CONTEXT_MESSAGE_CHARS] + " …(后面省略)"
                payload = payload.model_copy(update={"text": cut})
            text = format_message(event, payload)
            if lines and used + len(text) > CONTEXT_CHARS:
                break
            lines.append(text)
            used += len(text)
        if not lines:
            return ""
        return (
            "[此前的对话, 最近 "
            + f"{len(lines)} 条, 供你接着做]\n\n"
            + "\n\n".join(reversed(lines))
        )

    async def resend(
        self, member: ChatMember, *, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> DeliveryPackage | None:
        """The round ``member`` is answering in ``thread``, sent again after a restart."""
        async with self._turns:
            current = self._kernel.state.chat.busy_round(member, thread)
            if current is None:
                return None
            state, messages = await self._messages_after(current.opener_seq - 1, thread=thread)
            return resend_package(state.chat, member, messages, thread=thread)

    def unsent_interjection(
        self, member: ChatMember, *, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> bool:
        """The round ``member`` is answering holds an unsent user message (CHT-08)."""
        chat = self._kernel.state.chat
        current = chat.busy_round(member, thread)
        return current is not None and chat.unsent_interjection(member, current, thread)

    async def take_interjections(
        self,
        member: ChatMember,
        *,
        uncertain: bool = False,
        thread: ThreadId = DEFAULT_THREAD_ID,
    ) -> DeliveryPackage | None:
        """What the user added while ``member`` answers in ``thread`` (CHT-08), or ``None``."""
        if member not in STEERABLE_MEMBERS:
            return None
        async with self._turns:
            state, messages = await self._messages_after(
                self._kernel.state.chat.cursor(member, thread), thread=thread
            )
            return interjection_package(
                state.chat, member, messages, uncertain=uncertain, thread=thread
            )

    async def history(
        self,
        after: int = 0,
        limit: int = DEFAULT_HISTORY,
        *,
        thread: ThreadId = DEFAULT_THREAD_ID,
    ) -> ChatHistory:
        """The chat of ``thread`` from ``after`` on, projected from the log (CHT-09, CHT-11)."""
        state = self._kernel.state

        def read() -> ChatHistory:
            events = (e for e in self._kernel.events(after) if e.seq <= state.seq)
            return project_history(events, state.chat, after=after, limit=limit, thread=thread)

        return await asyncio.to_thread(read)


# ---------------------------------------------------------------------------- system reports

_REPORTED = frozenset(
    {
        EventType.TASK_VERIFIED,
        EventType.TASK_FAILED,
        EventType.INTEGRATION_MERGED,
        EventType.MAINLINE_MERGED,
        EventType.MAINLINE_MERGE_FAILED,
        EventType.APPROVAL_REQUESTED,
        EventType.APPROVAL_RESOLVED,
        EventType.MISSION_COMPLETED,
        EventType.UNATTENDED_ENDED,
    }
)


def describe_source(event: Event, state: KernelState) -> tuple[ChatReportInfo, str] | None:
    """The report an event calls for, and its text; ``None`` if it calls for none."""

    def named(task: str) -> str:
        record = state.tasks.get(task)
        return f"工单 {task}「{record.spec.title}」" if record is not None else f"工单 {task}"

    payload = parse_payload(event.type, event.payload)

    found: tuple[str, str, str | None] | None = None
    match payload:
        case TaskVerified(task=task):
            record = state.tasks.get(task)
            audit = None if record is None else record.delivery
            note = (
                f" (已丢弃范围外的未跟踪文件: {', '.join(audit.discarded)})"
                if audit is not None and audit.discarded
                else ""
            )
            found = ("verified", f"{named(task)}已通过验证{note}", task)
        case TaskFailed(task=task, reason=reason):
            found = ("failed", f"{named(task)}失败: {reason}", task)
        case IntegrationMerged(task=task, commit=commit):
            found = ("merged", f"{named(task)}已合入集成分支 ({commit[:8]})", task)
        case MainlineMerged(mission=mission, mainline=mainline, commit=commit):
            what = f"{mission} 的集成分支已合入主线 {mainline} ({commit[:8]})"
            found = ("merged", what, None)
        case MainlineMergeFailed(mission=mission, reason=reason):
            found = ("failed", f"合并 {mission} 到主线没有完成, 主线保持原样: {reason}", None)
        case MissionCompleted(closed_approvals=closed) if closed:
            listed = ", ".join(closed)
            found = ("rejected", f"审批 {listed} 已搁置: 任务 {event.mission} 已结束", None)
        case ApprovalRequested(approval=approval, question=question, task=task):
            found = ("pending", f"需要你审批 {approval}: {question}", task)
        case ApprovalResolved() as resolved:
            described = _describe_approval_resolved(state, resolved)
            found = (*described, None) if described is not None else None
        case UnattendedEnded() as ended:
            run = state.unattended
            if run is not None and run.approval == ended.approval:
                found = ("ended", morning_report(run, ended, state), None)
        case _:
            pass
    if found is None:
        return None
    status, summary, source_task = found
    report = ChatReportInfo(
        source_type=event.type.value,
        source_seq=event.seq,
        task=source_task,
        status=status,
        summary=summary,
    )
    return report, summary


def _describe_approval_resolved(state: KernelState, p: ApprovalResolved) -> tuple[str, str] | None:
    found = state.approvals.get(p.approval)
    if found is None:
        return None
    if found.kind is ApprovalKind.MISSION_PROPOSAL:
        title = found.proposed_mission.title if found.proposed_mission else p.approval
        if p.approved:
            return "approved", f"任务提议 {p.approval} ({title}) 已批准"
        reason = (p.consent.answer or "").strip() or "未填写理由"
        return "rejected", f"任务提议 {p.approval} ({title}) 已拒绝: {reason}"
    if found.kind is ApprovalKind.REPO_INIT:
        if p.approved:
            return "approved", f"仓库初始化审批 {p.approval} 已批准, 已完成初始化并提交"
        reason = (p.consent.answer or "").strip() or "未填写理由"
        return "rejected", f"仓库初始化审批 {p.approval} 已拒绝: {reason}"
    # Any other approval: the card that was announced as waiting gets its final state (T-069).
    how = CONSENT_LABELS.get(p.consent.channel, "")
    verdict = "已批准" if p.approved else "已拒绝"
    suffix = f"({how})" if how else ""
    status = "approved" if p.approved else "rejected"
    return status, f"审批 {p.approval} {verdict}{suffix}: {found.question}"


CONSENT_LABELS = {
    ConsentChannel.CONSOLE: "点卡片",
    ConsentChannel.NATIVE: "原生会话中同意",
    ConsentChannel.CHAT: "对话中同意",
}
"""How the user answered, for the chat report that ends an approval (T-069)."""


def report_line(event: Event, payload: ChatMessage) -> str:
    """One line of ``chat-reports.md``: time, type, task, summary, and the message id."""
    assert payload.report is not None  # noqa: S101 - a report message always has it
    summary = " ".join(payload.report.summary.split())
    task = payload.report.task or "-"
    stamp = event.ts.isoformat(timespec="seconds")
    return f"- {stamp} | {payload.report.source_type} | {task} | {summary} | [{payload.id}]"


def report_thread(event: Event, state: KernelState) -> ThreadId:
    """The conversation a system report of ``event`` goes to (T-062): that of the session holding
    the mission's command seat; failing that, for a night-plan card, the one of the brain that
    asked, and for the morning report, the one that proposed the plan. A conversation that no
    longer exists (deleted) or is unknown gives the default one."""
    found: ThreadId | None = None
    if event.type is EventType.APPROVAL_RESOLVED:
        asked = state.approvals.get(str(event.payload.get("approval")))
        if asked is not None and asked.proposer is not None:
            found = actor_thread(state, asked.proposer)
    if found is None and event.mission is not None and event.mission in state.missions:
        seat = state.missions[event.mission].seat
        if seat is not None:
            found = hosted_brain_thread(state, seat.holder)
    if found is None and event.type is EventType.APPROVAL_REQUESTED:
        found = actor_thread(state, event.actor)
    if found is None and event.type is EventType.UNATTENDED_ENDED:
        run = state.unattended
        found = None if run is None else run.thread
    record = None if found is None else state.chat.threads.get(found)
    if (
        found is None
        or (record is None and found != DEFAULT_THREAD_ID)
        or (record is not None and record.hidden)
    ):
        return DEFAULT_THREAD_ID
    return found


_CAUGHT_UP_APPROVALS = frozenset(
    {ApprovalKind.MISSION_PROPOSAL, ApprovalKind.REPO_INIT, ApprovalKind.SEAT_TRANSFER}
)
"""The approvals whose end was reported before T-069: a crash between their end and the report
is still made good on restart."""


def _is_announced_live_only(event: Event, state: KernelState) -> bool:
    if event.type is not EventType.APPROVAL_RESOLVED:
        return False
    found = state.approvals.get(str(event.payload.get("approval")))
    return found is None or found.kind not in _CAUGHT_UP_APPROVALS


class ChatReporter:
    """Kernel listener: writes a system report for the events that call for one (CHT-07).

    The report is a command of its own, written after the source event is committed (ADR-04);
    the line in ``.orchestra/reports/chat-reports.md`` follows the report's commit. The
    reducer accepts one report per source event, so a restart never reports an event twice;
    :meth:`catch_up` writes what a crash between the two commits left out.
    """

    def __init__(self, chat: ChatCommands) -> None:
        self._chat = chat
        self._path = chat.kernel.paths.events.parent / REPORTS_FILE

    @property
    def path(self) -> Path:
        return self._path

    async def on_event(self, event: Event, state: KernelState) -> None:
        if event.type is EventType.CHAT_MESSAGE:
            payload = parse_payload(event.type, event.payload)
            if isinstance(payload, ChatMessage) and payload.kind is ChatKind.REPORT:
                await asyncio.to_thread(self._append, event, payload)
        elif event.type in _REPORTED:
            await self._report(event, state)

    async def _report(self, event: Event, state: KernelState) -> bool:
        if event.seq in state.chat.reported:
            return False
        if event.type is EventType.APPROVAL_RESOLVED:
            resolved = ApprovalResolved.model_validate(event.payload)
            found = state.approvals.get(resolved.approval)
            if found is not None and found.kind is ApprovalKind.SEAT_TRANSFER:
                return await self._report_seat_transfer(event, resolved, found.seat_transfer)
        described = describe_source(event, state)
        if described is None:
            return False
        info, text = described
        target_thread = report_thread(event, state)
        written = await self._chat.post_report(
            info, text, mission=event.mission, thread=target_thread
        )
        return written is not None

    async def _report_seat_transfer(
        self, event: Event, resolved: ApprovalResolved, transfer: object
    ) -> bool:
        if not isinstance(transfer, SeatTransferProposal):
            return False
        if not resolved.approved:
            reason = (resolved.consent.answer or "").strip() or "未填写理由"
            text = (
                f"任务 {transfer.mission} 的指挥权转移申请 ({resolved.approval}) 已拒绝: {reason}"
            )
            info = ChatReportInfo(
                source_type=event.type.value,
                source_seq=event.seq,
                task=None,
                status="rejected",
                summary=text,
            )
            written = await self._chat.post_report(
                info, text, mission=transfer.mission, thread=transfer.to_thread
            )
            return written is not None

        text_from = (
            f"任务 {transfer.mission} 的指挥权已从「{transfer.from_thread_title}」"
            f"转移到「{transfer.to_thread_title}」"
        )
        text_to = (
            f"任务 {transfer.mission} 的指挥权已从「{transfer.from_thread_title}」"
            f"转移到「{transfer.to_thread_title}」(当前对话已接管指挥权)"
        )
        info_from = ChatReportInfo(
            source_type=event.type.value,
            source_seq=event.seq,
            task=None,
            status="transferred",
            summary=text_from,
        )
        info_to = ChatReportInfo(
            source_type=event.type.value,
            source_seq=None,
            task=None,
            status="transferred",
            summary=text_to,
        )
        w1 = await self._chat.post_report(
            info_from, text_from, mission=transfer.mission, thread=transfer.from_thread
        )
        w2 = await self._chat.post_report(
            info_to, text_to, mission=transfer.mission, thread=transfer.to_thread
        )
        return w1 is not None or w2 is not None

    async def catch_up(self, events: Iterable[Event]) -> int:
        """Report the source events that came after the latest one already reported (a crash
        can fall between a source event and its report); return how many were written. With
        no report yet there is no horizon, and nothing is reported retroactively. The end of an
        approval of any other kind is never caught up (T-070): it is announced as it happens,
        and one that ended before such announcements existed must not appear after a restart."""
        state = self._chat.kernel.state
        horizon = max(state.chat.reported, default=None)
        if horizon is None:
            return 0
        written = 0
        for event in events:
            if event.seq <= horizon or event.type not in _REPORTED:
                continue
            if _is_announced_live_only(event, state):
                continue
            if await self._report(event, state):
                written += 1
        return written

    def _append(self, event: Event, payload: ChatMessage) -> None:
        line = report_line(event, payload)
        existing = self._path.read_text(encoding="utf-8") if self._path.is_file() else ""
        if f"[{payload.id}]" in existing:
            return
        write_text_atomic(self._path, existing + line + "\n")

    def sync(self, events: Iterable[Event]) -> int:
        """Add the report lines a crash after the commit left out; return how many. Blocking."""
        added = 0
        for event, payload in _chat_messages(events):
            if payload.kind is ChatKind.REPORT:
                before = self._path.read_text(encoding="utf-8") if self._path.is_file() else ""
                self._append(event, payload)
                if self._path.read_text(encoding="utf-8") != before:
                    added += 1
        return added
