"""The kernel's host of the three chat brains (architecture.md 3.11; CHT-01, CHT-05, CHT-08, CHT-10,
CON-03, CON-06).

Claude, Gemini and Codex are resident sessions the kernel owns. :class:`BrainHost` runs one
background task per brain. Each task asks the group chat what to send next
(:meth:`~orchestra.kernel.chat.ChatCommands.next_delivery`), opens (or resumes) the harness
session on demand, sends the package as a turn, reads the driver's events and hands the output
back to the chat: ``<progress>`` tags as they stream in, working notes and the final answer when
the turn completes. Order matters (ADR-04): the delivery is confirmed once the driver reports the
turn started, the answer is written only when the turn is complete, and a session id is written to
the log before anything is sent on it.

Only the driver's events of the turn just sent count: an event left over from before it (the
CLI exiting while idle) is not that turn's outcome. When the user adds to Claude's round while
the answer is handed back, the chat refuses the answer and the host sends the addition as a turn
of its own, still in the round (CHT-08). A turn the kernel cut off by going down is sent again
on restart, the round's own words marked as possibly sent before (CHT-02).

Failures never retry by themselves. A driver error, a rate limit or a turn that goes quiet for
``timeouts.stall_minutes`` writes one system message to the chat saying why and what to do, and
the brain goes back to idle: a turn that already started is closed in the chat by the kernel
(with the answer an earlier turn of the round gave, or a stub), a package that never started is
held until the user writes to that brain again or changes the model. When the other brain of a
blind or sequential round waits, a package that cannot start is closed with a stub too, so the
round goes on (and a blind round is revealed).

A brain that holds a command seat as a chat session is also woken here, with the same rule as
``orchestra wait`` (:mod:`orchestra.kernel.brain_wake`); where the wakes stand is kept in the log
(``brain.wake_moved``), so a restart neither drops nor repeats one. When a new session replaces
one that cannot be resumed, the seats the old one held go to the new one with it, and the chat
is told.
"""

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol, runtime_checkable

from pydantic import JsonValue

from orchestra.drivers.agy.proc import PermissionHandler
from orchestra.drivers.base import (
    Driver,
    DriverEvent,
    ErrorEvent,
    ExecutionError,
    Progress,
    RateLimitError,
    Session,
    SessionSpec,
    TokenUsage,
    ToolStep,
    Turn,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)
from orchestra.drivers.codex.approvals import ApprovalHandler, ApprovalVerdict
from orchestra.drivers.process import RawLineCallback, RawStreamWriter
from orchestra.kernel.brain_drivers import MCP_SERVER_NAME
from orchestra.kernel.brain_version import UPDATED_NOTICE, instructions_version
from orchestra.kernel.brain_wake import WakeBatch, held_missions, plan_wake, wake_text
from orchestra.kernel.chat import ChatCommands, ChatError, split_progress
from orchestra.kernel.config import allowed_models
from orchestra.kernel.core import Kernel
from orchestra.kernel.identity import actor_thread, thread_mission
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.permissions import strip_shell
from orchestra.kernel.presence import presence_line
from orchestra.kernel.projectfiles import kind_of
from orchestra.kernel.reducers import InvalidEventError
from orchestra.kernel.reducers.chat import STEERABLE_MEMBERS, brain_vendor
from orchestra.kernel.reducers.state import ApprovalStatus, BrainRecord
from orchestra.kernel.tool_permissions import (
    STOPPED_MESSAGE,
    PermissionBroker,
    permission_notice,
    refusal_note,
)
from orchestra.kernel.usage import chat_usage_event
from orchestra.schemas.brains import BrainChanged, BrainChoice, BrainStatus, BrainsView, BrainView
from orchestra.schemas.chat import BrainTurnOutput, DeliveryPackage
from orchestra.schemas.common import MissionId, Vendor
from orchestra.schemas.config import BrainDefault, GlobalConfig
from orchestra.schemas.events import BrainActor, Event, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    DEFAULT_THREAD_ID,
    ApprovalKind,
    BrainConfigured,
    BrainSessionStarted,
    BrainWakeMoved,
    ChatMember,
    ChatMessage,
    ChatReportInfo,
    ThreadId,
    current_member_value,
    typed_draft,
)

log = logging.getLogger(__name__)

BRAINS = (ChatMember.CLAUDE, ChatMember.GEMINI, ChatMember.CODEX)
BRAIN_TASK = "T-0000"
"""The ``SessionSpec.task`` of a brain session: the driver interface wants a work-order id, a
brain has none, and no real work order is numbered 0."""
CONSOLE_ENTRY = "console"
DEFAULT_POLL_SECONDS = 2.0
"""How often an idle brain looks again for work that no event announced (a wake window that
elapses, a mission that went quiet)."""
STUB_ANSWER = "(这一轮没有给出文字回答。)"
CONTINUE_PROMPT = "上一轮你只读取了文件就结束了, 没有回复也没有调用工具, 请继续完成用户的请求。"
"""What a brain is told when its turn ended with no reply text and no Orchestra tool call."""
CONTINUE_PROGRESS = "自动继续: 上一轮没有给出回复"
FAILED_ANSWER = "(这一轮出错了, 没有回答; 原因见系统消息。)"
MAX_REFUSAL_FOLLOW_UPS = 2
"""Follow-ups in a row after refused calls, so a refuse-loop cannot run forever."""
STOPPED_MARK = "(已停止)"
"""Ends the answer of a turn the user stopped; what the brain had written stays above it."""

_NAMES = {ChatMember.CLAUDE: "Claude", ChatMember.GEMINI: "Gemini", ChatMember.CODEX: "Codex"}

INSTRUCTIONS = """\
You are {name}, one of the AI teammates ({members}) in the Orchestra group chat of this project, \
next to the user. Messages reach you as packages: the user's words, your teammates' answers, and \
system reports. Lines that start with "[系统事件" come from the Orchestra kernel, not from the \
user.

- Answer the user directly and briefly, in the language they write in.
- Tell the user what you are doing: wrap each short progress line in <progress>...</progress>. \
Text between tool calls stays a working note; your last message is your answer.
- You work like the same CLI used alone: read, search, browse, edit, run commands. Do small things \
yourself with no order (a few edits, a commit, merging into the integration branch). Big work, or \
work that can run in parallel, goes to executors as orders; say why that beats doing it yourself \
(they run at once in their own workspaces, the kernel checks and merges). Use task_dispatch_batch \
/ task_cancel_batch for several, omit task id (kernel allocates it), set routing (pin_vendor: \
claude|codex|agy, min_tier, max_tier) when needed or requested. Cautious (costly) models only when \
the user names one: routing.pin_model + confirm_cautious + cautious_reason (their words).
- Sensitive steps (git push, merging into the mainline, git reset --hard, deleting branches or \
recursively, writing outside the project) are put to the user by the kernel when you run them: \
just run them, do not ask first with approval_request. A refusal (its reason comes as your \
next message or a note in your turn) or "[用户: 不在" is no reason to stop: skip the step, carry \
on with work that does not depend on it, and list what is awaiting confirmation in your final \
report (user away: skip a push or mainline merge and report it). If told the user approved a \
step later, do it when it suits you. Never work around a refusal.
- Never touch .orchestra/ or the Orchestra state folder (%LOCALAPPDATA%\\Orchestra): the event log \
and tokens are there; use the orchestra tools.
- Plans, research notes and long briefs go in mission documents (mission_doc); cite one in an \
order's inputs.files as .orchestra/missions/<M>/docs/<name>. A tiny order (size S) may be done in \
a kernel-made workspace: dispatch with routing.self_run, edit there (absolute paths), then \
task_deliver; the kernel checks and merges it as for an executor. The kernel refuses self_run \
where it cannot confine you: dispatch to an executor.
- A mission is the result the user wants; only the user decides it is done. An order is what one \
executor finishes in one go. Never split a goal into missions: use more orders in parallel. What \
the user asks for here is an order of the current mission, unless they call it a separate matter \
("新建任务", "开一个任务", "单独开任务"): then call mission_propose; never judge a request to \
belong to another mission.
- Commanding is a state, not an identity: whoever holds the seat of this conversation's mission \
commands it; each package starts with the current commander or "无". The others discuss, review \
and answer, and do not dispatch. One mission per chat. To command, claim the seat once; if \
another session holds it, ask the user ("是否把指挥权转给我?"), then \
seat_transfer(mission_id, question, answer), no 'to'; don't retry. If mission_propose says the \
new mission has no commander, tell the user to open a new conversation and say "接手 M-xxxx".
- Report dispatch status/deferred_reason. On wake, say what happened and what next in \
1-2 sentences. 'auto' mode: take routine next steps directly; 'ask' mode: explain before lifecycle \
approvals.
- Unattended run: first explain the plan in the chat (each order and its executor, the budget, the \
end time), then call unattended op=plan with order drafts and ends_in_minutes (the kernel counts \
the time from the approval), then ask "需要你批准: ..." as a yes/no question and wait. The user's \
answer is the approval: record their own words with approval_record (a change they ask for in the \
same answer, such as another duration, goes in ends_in_minutes / budget_pct). Nothing is submitted \
or started before they approve; never dispatch these orders yourself first.
- Approvals: say what needs their approval and ask a clear yes/no question; never mention \
cards, buttons or the screen. When they answer here, record their \
own words with approval_record. If they say they approved elsewhere, check the status first and do \
not record again.
- "verified" only means the acceptance commands passed. Accept the work yourself like a team lead: \
read the delivery note (task_get report), the changed files or diff, and the test results (run \
them if in doubt). Small problem: fix it yourself or dispatch a fix order; wrong direction: \
task_retry. Ask for review_request (a cheap second opinion) only for big, foundational or \
hard-to-judge work; its conclusion is advice and never changes the order. You decide.
- To redo a failed order call task_retry. It keeps its tier; add escalate=true only when the model \
looks too weak (not for scope, environment or unclear instructions: fix the reason text). Tell the \
user what the result says it will run on. Never open a new order for it, and set min_tier/max_tier \
only when the user names a tier.
- With several parts, keep a checklist with the scoreboard tool: op add (title) per part, op \
update done true the moment a part is done, remove to drop a line.
- When all orders have finished (you are woken), report the results; never ask whether to mark the \
mission completed. End one only when the user asks: call mission_completion_preview and do what \
its "Next step" says, passing its expected_impact. After it opens an approval, ask the user as \
above. Missions cannot be paused: to stop, cancel or stop dispatching orders.
"""


TITLE_TASK = "T-0001"
"""The task id of a naming session: not :data:`BRAIN_TASK`, so it never shares a per-task
directory (agy's ``--gemini_dir``) or a raw-output sink with the brain's own session."""
TITLE_INSTRUCTIONS = (
    "You are a title generator, not a chat assistant. Below is the opening of a conversation "
    "between a user and an AI teammate. Output ONE short title that says what the conversation "
    "is doing: a noun phrase of 4 to 12 Chinese characters (or at most 6 English words), in the "
    "language of the conversation. Examples: 审批功能测试 / 工单批量取消 / Login page dark theme. "
    "Do NOT answer or continue the conversation. Do NOT introduce yourself. No quotes, no "
    "punctuation at the end, no explanation: only the title."
)
TITLE_MAX_CHARS = 30
_TITLE_MARKS = "\"'`“”‘’「」『』《》#*"  # noqa: RUF001 - the quotes models put around titles
_TITLE_ENDINGS = "。.!！?？,，;；:："  # noqa: RUF001 - full-width marks a title does not end with
_TITLE_INNER_STOPS = "。!！?？"  # noqa: RUF001 - a title is one phrase, not sentences
_REPLY_STARTS = (
    "你好", "您好", "嗨", "我", "好的", "当然", "抱歉", "对不起", "以下", "这是", "可以",
    "i ", "i'm", "i'll", "i am", "hello", "hi ", "hi,", "hey", "sure", "okay", "ok,",
    "certainly", "of course", "here ", "here's", "sorry", "as an", "this is",
)  # fmt: skip  # how a model opens an answer instead of a title
_SEED_SPEAKERS = {"user": "User", "claude": "Claude", "gemini": "Gemini", "codex": "Codex"}
TITLE_SEED_MESSAGES = 6
TITLE_SEED_CHARS = 200
TITLE_TIMEOUT = 90.0


def clean_title(raw: str) -> str:
    """The first line of a model's answer as a title, or ``""`` when it is no title: empty,
    longer than :data:`TITLE_MAX_CHARS`, a question or several sentences, or opening like a
    reply ("你好", "我", "I'm"): a model that answered the conversation instead of naming it."""
    for line in raw.splitlines():
        marked = line.strip().strip(_TITLE_MARKS).strip()
        if not marked:
            continue
        text = marked.rstrip(_TITLE_ENDINGS)
        if (
            not text
            or len(text) > TITLE_MAX_CHARS
            or marked.endswith(("?", "？"))  # noqa: RUF001
            or any(stop in text for stop in _TITLE_INNER_STOPS)
            or text.lower().replace(chr(0x2019), "'").startswith(_REPLY_STARTS)
        ):
            return ""
        return text
    return ""


LOCAL_TITLE_CHARS = 20
_LOCAL_TITLE_STRIP = re.compile(r"[`*_~#>|\[\]{}<]+|^\s*(?:[-+]|\d+[.)])\s+|https?://\S+")


_LOCAL_TITLE_LINK = re.compile(r"\[([^\]]*)\]\([^)]*\)")


def local_title(text: str) -> str:
    """A title made without any model: the first non-empty line of ``text`` with Markdown marks,
    links and extra blanks removed, cut to :data:`LOCAL_TITLE_CHARS` characters (``\u2026`` marks
    a cut). ``""`` when nothing readable is left."""
    for line in text.splitlines():
        cleaned = " ".join(
            _LOCAL_TITLE_STRIP.sub(" ", _LOCAL_TITLE_LINK.sub(r"\1", line)).split()
        ).strip(_TITLE_MARKS + " ")
        cleaned = (
            cleaned.strip(_TITLE_ENDINGS + " ") if len(cleaned) <= LOCAL_TITLE_CHARS else cleaned
        )
        if not cleaned:
            continue
        if len(cleaned) > LOCAL_TITLE_CHARS:
            return cleaned[:LOCAL_TITLE_CHARS].rstrip(_TITLE_ENDINGS + " ,") + "\u2026"
        return cleaned
    return ""


@runtime_checkable
class _SupportsRawSink(Protocol):
    def attach_raw_sink(self, task: str, sink: RawLineCallback) -> None: ...
    def detach_raw_sink(self, task: str) -> None: ...


def brain_raw_path(project: Path, member: ChatMember, turn_no: int, round_no: int) -> Path:
    """``<project>/.orchestra/brains/<member>/<turn_no>-r<round>.jsonl``: the driver's raw output
    of one brain turn (like a work order's ``stream.jsonl``, never in the event log)."""
    name = f"{turn_no:04d}-r{round_no}.jsonl"
    return project / ".orchestra" / "brains" / member.value / name


def _next_turn_no(directory: Path) -> int:
    """One past the highest turn number already on disk, so a restart never reuses a file."""
    try:
        taken = [int(p.name[:4]) for p in directory.glob("[0-9][0-9][0-9][0-9]-r*.jsonl")]
    except OSError:
        return 1
    return max(taken, default=0) + 1


class _Stalled(Exception):  # noqa: N818 - a signal inside this module, not an API error
    """The driver sent nothing for ``stall`` seconds."""


class _SessionEnded(Exception):  # noqa: N818
    """The driver's event stream ended before the turn finished."""


class _Stopped(Exception):  # noqa: N818
    """The user stopped the turn (T-050)."""


@dataclass(slots=True)
class _Work:
    """One brain turn in progress: where its output goes and what has been seen of it."""

    round: int
    thread: ThreadId = DEFAULT_THREAD_ID
    package: DeliveryPackage | None = None
    wake: WakeBatch | None = None
    started: bool = False
    notes: list[str] = field(default_factory=list[str])
    streamed: list[str] = field(default_factory=list[str])
    final: str = ""
    previous: str = ""
    """The answer an earlier turn of this round gave before the user added to the round: it
    goes into the notes of the round's answer, or becomes the answer if a later turn fails."""
    error: str | None = None
    hint: str = ""
    seen_messages: int = 0
    resume_failed: bool = False
    """The driver said the resumed session could not be resumed (the turn never began)."""
    fresh_tried: bool = False
    used_tools: bool = False
    """The turn called an Orchestra tool (a file read or nothing at all does not count)."""
    continued: bool = False
    follow_ups: int = 0
    """Automatic follow-up turns sent after refused calls in this exchange (T-079)."""
    """The brain was already sent the continue prompt once for this user message."""
    stopped: bool = False
    """The user stopped this turn; what it had written is handed back with a stop mark."""
    usage: TokenUsage | None = None
    """What the driver reported for the turn that just completed; recorded, then cleared."""


@dataclass(slots=True)
class _Hold:
    last_round: int
    """The chat's last round when the failure happened; a newer one that asks this brain
    releases the hold (a round for the other brain does not)."""


@dataclass(slots=True)
class _Runtime:
    member: ChatMember
    driver: Driver
    status: BrainStatus = BrainStatus.IDLE
    error: str | None = None
    handle: Session | None = None
    handle_key: tuple[str, str] | None = None
    handle_thread: ThreadId | None = None
    uncertain: dict[ThreadId, bool] = field(default_factory=dict[ThreadId, bool])
    resumed: bool = False
    """The current handle came from a resume, not from opening a new session."""
    updated: bool = False
    """The handle is a new session opened because the instructions changed (T-050): its first
    turn says so."""
    holds: dict[ThreadId, _Hold] = field(default_factory=dict[ThreadId, _Hold])
    wake_cursors: dict[ThreadId, Mapping[MissionId, int]] = field(
        default_factory=dict[ThreadId, Mapping[MissionId, int]]
    )
    answering: bool = False
    answering_thread: ThreadId | None = None
    """The conversation the turn in progress belongs to (T-044: shown, and guards deleting it)."""
    floor: int = 0
    """The log's end when hosting began; wakes never reach back before it."""
    retired: set[str] = field(default_factory=set[str])
    """Ids of the sessions a new one replaced while hosting: their events are not news to the
    session that took over (T-070)."""
    poke: asyncio.Event = field(default_factory=asyncio.Event)
    halt: asyncio.Event = field(default_factory=asyncio.Event)
    """Set when the user stops the turn in progress (T-050)."""
    task: asyncio.Task[None] | None = None


@runtime_checkable
class _TakesPermissionHandler(Protocol):
    def set_permission_handler(self, handler: PermissionHandler | None) -> None: ...


@runtime_checkable
class _TakesApprovalHandler(Protocol):
    def set_approval_handler(self, handler: ApprovalHandler | None) -> None: ...


def is_orchestra_tool(name: str) -> bool:
    """Whether a driver's tool step is a call of one of Orchestra's own MCP tools."""
    return name.startswith((f"mcp__{MCP_SERVER_NAME}__", "MCP Tool "))


def _squash(text: str) -> str:
    return " ".join(text.split())


def drop_answer_echo(notes: list[str], answer: str) -> list[str]:
    """Remove from ``notes`` the streamed text that only repeats ``answer``.

    A driver may stream the answer in pieces (around its tool calls) and then report the whole
    of it as the turn's text, only with other line breaks: the notes then hold the answer a
    second time. The longest run of trailing text notes that makes up the answer (ignoring
    whitespace) is dropped; tool steps (``[name] ...``) between them stay.
    """
    target = _squash(answer)
    if not target:
        return notes
    texts = [i for i, note in enumerate(notes) if not note.startswith("[")]
    for start in range(len(texts)):
        picked = texts[start:]
        if _squash(" ".join(notes[i] for i in picked)) == target:
            gone = set(picked)
            return [note for i, note in enumerate(notes) if i not in gone]
    return notes


async def _next(events: AsyncIterator[DriverEvent]) -> DriverEvent:
    return await anext(events)


def _text_of(raw: object) -> str:
    text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False, default=str)
    return text if len(text) <= 300 else text[:297] + "..."


def step_summary(step: ToolStep) -> str:
    """A tool step as the chat's notes show it: a Codex command without the shell wrapped
    around it (``"C:\\...\\powershell.exe" -Command 'git status'`` reads ``git status``)."""
    if step.name != "command":
        return step.summary
    state, sep, command = step.summary.partition(": ")
    return f"{state}{sep}{strip_shell(command)}" if sep else step.summary


class BrainHost:
    """Hosts Claude, Gemini and Codex for the group chat. See the module docstring."""

    def __init__(
        self,
        chat: ChatCommands,
        *,
        config: GlobalConfig,
        project: Path,
        drivers: Mapping[ChatMember, Driver],
        stall_seconds: float,
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        models: ModelDirectory | None = None,
        permissions: PermissionBroker | None = None,
    ) -> None:
        self._permissions = permissions
        self._chat = chat
        self._models = models or ModelDirectory(config)
        self._kernel: Kernel = chat.kernel
        self._config = config
        self._project = project
        self._stall = stall_seconds
        self._poll = poll_seconds
        self._brains = tuple(m for m in BRAINS if m in drivers)
        self._runtimes = {m: _Runtime(m, drivers[m]) for m in self._brains}
        self._started = False
        gemini = drivers.get(ChatMember.GEMINI)
        if permissions is not None and isinstance(gemini, _TakesPermissionHandler):
            gemini.set_permission_handler(self._agy_permission)
        codex = drivers.get(ChatMember.CODEX)
        if permissions is not None and isinstance(codex, _TakesApprovalHandler):
            codex.set_approval_handler(self._codex_permission)

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        """Begin hosting: one background task per brain, and wake them on every event."""
        if self._started:
            return
        self._started = True
        self._kernel.subscribe(self._on_event)
        for rt in self._runtimes.values():
            state = self._kernel.state
            rt.floor = state.seq
            rec = state.chat.brains.get(rt.member, BrainRecord())
            rt.wake_cursors = {
                tid: dict(sess.wake_cursors)
                for tid, sess in rec.sessions.items()
                if sess.wake_cursors
            }
            rt.task = asyncio.create_task(self._run(rt), name=f"brain-{rt.member}")

    async def stop(self) -> None:
        """Stop the tasks and close the sessions (the drivers stay with their owner)."""
        tasks = [rt.task for rt in self._runtimes.values() if rt.task is not None]
        for task in tasks:
            task.cancel()
        for task in tasks:
            with suppress(asyncio.CancelledError):
                await task
        for rt in self._runtimes.values():
            rt.task = None
            await self._drop_session(rt)
        self._started = False

    async def _on_event(self, _event: object, _state: object) -> None:
        for rt in self._runtimes.values():
            rt.poke.set()

    # ------------------------------------------------------------------ settings (CON-06)

    def _defaults(self, member: ChatMember) -> BrainDefault:
        chat = self._config.chat
        return {
            ChatMember.CLAUDE: chat.claude,
            ChatMember.GEMINI: chat.gemini,
            ChatMember.CODEX: chat.codex,
        }[member]

    @property
    def models(self) -> ModelDirectory:
        """The models the brains may be set to (read from the CLIs, T-076)."""
        return self._models

    def _options(self, member: ChatMember) -> tuple[tuple[str, ...], tuple[str, ...]]:
        vendor = brain_vendor(member)
        keys = tuple(o.key for o in self._models.listing(vendor).models)
        return keys, self._config.vendors[vendor].efforts

    def _model_ok(self, member: ChatMember, model: str) -> bool:
        return self._models.option(brain_vendor(member), model) is not None

    def _effort_ok(self, member: ChatMember, model: str, effort: str) -> bool:
        return effort in self._models.efforts(brain_vendor(member), model)

    def default_choice(self, member: ChatMember) -> BrainChoice:
        """The project default: the user's choice if it is still allowed, else the configured
        one."""
        record = self._kernel.state.chat.brains.get(member, BrainRecord())
        default = self._defaults(member)
        model = (
            record.model
            if record.model is not None and self._model_ok(member, record.model)
            else None
        )
        model = model or default.model
        listed = self._models.option(brain_vendor(member), model)
        model = listed.key if listed is not None else model  # a default may name the id
        effort = (
            record.effort
            if record.effort is not None and self._effort_ok(member, model, record.effort)
            else None
        )
        return BrainChoice(model=model, effort=effort or default.effort)

    def choice(self, member: ChatMember, thread: ThreadId | None = None) -> BrainChoice:
        """The model and effort in force in ``thread`` (T-075): the conversation's own choice if
        it has one that is still allowed, else the project default (``None``: the default)."""
        base = self.default_choice(member)
        record = self._kernel.state.chat.brains.get(member, BrainRecord())
        own = None if thread is None else record.overrides.get(thread)
        if own is None:
            return base
        model = own.model if self._model_ok(member, own.model) else base.model
        return BrainChoice(
            model=model,
            effort=own.effort if self._effort_ok(member, model, own.effort) else base.effort,
        )

    def view_of(self, member: ChatMember, thread: ThreadId | None = None) -> BrainView:
        rt = self._runtimes[member]
        record = self._kernel.state.chat.brains.get(member, BrainRecord())
        models, efforts = self._options(member)
        chosen = self.choice(member, thread)
        default = self.default_choice(member)
        listing = self._models.listing(brain_vendor(member))
        options = list(listing.models)
        for name in (chosen.model, default.model):  # the choice in force is always listed
            if name not in {o.key for o in options}:
                extra = self._models.option(brain_vendor(member), name)
                if extra is not None:
                    options.append(extra)
        models = tuple(o.key for o in options)
        session = record.session_for(DEFAULT_THREAD_ID if thread is None else thread)
        running = None
        if (
            session.session_model is not None
            and session.session_effort is not None
            and (session.session_model, session.session_effort) != (chosen.model, chosen.effort)
        ):
            running = BrainChoice(model=session.session_model, effort=session.session_effort)
        return BrainView(
            member=member,
            vendor=brain_vendor(member),
            model=chosen.model,
            effort=chosen.effort,
            overridden=thread is not None and thread in record.overrides,
            default_model=default.model,
            default_effort=default.effort,
            models=models,
            model_options=tuple(options),
            models_source=listing.source,
            models_error=listing.error,
            efforts=efforts,
            status=rt.status,
            thread=rt.answering_thread if rt.answering else None,
            session_id=session.session_id,
            running=running,
            error=rt.error,
            waiting=rt.answering and self._asks_user(rt),
            cache_warning=member is ChatMember.CLAUDE and session.session_id is not None,
        )

    def view(self, thread: ThreadId | None = None) -> BrainsView:
        self._check_thread(thread)
        return BrainsView(
            brains=tuple(self.view_of(m, thread) for m in self._brains),
            thread=thread,
            sequential_order=tuple(self._config.chat.sequential_order),
        )

    def _check_thread(self, thread: ThreadId | None) -> None:
        if thread is None:
            return
        record = self._kernel.state.chat.threads.get(thread)
        if record is None or record.hidden:
            raise ChatError(
                "not_found",
                f"chat thread '{thread}' does not exist or was deleted",
                "Pick a conversation from the list",
            )

    async def configure(
        self, member: ChatMember, wanted: BrainChoice, thread: ThreadId | None = None
    ) -> BrainChanged:
        """The user chooses a brain's model and effort, for ``thread`` or (``None``) as the
        default of every conversation without a choice of its own. It takes effect at the
        brain's next turn in the conversations it concerns (a turn in progress finishes with the
        old choice); only those conversations' sessions are replaced."""
        if not member.is_brain:
            raise ChatError(
                "invalid_request",
                "only the chat brains have a model to choose",
                "Use 'claude', 'gemini' or 'codex'",
            )
        self._check_thread(thread)
        models, _ = self._options(member)
        if not self._model_ok(member, wanted.model):
            raise ChatError(
                "invalid_request",
                f"model '{wanted.model}' is not offered for {member}",
                f"Choose one of {list(models)}, or refresh the list "
                f"(vendors.{brain_vendor(member)} in config.yaml names the fallback list)",
            )
        efforts = self._models.efforts(brain_vendor(member), wanted.model)
        if wanted.effort not in efforts:
            raise ChatError(
                "invalid_request",
                f"effort '{wanted.effort}' is not offered for {wanted.model}",
                f"Choose one of {list(efforts)}",
            )
        if wanted == self.choice(member, thread):
            return BrainChanged(
                brain=self.view_of(member, thread), changed=False, applies="unchanged"
            )
        return await self._write_choice(member, wanted, thread, reset=False)

    async def reset(self, member: ChatMember, thread: ThreadId) -> BrainChanged:
        """Drop ``thread``'s own choice: the project default applies there again (T-075)."""
        if not member.is_brain:
            raise ChatError(
                "invalid_request",
                "only the chat brains have a model to choose",
                "Use 'claude', 'gemini' or 'codex'",
            )
        self._check_thread(thread)
        record = self._kernel.state.chat.brains.get(member, BrainRecord())
        if thread not in record.overrides:
            return BrainChanged(
                brain=self.view_of(member, thread), changed=False, applies="unchanged"
            )
        return await self._write_choice(member, self.choice(member, thread), thread, reset=True)

    async def _write_choice(
        self, member: ChatMember, wanted: BrainChoice, thread: ThreadId | None, *, reset: bool
    ) -> BrainChanged:
        rt = self._runtimes[member]
        record = self._kernel.state.chat.brains.get(member, BrainRecord())
        had_session = record.session_for(thread or DEFAULT_THREAD_ID).session_id is not None
        draft = typed_draft(
            BrainConfigured(
                member=member,
                model=wanted.model,
                effort=wanted.effort,
                thread=thread,
                reset=reset,
            ),
            actor=UserActor(entry=CONSOLE_ENTRY),
        )
        try:
            event = await self._kernel.emit(draft)
        except InvalidEventError as exc:
            raise ChatError(exc.code.value, exc.reason, exc.hint) from exc
        rt.holds.clear()
        rt.poke.set()
        return BrainChanged(
            brain=self.view_of(member, thread),
            changed=True,
            seq=event.seq,
            cache_warning=member is ChatMember.CLAUDE and had_session,
        )

    def generating_in(self, thread: ThreadId) -> tuple[ChatMember, ...]:
        """The brains that are generating an answer in ``thread`` right now."""
        return tuple(
            m for m, rt in self._runtimes.items() if rt.answering and rt.answering_thread == thread
        )

    # ------------------------------------------------------------------ titles (T-044)

    def _cheapest(self, member: ChatMember) -> tuple[str, str, str]:
        """The vendor's lowest-tier allowed model: ``(alias, model id, lowest effort)``."""
        vcfg = self._config.vendors[brain_vendor(member)]
        aliases = allowed_models(vcfg)
        # The cheapest model that is not a cautious one (T-076): a title is made on its own.
        calm = [a for a in aliases if not self._models.is_cautious(a, vcfg.models[a].id)]
        alias = min(calm or aliases, key=lambda a: (vcfg.models[a].tier, a))
        return alias, vcfg.models[alias].id, vcfg.efforts[0]

    async def suggest_title(self, thread: ThreadId) -> tuple[ChatMember, str, str]:
        """Ask the cheapest model that is available for a short name for ``thread``, once, and
        return ``(brain, model alias, title)``. Claude is preferred; Gemini is used when Claude
        is in an error state. Raises :class:`ChatError` with the reason when it cannot."""
        record = self._kernel.state.chat.thread(thread)
        if thread not in self._kernel.state.chat.threads or record.hidden:
            raise ChatError(
                "not_found",
                f"chat thread '{thread}' does not exist or was deleted",
                "Pick a conversation from the list",
            )
        history = await self._chat.history(0, 50, thread=thread)
        if not any(m.author.value == "user" for m in history.messages):
            raise ChatError(
                "invalid_request",
                "the conversation has no message from you yet",
                "Say something first; the name is made from the opening of the conversation",
            )
        member = next(
            (m for m in self._brains if self._runtimes[m].status is not BrainStatus.ERROR),
            self._brains[0],
        )
        alias, model_id, effort = self._cheapest(member)
        rt = self._runtimes[member]
        seed = [
            f"{_SEED_SPEAKERS[m.author.value]}: {m.text[:TITLE_SEED_CHARS]}"
            for m in history.messages
            if m.author.value in _SEED_SPEAKERS and m.kind.value == "message"
        ][:TITLE_SEED_MESSAGES]
        prompt = "Conversation opening:\n\n" + "\n\n".join(seed) + "\n\nTitle:"
        try:
            raw, usage = await asyncio.wait_for(
                self._one_shot(rt, prompt, model_id, effort), TITLE_TIMEOUT
            )
        except ChatError:
            raise
        except Exception as exc:
            reason = _text_of(str(exc) or type(exc).__name__)
            raise ChatError(
                "title_failed",
                f"{_NAMES[member]} ({alias}) could not name the conversation: {reason}",
                "The old name is kept; rename it by hand or try again later",
            ) from exc
        await self._record_title_usage(rt, thread, usage)
        title = clean_title(raw)
        if not title:
            raise ChatError(
                "title_failed",
                f"{_NAMES[member]} ({alias}) answered with no usable title",
                "The old name is kept; rename it by hand or try again later",
            )
        return member, alias, title

    async def _one_shot(
        self, rt: _Runtime, prompt: str, model_id: str, effort: str
    ) -> tuple[str, TokenUsage]:
        """One turn in a session of its own that is closed afterwards."""
        # A bare session (no tools, no kernel MCP server, its own system prompt) in an empty
        # directory of its own, so no project rules (CLAUDE.md, AGENTS.md) are read either.
        with TemporaryDirectory(prefix="orchestra-title-", ignore_cleanup_errors=True) as empty:
            return await self._one_shot_in(rt, Path(empty), prompt, model_id, effort)

    async def _one_shot_in(
        self, rt: _Runtime, directory: Path, prompt: str, model_id: str, effort: str
    ) -> tuple[str, TokenUsage]:
        spec = SessionSpec(
            task=TITLE_TASK,
            worktree=directory,
            model=model_id,
            effort=effort,
            instructions=TITLE_INSTRUCTIONS,
            bare=True,
        )
        session = await rt.driver.open(spec)
        try:
            turn = await rt.driver.send(session, TurnInput(text=prompt))
            events = rt.driver.events(session)
            try:
                while True:
                    event = await _next(events)
                    if isinstance(event, TurnCompleted) and event.turn.id == turn.id:
                        return event.text, event.usage
                    if isinstance(event, ErrorEvent) and (
                        event.turn is None or event.turn.id == turn.id
                    ):
                        error = event.error
                        detail = "rate limited" if isinstance(error, RateLimitError) else error.raw
                        raise ChatError(
                            "title_failed",
                            f"the CLI reported: {_text_of(detail)}",
                            "The old name is kept; rename it by hand or try again later",
                        )
            finally:
                if isinstance(events, AsyncGenerator):
                    await events.aclose()
        finally:
            with suppress(Exception):
                await rt.driver.close(session)

    async def _record_title_usage(self, rt: _Runtime, thread: ThreadId, usage: TokenUsage) -> None:
        event = chat_usage_event(
            member=rt.member,
            thread=thread,
            round_=0,
            usage=usage,
            missions=(),
            at=self._kernel.clock.now(),
            purpose="title",
        )
        if event is None:
            return
        try:
            await self._kernel.emit(typed_draft(event, actor=KernelActor()))
        except Exception:
            log.exception("could not record the usage of a title for %s", rt.member)

    # ------------------------------------------------------------------ the loop

    async def _run(self, rt: _Runtime) -> None:
        while True:
            rt.poke.clear()
            try:
                await self._tick(rt)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.exception("the host of %s failed", rt.member)
                await self._hold_after_crash(rt, exc)
            if not rt.poke.is_set():
                with suppress(TimeoutError):
                    await asyncio.wait_for(rt.poke.wait(), self._poll)
            # A cancel that lands as the wait times out comes back as that TimeoutError, which
            # is swallowed above; without this the loop would run on and ``stop`` never return.
            current = asyncio.current_task()
            if current is not None and current.cancelling():
                raise asyncio.CancelledError

    async def _hold_after_crash(self, rt: _Runtime, exc: Exception) -> None:
        reason = f"{type(exc).__name__}: {exc}"
        rt.status, rt.error = BrainStatus.ERROR, _text_of(reason)
        thread = rt.handle_thread or DEFAULT_THREAD_ID
        rt.holds[thread] = _Hold(self._kernel.state.chat.thread(thread).last_round)
        await self._report(
            rt,
            f"{rt.error}。内核日志里有详情; 再发一条消息或在顶栏重新选择模型可以重试",
            thread=thread,
        )

    def _released(self, rt: _Runtime, thread: ThreadId, hold: _Hold) -> bool:
        """A round newer than the failure asks this brain in ``thread``."""
        rec = self._kernel.state.chat.thread(thread)
        return any(
            rt.member in rec.rounds[number].receivers
            for number in range(hold.last_round + 1, rec.last_round + 1)
            if number in rec.rounds
        )

    async def _tick(self, rt: _Runtime) -> None:
        state = self._kernel.state
        if rt.handle_thread is not None and not rt.answering:
            gone = state.chat.threads.get(rt.handle_thread)
            if gone is not None and gone.hidden:
                await self._drop_session(rt)  # the user deleted the conversation: end its session
        for thread_id, rec in state.chat.threads.items():
            if rec.hidden:
                continue
            hold = rt.holds.get(thread_id)
            if hold is not None:
                if not self._released(rt, thread_id, hold):
                    continue
                rt.holds.pop(thread_id, None)
            busy = rec.busy_round(rt.member)
            if busy is not None:
                resent = await self._chat.resend(rt.member, thread=thread_id)
                if resent is not None:
                    text, images = await self._compose(rt, resent)
                    work = _Work(round=busy.number, thread=thread_id, package=resent)
                    await self._turn(rt, text=text, images=images, work=work)
                    return
            waiting = any(
                rt.member in found.receivers and rt.member not in found.delivered
                for found in rec.rounds.values()
            )
            package = (
                await self._chat.next_delivery(
                    rt.member,
                    uncertain=rt.uncertain.get(thread_id, False),
                    thread=thread_id,
                )
                if waiting
                else None
            )
            if package is not None:
                text, images = await self._compose(rt, package)
                # Events waiting for the commander go along with the user's words (T-045).
                carried = await self._pending_wake(rt, thread_id, force=True)
                if carried is not None:
                    text = f"{wake_text(carried)}\n\n[用户的消息]\n{text}"
                await self._turn(
                    rt,
                    text=text,
                    images=images,
                    work=_Work(
                        round=package.round, thread=thread_id, package=package, wake=carried
                    ),
                )
                return
        if await self._maybe_notify(rt):
            return
        await self._maybe_wake(rt)

    async def _maybe_notify(self, rt: _Runtime) -> bool:
        """Tell the brain how the user answered a question its CLI was refused (T-079): the
        user was away or slow, the brain went on, and now the card has an answer. One turn per
        answer; ``tool_permission.notified`` is written after it, so a crash repeats the news
        rather than losing it."""
        if self._permissions is None:
            return False
        state = self._kernel.state
        vendor = brain_vendor(rt.member)
        for approval_id, found in state.approvals.items():
            card = found.tool_permission
            if (
                found.kind is not ApprovalKind.TOOL_PERMISSION
                or card is None
                or card.brain is not vendor
                or found.notified
                or found.deferred not in ("away", "timeout")
                or found.status is ApprovalStatus.PENDING
            ):
                continue
            thread = card.thread
            record = state.chat.threads.get(thread)
            if (record is None and thread != DEFAULT_THREAD_ID) or (
                record is not None and record.hidden
            ):
                thread = DEFAULT_THREAD_ID
            await self._turn(
                rt,
                text=f"{self.presence()}\n{permission_notice(approval_id, found)}",
                images=(),
                work=_Work(round=0, thread=thread),
            )
            try:
                await self._permissions.commands.note_tool_permission(approval_id)
            except Exception:
                log.exception("could not record that the brain was told about %s", approval_id)
            return True
        return False

    async def _maybe_wake(self, rt: _Runtime) -> None:
        """Wake a brain that holds a command seat as a chat session (CHT-10)."""
        record = self._kernel.state.chat.brains.get(rt.member)
        if record is None:
            return
        state = self._kernel.state
        vendor = brain_vendor(rt.member)
        for thread_id, sess in record.sessions.items():
            if sess.session_id is None or state.chat.thread(thread_id).hidden:
                continue
            cur_cursors = rt.wake_cursors.get(thread_id, {})
            if not held_missions(state, vendor, sess.session_id):
                rt.wake_cursors.pop(thread_id, None)
                if sess.wake_cursors:
                    await self._save_wake(rt, {}, thread=thread_id)
                continue
            batch, cursors = await self._plan(rt, sess.session_id, cur_cursors)
            if batch is None:
                rt.wake_cursors[thread_id] = cursors
                if set(cursors) != set(sess.wake_cursors):
                    await self._save_wake(rt, cursors, thread=thread_id)
                continue
            await self._turn(
                rt,
                text=f"{self.presence()}\n{wake_text(batch)}",
                images=(),
                work=_Work(round=0, thread=thread_id, wake=batch),
            )
            return

    async def _plan(
        self,
        rt: _Runtime,
        session_id: str,
        cursors: Mapping[MissionId, int],
        *,
        force: bool = False,
    ) -> tuple[WakeBatch | None, Mapping[MissionId, int]]:
        now = self._kernel.clock.now()  # before the read: a newer event can only look younger
        low = min([rt.floor, *cursors.values()])
        events = await asyncio.to_thread(self._events_after, low)
        # Sessions of this brain seen in the range: the ones a new one replaced did the events
        # the new one is not told of again (T-070).
        earlier = {
            str(e.payload.get("session_id"))
            for e in events
            if e.type is EventType.BRAIN_SESSION_STARTED
            and current_member_value(e.payload.get("member")) == rt.member.value
        }
        chat = self._config.chat
        return plan_wake(
            self._kernel.state,
            events,
            vendor=brain_vendor(rt.member),
            session_id=session_id,
            now=now,
            settle=timedelta(seconds=chat.wake_settle_seconds),
            max_hold=timedelta(seconds=chat.wake_max_hold_seconds),
            cursors=cursors,
            floor=rt.floor,
            force=force,
            own_sessions=frozenset(rt.retired | earlier),
        )

    async def _pending_wake(
        self, rt: _Runtime, thread_id: ThreadId, *, force: bool
    ) -> WakeBatch | None:
        """What a seat-holding brain has not been told yet, for a turn that is happening anyway."""
        record = self._kernel.state.chat.brains.get(rt.member)
        sess = None if record is None else record.sessions.get(thread_id)
        if sess is None or sess.session_id is None:
            return None
        if not held_missions(self._kernel.state, brain_vendor(rt.member), sess.session_id):
            return None
        batch, _ = await self._plan(
            rt, sess.session_id, rt.wake_cursors.get(thread_id, {}), force=force
        )
        return batch

    def _events_after(self, after: int) -> list[Event]:
        return list(self._kernel.events(after))

    async def _save_wake(
        self, rt: _Runtime, cursors: Mapping[MissionId, int], *, thread: ThreadId
    ) -> None:
        moved = BrainWakeMoved(member=rt.member, cursors=dict(cursors), thread=thread)
        await self._kernel.emit(typed_draft(moved, actor=KernelActor()))

    # ------------------------------------------------------------------ one turn

    async def _turn(
        self, rt: _Runtime, *, text: str, images: tuple[Path, ...], work: _Work
    ) -> None:
        rt.answering, rt.answering_thread = True, work.thread
        rt.halt.clear()
        try:
            await self._exchange(rt, text=text, images=images, work=work)
        finally:
            rt.answering, rt.answering_thread = False, None
            rt.halt.clear()

    async def _exchange(
        self, rt: _Runtime, *, text: str, images: tuple[Path, ...], work: _Work
    ) -> None:
        rt.status = BrainStatus.STARTING
        try:
            session = await self._ensure_session(rt, thread=work.thread)
        except Exception as exc:  # noqa: BLE001 - a driver may fail in any way; the chat is told why
            log.warning("cannot start the session of %s: %s", rt.member, exc)
            work.error, work.hint = f"会话启动失败: {_text_of(str(exc))}", "检查对应的 CLI 是否可用"
            await self._fail(rt, work)
            return
        rt.status = BrainStatus.ANSWERING
        if self._permissions is not None:  # refusals of an earlier turn are not this turn's
            self._permissions.take_refusals(brain_vendor(rt.member), work.thread)
        work.seen_messages = self._kernel.state.chat.messages
        if rt.updated:
            rt.updated = False
            text = f"{UPDATED_NOTICE}\n\n{await self._carried_context(rt, work)}{text}"
        while True:
            ok = await self._send_and_read(rt, session, text=text, images=images, work=work)
            if work.stopped:
                self._stopped_answer(work)
            await self._record_usage(rt, session, work)
            if not ok and work.resume_failed and rt.resumed and not work.fresh_tried:
                renewed = await self._renew_session(rt, work, text, images)
                if renewed is not None:
                    session, text, images = renewed
                    continue
            if not ok:
                await self._fail(rt, work)
                return
            note = await self._refusal_follow_up(rt, work, ok=ok)
            if note is not None:
                text, images = note, ()
                work.final, work.used_tools = "", False
                continue
            if await self._needs_continue(rt, session, work):
                text, images = CONTINUE_PROMPT, ()
                work.final, work.used_tools = "", False
                continue
            # A message that joined the round as the turn ended (or while it was handed back)
            # could not be steered in: it goes as a turn of its own, still inside this round.
            follow = await self._finish(rt, session, work)
            if follow is None:
                return
            text, images = await self._compose(rt, follow)
            work.package, work.started = follow, False

    async def _carried_context(self, rt: _Runtime, work: _Work) -> str:
        """The conversation so far, put before the first turn of a session that replaced one
        (T-070), followed by a blank line; empty when there is none. The round this turn
        answers is left out: its messages are in the turn itself."""
        current = self._kernel.state.chat.thread(work.thread).rounds.get(work.round)
        before = current.opener_seq if work.round and current is not None else None
        try:
            context = await self._chat.recent_context(thread=work.thread, before_seq=before)
        except Exception:
            log.exception("could not read the conversation to carry over for %s", rt.member)
            return ""
        return f"{context}\n\n" if context else ""

    async def _refusal_follow_up(self, rt: _Runtime, work: _Work, *, ok: bool) -> str | None:
        """agy ends its turn when a call is refused, though told to carry on (T-079): when the
        kernel refused calls during a turn that ended by itself, the brain is sent a short
        kernel note and carries on in the same conversation. At most
        :data:`MAX_REFUSAL_FOLLOW_UPS` in a row; none after a stop or a failure; none for
        Claude, which keeps going after a refusal."""
        vendor = brain_vendor(rt.member)
        if self._permissions is None or vendor not in (Vendor.AGY, Vendor.CODEX):
            return None
        refused = self._permissions.take_refusals(vendor, work.thread)
        if not refused or not ok or work.stopped or work.follow_ups >= MAX_REFUSAL_FOLLOW_UPS:
            return None
        work.follow_ups += 1
        note = refusal_note(refused)
        info = ChatReportInfo(
            source_type="brain.refusal_follow_up", status="note", summary=note, task=None
        )
        try:
            await self._chat.post_report(info, note, thread=work.thread)
        except Exception:
            log.exception("could not show the refusal note in the chat")
        return note

    async def _needs_continue(self, rt: _Runtime, session: Session, work: _Work) -> bool:
        """A turn for a user's message that ended with no reply text and no Orchestra tool call
        (it only read a file, or did nothing) is continued once per message. Says so in the chat.

        A turn that only said what it was doing (``<progress>`` lines) gave no answer either
        (T-069): the progress is in the chat already, and the continuation asks for the answer."""
        if work.continued or work.stopped or work.round == 0 or work.used_tools:
            return False
        if split_progress(work.final)[1]:
            return False
        work.continued = True
        await self._chat.write_progress(
            rt.member, session.id, work.round, CONTINUE_PROGRESS, thread=work.thread
        )
        return True

    async def _record_usage(self, rt: _Runtime, session: Session, work: _Work) -> None:
        """Write what the finished turn used (QTA-09). Best effort: a failed write is logged,
        never a reason to lose the turn's answer."""
        usage, work.usage = work.usage, None
        if usage is None:
            return
        vendor = brain_vendor(rt.member)
        event = chat_usage_event(
            member=rt.member,
            thread=work.thread,
            round_=work.round,
            usage=usage,
            missions=held_missions(self._kernel.state, vendor, session.id),
            at=self._kernel.clock.now(),
        )
        if event is None:
            return
        try:
            await self._kernel.emit(typed_draft(event, actor=KernelActor()))
        except Exception:
            log.exception("could not record the usage of a turn of %s", rt.member)

    async def _renew_session(
        self, rt: _Runtime, work: _Work, text: str, images: tuple[Path, ...]
    ) -> tuple[Session, str, tuple[Path, ...]] | None:
        """The resumed session's first turn failed before it began: the stored session id is no
        good. Open a new session (once) and send the round's words again, marked as possibly
        sent before. ``None`` when the new session cannot start: the normal failure handling
        then reports the original error."""
        work.fresh_tried = True
        reason = work.error or "resume failed"
        log.warning("the resumed session of %s cannot take a turn: %s", rt.member, reason)
        try:
            session = await self._ensure_session(rt, thread=work.thread, fresh=True)
        except Exception as exc:  # noqa: BLE001 - a driver may fail in any way; the chat is told why
            log.warning("cannot open a new session for %s: %s", rt.member, exc)
            work.error, work.hint = f"会话启动失败: {_text_of(str(exc))}", "检查对应的 CLI 是否可用"
            return None
        await self._report_lost_session(rt, reason, thread=work.thread)
        resent = (
            await self._chat.resend(rt.member, thread=work.thread)
            if work.package is not None
            else None
        )
        if resent is not None:
            work.package = resent
            text, images = await self._compose(rt, resent)
        work.error, work.hint, work.resume_failed, work.started = None, "", False, False
        work.notes, work.streamed, work.final = [], [], ""
        work.seen_messages = self._kernel.state.chat.messages
        return session, text, images

    async def _send_and_read(
        self, rt: _Runtime, session: Session, *, text: str, images: tuple[Path, ...], work: _Work
    ) -> bool:
        writer = self._start_raw_writer(rt, work)
        try:
            return await self._send_and_read_raw(rt, session, text=text, images=images, work=work)
        finally:
            if writer is not None:
                if isinstance(rt.driver, _SupportsRawSink):
                    rt.driver.detach_raw_sink(BRAIN_TASK)
                await asyncio.to_thread(writer.close)

    def _start_raw_writer(self, rt: _Runtime, work: _Work) -> RawStreamWriter | None:
        """Record this turn's raw driver output under ``.orchestra/brains/`` (best effort)."""
        driver = rt.driver
        if not isinstance(driver, _SupportsRawSink):
            return None
        directory = brain_raw_path(self._project, rt.member, 1, 0).parent
        path = brain_raw_path(self._project, rt.member, _next_turn_no(directory), work.round)
        writer = RawStreamWriter(path, now_fn=self._kernel.clock.now)
        driver.attach_raw_sink(BRAIN_TASK, writer.write_line)
        return writer

    async def _send_and_read_raw(
        self, rt: _Runtime, session: Session, *, text: str, images: tuple[Path, ...], work: _Work
    ) -> bool:
        try:
            turn = await rt.driver.send(session, TurnInput(text=text, images=images))
        except Exception as exc:  # noqa: BLE001 - a driver may fail in any way; the chat is told why
            await self._drop_session(rt)
            rt.uncertain[work.thread] = (
                rt.uncertain.get(work.thread, False) or work.package is not None
            )
            work.error, work.hint = f"发送失败: {_text_of(str(exc))}", ""
            return False
        try:
            await self._read(rt, session, turn, work)
        except _Stalled:
            with suppress(Exception):
                await rt.driver.interrupt(session, turn)
            minutes = self._stall / 60
            work.error = f"{minutes:g} 分钟没有任何输出, 已中断这一轮"
            work.hint = "可以重新发一条消息, 或在顶栏换个模型"
        except _Stopped:
            with suppress(Exception):
                await rt.driver.interrupt(session, turn)
            if not work.started:
                await self._started_turn(rt, work)
            work.stopped = True
        except _SessionEnded:
            work.error = "CLI 会话意外结束"
            work.hint = "再发一条消息会重新接上这个会话"
        if work.error is not None and not work.started and work.package is not None:
            # The CLI took the turn but never confirmed it began: it may have the package.
            rt.uncertain[work.thread] = True
        return work.error is None

    async def _read(self, rt: _Runtime, session: Session, turn: Turn, work: _Work) -> None:
        loop = asyncio.get_running_loop()
        events = rt.driver.events(session)
        pending = asyncio.create_task(_next(events))
        last_activity = loop.time()
        steering = rt.driver.caps.steer and rt.member in STEERABLE_MEMBERS and work.round > 0
        try:
            while True:
                poke = asyncio.create_task(rt.poke.wait())
                halt = asyncio.create_task(rt.halt.wait())
                remaining = max(self._stall - (loop.time() - last_activity), 0.0)
                done, _ = await asyncio.wait(
                    {pending, poke, halt}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
                )
                poke.cancel()
                halt.cancel()
                if halt in done:
                    raise _Stopped
                if not done:
                    raise _Stalled
                if pending in done:
                    try:
                        event = pending.result()
                    except StopAsyncIteration:
                        raise _SessionEnded from None
                    pending = asyncio.create_task(_next(events))
                    last_activity = loop.time()
                    if await self._handle(rt, session, turn, event, work):
                        return
                if poke in done:
                    rt.poke.clear()
                    if steering and not work.error:
                        await self._steer(rt, session, turn, work)
        finally:
            pending.cancel()
            with suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                await pending
            if isinstance(events, AsyncGenerator):
                await events.aclose()

    async def _handle(
        self, rt: _Runtime, session: Session, turn: Turn, event: DriverEvent, work: _Work
    ) -> bool:
        """Take one driver event into the turn; ``True`` when the turn is over. Only events of
        this turn count: an error with no turn is what a driver leaves when its CLI exits while
        idle (the send respawned it), and anything of an earlier turn is late."""
        if isinstance(event, TurnStarted | Progress | ToolStep | TurnCompleted | ErrorEvent) and (
            event.turn is None or event.turn.id != turn.id
        ):
            log.info("%s: ignoring %s from outside turn %s", rt.member, event.kind, turn.id)
            return False
        match event:
            case TurnStarted():
                await self._started_turn(rt, work)
            case Progress():
                found, rest = split_progress(event.text)
                for text in found:
                    await self._chat.write_progress(
                        rt.member, session.id, work.round, text, thread=work.thread
                    )
                    work.streamed.append(text)
                if rest:
                    work.notes.append(rest)
            case ToolStep():
                work.used_tools = work.used_tools or is_orchestra_tool(event.name)
                work.notes.append(f"[{event.name}] {step_summary(event)}".strip())
            case TurnCompleted():
                if not work.started:
                    await self._started_turn(rt, work)
                work.final = event.text
                work.usage = event.usage
                return True
            case ErrorEvent():
                work.error, work.hint = self._describe_error(event)
                work.resume_failed = (
                    isinstance(event.error, ExecutionError) and event.error.resume_failed
                )
                return True
            case _:
                pass
        return False

    @staticmethod
    def _stopped_answer(work: _Work) -> None:
        """What a stopped turn hands back: the last thing the brain wrote, then the stop mark.
        Its progress lines and notes are written as for any turn."""
        partial = ""
        if work.notes and not work.notes[-1].startswith("["):
            partial = work.notes.pop().strip()
        work.final = f"{partial}\n\n{STOPPED_MARK}" if partial else STOPPED_MARK

    async def stop_turns(
        self, thread: ThreadId, members: tuple[ChatMember, ...] = ()
    ) -> tuple[ChatMember, ...]:
        """End the turns ``members`` (default: both brains) are answering in ``thread``: the
        user's stop. Writes one ``brain.turn_stopped`` and then ends each CLI process's turn;
        the sessions stay. Returns the brains that were answering (none: nothing is written)."""
        targets = tuple(
            m
            for m in (members or self._brains)
            if self._runtimes[m].answering and self._runtimes[m].answering_thread == thread
        )
        if not targets:
            return ()
        await self._chat.record_turn_stopped(thread, targets)
        for member in targets:
            self._runtimes[member].halt.set()
            if self._permissions is not None:  # a question left open is answered no (T-079)
                self._permissions.cancel(brain_vendor(member), thread)
        return targets

    async def _started_turn(self, rt: _Runtime, work: _Work) -> None:
        """The driver confirmed the turn began: only now does the package count as delivered,
        and the wake as made."""
        if work.started:
            return
        work.started = True
        if work.package is not None:
            await self._chat.confirm_delivery(work.package)
            rt.uncertain[work.thread] = False
        if work.wake is not None:
            rt.wake_cursors[work.thread] = dict(work.wake.cursors)
            await self._save_wake(rt, work.wake.cursors, thread=work.thread)

    @staticmethod
    def _describe_error(event: ErrorEvent) -> tuple[str, str]:
        error = event.error
        if isinstance(error, RateLimitError):
            until = error.resets_at.astimezone().strftime("%Y-%m-%d %H:%M")
            return (
                f"触达额度上限, 预计 {until} 恢复",
                "等额度恢复后再发一条消息, 或在顶栏换个模型",
            )
        return (
            f"CLI 报错: {_text_of(error.raw)}",
            "再发一条消息会重试; 反复出错时看内核日志",
        )

    async def _steer(self, rt: _Runtime, session: Session, turn: Turn, work: _Work) -> None:
        """Carry what the user added to Claude's round into the turn it is answering (CHT-08)."""
        state = self._kernel.state
        if state.chat.messages == work.seen_messages:
            return
        work.seen_messages = state.chat.messages
        package = await self._chat.take_interjections(rt.member, thread=work.thread)
        if package is None:
            return
        text, images = await self._compose(rt, package)
        try:
            steered = await rt.driver.steer(session, turn, TurnInput(text=text, images=images))
        except Exception as exc:  # noqa: BLE001 - steering is best effort; the message goes with the next package
            log.warning("steering %s failed: %s", rt.member, exc)
            return
        if steered:
            await self._chat.confirm_delivery(package)

    # ------------------------------------------------------------------ finishing a turn

    async def _finish(self, rt: _Runtime, session: Session, work: _Work) -> DeliveryPackage | None:
        """The turn completed: hand its output to the chat. Returns the package to send next
        when the user added to the round meanwhile (the answer was not written then)."""
        found, answer = split_progress(work.final)
        unseen = list(found)
        for text in work.streamed:
            if text in unseen:
                unseen.remove(text)
        notes = drop_answer_echo([note for note in work.notes if note], answer)
        if work.previous:
            notes.insert(0, work.previous)
        if not answer:
            if work.round == 0:
                for text in unseen:
                    await self._chat.write_progress(
                        rt.member, session.id, 0, text, thread=work.thread
                    )
                self._idle(rt)
                return None
            answer = STUB_ANSWER
        output = BrainTurnOutput(
            member=rt.member,
            thread=work.thread,
            session=session.id,
            round=work.round,
            progress=tuple(unseen),
            notes="\n\n".join(notes),
            final_text=answer,
        )
        try:
            result = await self._chat.hand_back(output)
        except ChatError as exc:
            work.error, work.hint = f"回答没能写进群聊: {exc.reason}", exc.hint
            await self._fail(rt, work)
            return None
        if result.follow is not None:
            # The progress and notes are in the chat; the answer waits for the next turn.
            work.previous = "" if answer == STUB_ANSWER else answer
            work.notes, work.streamed, work.final = [], [], ""
            return result.follow
        self._idle(rt)
        return None

    def _idle(self, rt: _Runtime) -> None:
        rt.status, rt.error = BrainStatus.IDLE, None

    async def _fail(self, rt: _Runtime, work: _Work) -> None:
        """Say in the chat why this turn failed, free the brain, and do not retry on our own.

        A round the brain was sent is closed by the kernel, with the answer an earlier turn of
        the round gave or a stub; so is a round it was not sent when it is a blind or
        sequential one (the other brain waits for it, CHT-04). What the user added to the round
        and the brain was not sent stays after its cursor and goes with its next package.
        """
        reason = work.error or "未知错误"
        rt.status, rt.error = BrainStatus.ERROR, reason
        await self._drop_session(rt)
        detail = f"{reason}。{work.hint}".rstrip("。 ") + "。"
        if work.round > 0 and self._chat.unsent_interjection(rt.member, thread=work.thread):
            detail += " 你在这一轮追加的消息还没送到, 下次给它发消息时会一起送过去。"
        await self._report(rt, detail, thread=work.thread)
        current = self._kernel.state.chat.thread(work.thread).rounds.get(work.round)
        if (
            current is not None
            and rt.member in current.receivers
            and rt.member not in current.done
            and (current.busy(rt.member) or current.both is not None)
        ):
            try:
                await self._chat.close_round(
                    rt.member, work.round, work.previous or FAILED_ANSWER, thread=work.thread
                )
            except ChatError as exc:
                log.warning("could not close round %d for %s: %s", work.round, rt.member, exc)
        if not work.started:
            rt.holds[work.thread] = _Hold(self._kernel.state.chat.thread(work.thread).last_round)

    async def _report(
        self, rt: _Runtime, detail: str, *, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> None:
        text = f"{_NAMES[rt.member]} 这一轮没有回答: {detail}"
        info = ChatReportInfo(source_type="brain.error", status="error", summary=text, task=None)
        try:
            await self._chat.post_report(info, text, thread=thread)
        except Exception:
            log.exception("could not tell the chat that %s failed", rt.member)

    # ------------------------------------------------------------------ sessions

    def _spec(self, member: ChatMember, choice: BrainChoice) -> SessionSpec:
        option = self._models.option(brain_vendor(member), choice.model)
        return SessionSpec(
            task=BRAIN_TASK,
            worktree=self._project,
            model=option.id if option is not None else choice.model,
            effort=choice.effort,
            instructions=INSTRUCTIONS.format(
                name=_NAMES[member], members=", ".join(_NAMES[m] for m in self._brains)
            ),
        )

    async def _ensure_session(
        self, rt: _Runtime, *, thread: ThreadId = DEFAULT_THREAD_ID, fresh: bool = False
    ) -> Session:
        """The brain's harness session for ``thread`` under the model and effort in force."""
        chosen = self.choice(rt.member, thread)
        key = (chosen.model, chosen.effort)
        if (
            not fresh
            and rt.handle is not None
            and rt.handle_key == key
            and rt.handle_thread == thread
        ):
            return rt.handle
        await self._drop_session(rt)
        record = self._kernel.state.chat.brains.get(rt.member, BrainRecord()).session_for(thread)
        spec = self._spec(rt.member, chosen)
        session: Session | None = None
        version = instructions_version(INSTRUCTIONS)
        outdated = record.session_id is not None and record.session_instructions != version
        if outdated and not fresh:
            # The session was started under other instructions, skill or tools: do not resume it.
            rt.updated = True
            await self._report_updated_session(rt, thread=thread)
        if record.session_id is not None and not fresh and not outdated:
            try:
                session = await rt.driver.resume(record.session_id, spec)
            except Exception as exc:  # noqa: BLE001 - any failure to resume falls back to a new session
                log.warning("resuming the session of %s failed: %s", rt.member, exc)
                await self._report_lost_session(rt, str(exc), thread=thread)
        resumed = session is not None
        if session is None:
            session = await rt.driver.open(spec)
        rt.handle, rt.handle_key, rt.handle_thread, rt.resumed = session, key, thread, resumed
        if (
            record.session_id,
            record.session_model,
            record.session_effort,
            record.session_instructions,
        ) != (session.id, chosen.model, chosen.effort, version):
            vendor = brain_vendor(rt.member)
            seats = (
                held_missions(self._kernel.state, vendor, record.session_id)
                if record.session_id not in (None, session.id)
                else ()
            )
            if record.session_id is not None and record.session_id != session.id:
                rt.retired.add(record.session_id)
            started = BrainSessionStarted(
                member=rt.member,
                session_id=session.id,
                model=chosen.model,
                effort=chosen.effort,
                thread=thread,
                instructions=version,
            )
            # The reducer moves the seats the old session held to the new one (same event).
            await self._kernel.emit(typed_draft(started, actor=KernelActor()))
            if seats:
                await self._report_moved_seats(rt, seats, thread=thread)
        return session

    async def _report_moved_seats(
        self, rt: _Runtime, missions: tuple[MissionId, ...], *, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> None:
        listed = ", ".join(missions)
        text = (
            f"{_NAMES[rt.member]} 换了新会话, 旧会话持有的任务 {listed} 的指挥席位已经转到新会话; "
            "它仍是这些任务的总指挥, 席位随会话一起转过去了, 不需要再认领。"
        )
        info = ChatReportInfo(source_type="brain.seat_moved", status="info", summary=text)
        try:
            await self._chat.post_report(info, text, thread=thread)
        except Exception:
            log.exception("could not tell the chat that the seats of %s moved", rt.member)

    async def _report_updated_session(
        self, rt: _Runtime, *, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> None:
        text = (
            f"{_NAMES[rt.member]} 的系统说明或工具更新了, 已经开了一个新会话, "
            "之前的对话上下文没有带过来; 它会先查看任务状态。"
        )
        info = ChatReportInfo(source_type="brain.session_updated", status="info", summary=text)
        try:
            await self._chat.post_report(info, text, thread=thread)
        except Exception:
            log.exception("could not tell the chat that %s got a new session", rt.member)

    async def _report_lost_session(
        self, rt: _Runtime, reason: str, *, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> None:
        text = (
            f"{_NAMES[rt.member]} 之前的会话接不上了 ({_text_of(reason)}), "
            "已经开了一个新会话, 之前的对话上下文没有带过来。"
        )
        info = ChatReportInfo(source_type="brain.session_lost", status="warning", summary=text)
        try:
            await self._chat.post_report(info, text, thread=thread)
        except Exception:
            log.exception("could not tell the chat that %s lost its session", rt.member)

    async def _drop_session(self, rt: _Runtime) -> None:
        handle, rt.handle, rt.handle_key, rt.handle_thread, rt.resumed = (
            rt.handle,
            None,
            None,
            None,
            False,
        )
        if handle is not None:
            with suppress(Exception):
                await rt.driver.close(handle)

    # ------------------------------------------------------------------ attachments (CON-03)

    async def _attachments(self, rt: _Runtime, package: DeliveryPackage) -> tuple[str, ...]:
        rec = self._kernel.state.chat.thread(package.thread)
        cursor = rec.cursor(rt.member)
        current = rec.rounds.get(package.round)
        if current is not None:
            cursor = min(cursor, current.opener_seq - 1)  # a round sent again starts before it
        wanted = set(package.messages)

        def read() -> tuple[str, ...]:
            found: dict[str, None] = {}
            for event in self._kernel.events(cursor):
                if event.seq > package.upto_seq:
                    break
                if event.type is EventType.CHAT_MESSAGE:
                    payload = ChatMessage.model_validate(event.payload)
                    if payload.id in wanted:
                        found.update(dict.fromkeys(payload.attachments))
            return tuple(found)

        return await asyncio.to_thread(read)

    def _asks_user(self, rt: _Runtime) -> bool:
        """The brain's turn waits on a question about a tool that is on the user's table now."""
        vendor = brain_vendor(rt.member)
        return any(
            found.kind is ApprovalKind.TOOL_PERMISSION
            and found.status is ApprovalStatus.PENDING
            and found.deferred is None
            and found.tool_permission is not None
            and found.tool_permission.brain is vendor
            and found.tool_permission.thread == rt.answering_thread
            for found in self._kernel.state.approvals.values()
        )

    def presence(self) -> str:
        """Whether the user is here, as told at the head of every package (T-079)."""
        return presence_line(self._kernel.state)

    async def _agy_permission(self, params: Mapping[str, JsonValue]) -> bool:
        """Gemini's CLI asks to use a tool (``session/request_permission``): judged and, when
        the rules say so, put to the user. Anything unexpected is refused."""
        session = params.get("sessionId")
        if self._permissions is None or not isinstance(session, str) or not session:
            return False
        actor = BrainActor(vendor=Vendor.AGY, session=session)
        return (await self._permissions.ask_agy(actor, params)).allow

    async def _codex_permission(
        self,
        thread_id: str,
        method: str,
        params: Mapping[str, JsonValue],
        item: Mapping[str, JsonValue] | None,
    ) -> ApprovalVerdict:
        """Codex asks to run a command or write files (``untrusted``: it asks for everything):
        judged and, when the rules say so, put to the user. A refusal comes back with the
        reason, which the driver steers into the running turn right after the ``decline``; when
        that does not work, the reason goes to the brain as the follow-up after the turn."""
        permissions = self._permissions
        if permissions is None:
            return ApprovalVerdict(allow=False)
        actor = BrainActor(vendor=Vendor.CODEX, session=thread_id)
        answer = await permissions.ask_codex(actor, method, params, item)
        if answer.allow:
            return ApprovalVerdict(allow=True)
        thread = actor_thread(self._kernel.state, actor)
        if answer.message == STOPPED_MESSAGE or thread is None:
            return ApprovalVerdict(allow=False)

        def steered(ok: bool) -> None:  # noqa: FBT001
            if ok:  # the brain has the reason: no follow-up message is needed for it
                permissions.take_refusals(Vendor.CODEX, thread)

        note = f"[内核] 你刚才被拒绝的那一步没有执行。{answer.message}"
        return ApprovalVerdict(allow=False, note=note, steered=steered)

    def commander_line(self, member: ChatMember, thread: ThreadId) -> str:
        """The first line of a package: who commands this conversation's mission now, or none
        (T-075). Commanding is a state (holding the seat), told the same way to every brain."""
        state = self._kernel.state
        mission = thread_mission(state, thread)
        seat = None if mission is None else state.missions[mission].seat
        if mission is None or seat is None:
            return "[本对话的总指挥: 无]"
        holder = next((m for m in BRAINS if brain_vendor(m) is seat.holder.harness), None)
        who = (
            "你"
            if holder is member
            else _NAMES.get(holder, "另一个会话")
            if holder
            else "另一个会话"
        )
        return f"[本对话的总指挥: {who} (任务 {mission})]"

    async def _compose(
        self, rt: _Runtime, package: DeliveryPackage
    ) -> tuple[str, tuple[Path, ...]]:
        """The package as a turn: images go straight to a harness that takes them, every other
        attachment (and every image otherwise) is named by its project path (CON-03)."""
        direct = rt.driver.caps.direct_images is True
        images: list[Path] = []
        by_path: list[str] = []
        for relative in await self._attachments(rt, package):
            if direct and kind_of(relative, "") == "image":
                images.append(self._project / relative)
            else:
                by_path.append(relative)
        header = f"{self.commander_line(rt.member, package.thread)} {self.presence()}"
        text = f"{header}\n{package.text}"
        if by_path:
            listing = "\n".join(f"- {path}" for path in by_path)
            text = f"{text}\n\n附件(项目内的相对路径, 用你的读文件工具查看):\n{listing}"
        return text, tuple(images)
