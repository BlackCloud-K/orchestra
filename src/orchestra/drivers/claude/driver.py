"""Claude driver: one persistent stream-json ``claude`` process per session (EXE-03, EXE-08).

State changes are written as events first; outbound writes follow (ADR-04 spirit). The driver
reads no clock except through the injected :class:`Clock`, which only classifies errors.
A session id is chosen by the driver (``--session-id``), so it is known before the process has
said anything; ``session.started`` is emitted when the first ``system/init`` arrives.
"""

import asyncio
import contextlib
import json
import logging
import tempfile
import uuid
from collections.abc import AsyncGenerator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import JsonValue, ValidationError

from orchestra.drivers.base import (
    Capabilities,
    DriverEvent,
    ErrorEvent,
    ExecutionError,
    Progress,
    QuotaReading,
    QuotaUpdated,
    RateLimitError,
    Session,
    SessionSpec,
    SessionStarted,
    ToolStep,
    Turn,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)
from orchestra.drivers.caps import CLAUDE_CAPABILITIES
from orchestra.drivers.claude.errors import (
    ClaudeDriverError,
    ClaudeProcessExitedError,
    ClaudeRequestTimeoutError,
)
from orchestra.drivers.claude.launch import (
    CONTRACT_FILE_NAME,
    MCP_CONFIG_FILE_NAME,
    PREAUTH_FILE_NAME,
    SETTINGS_FILE_NAME,
    ClaudeCommand,
    LeanMode,
    build_argv,
    locate_claude,
    mcp_config_text,
    quota_argv,
)
from orchestra.drivers.claude.proc import ClaudeProc, ControlHandler
from orchestra.drivers.claude.protocol import (
    AssistantMessage,
    CommandLifecycle,
    InitInfo,
    InitMessage,
    PermissionDeniedMessage,
    RateLimitEvent,
    ResultMessage,
    StreamEvent,
    error_raw,
    init_info,
    input_text,
    reading_from_event,
    reading_from_usage,
    token_usage,
    tool_summary,
    user_message,
)
from orchestra.drivers.delegate import DENIED_REASON, DelegateObservation, short_action
from orchestra.drivers.mcp_names import claude_disallowed_tools
from orchestra.drivers.preauth import DelegateGrant, claude_settings
from orchestra.drivers.process import RawLineCallback, write_prompt_file
from orchestra.drivers.ratelimit import classify_error
from orchestra.drivers.winjob import JobObject
from orchestra.kernel.clock import Clock, SystemClock
from orchestra.schemas.common import TaskId, Vendor
from orchestra.schemas.personal import DeniedAction

logger = logging.getLogger(__name__)

DEFAULT_REQUEST_TIMEOUT = 30.0
DEFAULT_QUOTA_TIMEOUT = 60.0
DEFAULT_INTERRUPT_TIMEOUT = 10.0
DEFAULT_SHUTDOWN_GRACE = 5.0
DEFAULT_EVENT_QUEUE_SIZE = 1000
DEFAULT_STEER_RECEIPT_TIMEOUT = 5.0
DEFAULT_STEER_START_TIMEOUT = 15.0

LATE_LABEL = (
    "[迟到的回答：属于上一轮追加的消息，"  # noqa: RUF001 - Chinese label text
    "不是对之后问题的回答。 / Late answer to a message added to an "
    "earlier turn. It does not answer the question asked after it.]"
)
UNCERTAIN_LABEL = (
    "[归属不确定的回答：可能属于上一轮，"  # noqa: RUF001 - Chinese label text
    "未必回答之后的问题。 / Answer of uncertain origin: the CLI did not "
    "say which message it answers. It may belong to an earlier turn and may not answer the "
    "question asked after it.]"
)


class ClaudeSteerUnconfirmedError(ClaudeDriverError):
    """A member steer was written to stdin but the CLI never acknowledged it as queued.

    The text may or may not reach the model: the caller records the outcome as unknown and
    must not send it again.
    """


@dataclass(slots=True)
class _ActiveTurn:
    id: str
    interrupted: bool = False
    last_text: str = ""
    run_blocks: list[str] = field(default_factory=list[str])
    """Every text block of the current run, in order (used in member mode)."""
    streamed_chars: int = 0
    done: asyncio.Event = field(default_factory=asyncio.Event)
    commands: dict[str, str] = field(default_factory=dict[str, str])
    """Steer messages by uuid: ``written`` (no receipt yet), then the CLI's ``queued``,
    ``started`` and ``completed``."""
    queued: dict[str, asyncio.Event] = field(default_factory=dict[str, asyncio.Event])
    """Set when a steer's first receipt arrives, or when the turn ends."""
    deferred: ResultMessage | None = None
    """A result held back because a steer was still queued behind it: the CLI runs it next."""
    earlier_text: str = ""
    """The last text of the run whose result is held, kept when the next run starts."""
    earlier: list[str] = field(default_factory=list[str])
    """Answers of earlier runs in this turn. A steer queued behind a result is run by the CLI
    as a second run with its own result (live probe D, 2026-12-15), which may answer only the
    addition: the turn's answer keeps every run's."""
    guard: asyncio.TimerHandle | None = None
    """Ends the turn with the held result if the queued steer never starts."""
    opening: str = ""
    """uuid of the message that opened the turn: its receipts say when the CLI began the turn."""
    opening_state: str = "written"
    output_seen: bool = False
    """The turn's own run has produced output (text, a tool call, a stream chunk)."""
    late: list[str] = field(default_factory=list[str])
    """Labelled answers of an earlier turn's steers that arrived while this turn ran."""
    pre_late: list[str] = field(default_factory=list[str])
    """Labelled late answers held over from before this turn started."""

    def release(self) -> None:
        if self.guard is not None:
            self.guard.cancel()
            self.guard = None
        self.done.set()
        for event in self.queued.values():
            event.set()


@dataclass(slots=True)
class _SessionState:
    id: str
    spec: SessionSpec
    directory: Path
    contract_file: Path | None
    mcp_file: Path | None
    settings_file: Path | None
    started: bool
    preauth_file: Path | None = None
    """The session's pre-authorization (``--settings``, T-105), rewritten on every start."""
    queue: asyncio.Queue[DriverEvent | None] = field(
        default_factory=asyncio.Queue[DriverEvent | None]
    )
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    proc: ClaudeProc | None = None
    active: _ActiveTurn | None = None
    closed: bool = False
    announced: bool = False
    turn_count: int = 0
    receipts: bool = False
    """The CLI has sent a ``command_lifecycle``: a steer's ``queued`` receipt can be awaited."""
    init: InitInfo | None = None
    last_reading: QuotaReading | None = None
    limit_resets_at: datetime | None = None
    dropped_progress: int = 0
    resume_unproven: bool = False
    """Resumed, and no turn has produced output yet: an empty failed turn means the CLI could
    not resume the session id."""
    denied: dict[str, DeniedAction] = field(default_factory=dict[str, DeniedAction])
    """Refused tool calls by tool use id (T-093): ``permission_denied`` messages and the
    result's ``permission_denials`` name the same calls."""
    tool_inputs: dict[str, str] = field(default_factory=dict[str, str])
    """One-line summary of each tool call by id, to describe a refused one."""
    model_not_found: bool = False
    process_ended: bool = False
    """The process exited by itself while a turn ran (T-094)."""
    job: JobObject | None = None
    """The session's own job (``session_jobs``), closed with the session."""
    legacy: dict[str, str] = field(default_factory=dict[str, str])
    """Steers of finished turns the CLI had not completed (uuid -> ``queued``, ``started`` or
    ``completed``): their answers may still arrive and belong to no running turn."""
    late: list[str] = field(default_factory=list[str])
    """Labelled late answers that arrived while no turn ran, shown with the next turn."""
    late_text: str = ""
    """Text of a legacy run in progress (kept apart from the running turn's own text)."""


class ClaudeDriver:
    """Implements :class:`orchestra.drivers.base.Driver` on top of ``claude`` stream-json."""

    vendor: Vendor = Vendor.CLAUDE
    caps: Capabilities = CLAUDE_CAPABILITIES

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        command: ClaudeCommand | None = None,
        job: JobObject | None = None,
        runtime_dir: Path | None = None,
        lean: LeanMode | None = None,
        skip_permissions: bool = True,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        quota_timeout: float = DEFAULT_QUOTA_TIMEOUT,
        interrupt_timeout: float = DEFAULT_INTERRUPT_TIMEOUT,
        shutdown_grace: float = DEFAULT_SHUTDOWN_GRACE,
        quota_cwd: Path | None = None,
        event_queue_size: int = DEFAULT_EVENT_QUEUE_SIZE,
        id_factory: Callable[[], str] | None = None,
        blocked_mcp_servers: Sequence[str] = (),
        permission_prompts: str | None = None,
        session_jobs: bool | None = None,
        grant: DelegateGrant | None = None,
        control_handler: ControlHandler | None = None,
        member_mode: bool = False,
        steer_receipt_timeout: float = DEFAULT_STEER_RECEIPT_TIMEOUT,
        steer_start_timeout: float = DEFAULT_STEER_START_TIMEOUT,
    ) -> None:
        """``blocked_mcp_servers`` (T-088): MCP servers whose tools every session of this
        driver must not see, as registered (``orchestra``, ``plugin:<p>:<s>``); the others
        stay. See :func:`claude_disallowed_tools`.

        ``permission_prompts`` (T-093): passed as ``--permission-prompts`` on every start and
        resume. A personal delegate uses ``none`` with ``skip_permissions=False``: the user's
        own permission mode applies, and what it would ask for is refused and recorded.

        ``session_jobs`` (T-094): each session's process runs in a job of its own, closed when
        the session closes, so what a cancelled or finished session started ends with it, not
        only with the driver. The default is on for a delegate (``permission_prompts`` set).

        ``grant`` (T-105, COOP-16): a delegate's pre-authorization. Each start and resume of a
        session that is neither bare nor lean writes ``<runtime_dir>/<session>/preauth.json``
        (:func:`claude_settings` for the session's directory) and passes it with
        ``--settings``, plus ``--add-dir`` for each extra directory; the user's and the
        project's deny and ask rules still win. ``None`` or ``off`` adds nothing.

        ``control_handler`` (T-132): answers the ``can_use_tool`` requests the CLI sends when
        started with ``--permission-prompt-tool stdio``; without one they are refused."""
        if grant is not None and lean is not None:
            raise ValueError(
                "a pre-authorization grant is for delegate sessions, which run without lean "
                "mode; pass one or the other"
            )
        self._grant = grant if grant is not None and grant.active else None
        self._permission_prompts = permission_prompts
        self._control_handler = control_handler
        self._member_mode = member_mode
        self._session_jobs = (
            permission_prompts is not None if session_jobs is None else session_jobs
        )
        self._clock: Clock = clock or SystemClock()
        self._disallowed = claude_disallowed_tools(blocked_mcp_servers)
        self._command = command
        self._owns_job = job is None
        self._job = job if job is not None else JobObject()
        self._runtime_dir = runtime_dir or Path(tempfile.gettempdir()) / "orchestra-claude"
        self._lean = lean
        self._skip_permissions = skip_permissions
        self._request_timeout = request_timeout
        self._quota_timeout = quota_timeout
        self._interrupt_timeout = interrupt_timeout
        self._shutdown_grace = shutdown_grace
        self._quota_cwd = quota_cwd
        self._queue_size = event_queue_size
        self._steer_receipt_timeout = steer_receipt_timeout
        self._steer_start_timeout = steer_start_timeout
        self._new_id: Callable[[], str] = id_factory or (lambda: str(uuid.uuid4()))
        self._sessions: dict[str, _SessionState] = {}
        self._raw_sinks: dict[TaskId, RawLineCallback] = {}
        self._closed = False

    def attach_raw_sink(self, task: TaskId, sink: RawLineCallback) -> None:
        """Register a non-blocking callback receiving ``(stream, line)`` for ``task``."""
        self._raw_sinks[task] = sink

    def detach_raw_sink(self, task: TaskId) -> None:
        """Unregister the raw output callback for ``task``."""
        self._raw_sinks.pop(task, None)

    def _emit_raw(self, task: TaskId, stream: str, line: str) -> None:
        sink = self._raw_sinks.get(task)
        if sink is not None:
            sink(stream, line)

    # ------------------------------------------------------------------ session lifecycle

    async def open(self, spec: SessionSpec) -> Session:
        return await self._start(self._new_id(), spec, resume=False)

    async def resume(self, session_id: str, spec: SessionSpec) -> Session:
        return await self._start(session_id, spec, resume=True)

    async def _start(self, session_id: str, spec: SessionSpec, *, resume: bool) -> Session:
        if self._closed:
            raise ClaudeDriverError(
                "The Claude driver is closed. Create a new ClaudeDriver to continue."
            )
        prior = self._sessions.get(session_id)
        if prior is not None and not prior.closed:
            raise ClaudeDriverError(
                f"Claude session {session_id} is already open in this driver. Close the "
                "session before resuming it again."
            )
        directory = self._runtime_dir / session_id
        contract = None
        if spec.instructions:
            contract = write_prompt_file(directory, CONTRACT_FILE_NAME, spec.instructions)
        mcp_file = None
        if spec.bare:
            mcp_file = write_prompt_file(directory, MCP_CONFIG_FILE_NAME, mcp_config_text(None))
        elif self._lean is not None:
            mcp_file = write_prompt_file(
                directory,
                MCP_CONFIG_FILE_NAME,
                mcp_config_text(self._lean.kernel_mcp, *self._lean.extra_mcp),
            )
        settings = None
        if not spec.bare and self._lean is not None and self._lean.settings_json is not None:
            settings = write_prompt_file(directory, SETTINGS_FILE_NAME, self._lean.settings_json)
        preauth = None
        granted = claude_settings(self._grant, spec.worktree) if self._grant else None
        if granted is not None and not spec.bare:
            text = json.dumps(granted, ensure_ascii=False, indent=2) + "\n"
            preauth = write_prompt_file(directory, PREAUTH_FILE_NAME, text)
        state = _SessionState(
            session_id, spec, directory, contract, mcp_file, settings, started=resume
        )
        state.preauth_file = preauth
        state.resume_unproven = resume
        self._sessions[session_id] = state
        try:
            await self._spawn(state)
        except BaseException:
            self._sessions.pop(session_id, None)
            await self._close_state(state)
            raise
        return Session(id=session_id)

    async def close(self, s: Session) -> None:
        state = self._state(s)
        if state.closed and state.proc is None and state.job is None:
            return
        await self._close_state(state)

    async def aclose(self) -> None:
        """Close every session. The driver cannot be used afterwards."""
        self._closed = True
        try:
            for state in list(self._sessions.values()):
                if not state.closed or state.proc is not None or state.job is not None:
                    await self._close_state(state)
        finally:
            if self._owns_job:
                self._job.close()

    async def _close_state(self, state: _SessionState) -> None:
        state.closed = True
        self._end_turn(state)
        state.queue.put_nowait(None)
        proc, state.proc = state.proc, None
        job, state.job = state.job, None
        try:
            if proc is not None:
                await proc.stop(self._shutdown_grace)
        finally:
            if job is not None:
                job.close()

    # ------------------------------------------------------------------ turns

    async def send(self, s: Session, inp: TurnInput) -> Turn:
        state = self._state(s)
        if state.closed:
            raise ClaudeDriverError(
                f"Claude session {s.id} is closed. Open or resume it again to send a turn."
            )
        if state.active is not None:
            raise ClaudeDriverError(
                f"Turn {state.active.id} of session {s.id} is still running. Claude merges a "
                "message sent mid-turn into that turn: use steer() to add one, or wait for "
                "the turn to complete before send()."
            )
        async with state.lock:
            proc = state.proc
            if proc is None or not proc.alive:
                proc = await self._spawn(state)
        state.turn_count += 1
        turn = _ActiveTurn(id=f"turn-{state.turn_count:04d}", opening=str(uuid.uuid4()))
        state.active = turn
        self._emit(state, TurnStarted(turn=Turn(id=turn.id)))
        if state.late:
            turn.pre_late, state.late = state.late, []
            for block in turn.pre_late:
                self._emit(state, Progress(turn=Turn(id=turn.id), text=f"{block}\n\n"))
        try:
            await proc.send(user_message(input_text(inp), uuid=turn.opening))
        except ClaudeProcessExitedError:
            if state.active is turn:
                state.active = None
            raise
        state.started = True
        return Turn(id=turn.id)

    async def steer(self, s: Session, t: Turn, inp: TurnInput) -> bool:
        """Write ``inp`` into the running turn.

        A member session waits for the CLI's ``queued`` receipt and returns ``True`` only then;
        written but never acknowledged raises :class:`ClaudeSteerUnconfirmedError` (the caller
        records ``unknown`` and does not resend). Other sessions return ``True`` once written.
        """
        state = self._state(s)
        active, proc = state.active, state.proc
        if active is None or active.id != t.id or proc is None or not proc.alive:
            return False
        command = str(uuid.uuid4())
        active.commands[command] = "written"
        received = active.queued[command] = asyncio.Event()
        try:
            await proc.send(user_message(input_text(inp), uuid=command))
        except ClaudeProcessExitedError:
            active.commands.pop(command, None)
            active.queued.pop(command, None)
            return False
        if not self._member_mode:
            return True
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(received.wait(), self._steer_receipt_timeout)
        if active.commands.get(command, "written") == "written":
            active.commands[command] = "lost"
            raise ClaudeSteerUnconfirmedError(
                f"claude did not acknowledge the message added to turn {t.id} (no queued "
                "receipt: an older CLI, or the turn ended first). It may still reach the "
                "model; it was not sent again."
            )
        return True

    async def interrupt(self, s: Session, t: Turn) -> None:
        state = self._state(s)
        turn, proc = state.active, state.proc
        if turn is None or turn.id != t.id or proc is None or not proc.alive:
            logger.info("interrupt for finished turn %s ignored", t.id)
            return
        if self._member_mode and turn.interrupted:
            return
        turn.interrupted = True
        deferred, turn.deferred = turn.deferred, None
        if deferred is not None:
            # The turn's result is already in; only a queued message kept it open.
            self._finish_result(state, turn, deferred)
            return
        try:
            reply = await proc.request({"subtype": "interrupt"}, self._interrupt_timeout)
            if reply.ok:
                await asyncio.wait_for(turn.done.wait(), self._interrupt_timeout)
                if not self._member_mode or state.active is not turn:
                    return
            else:
                logger.warning("claude refused the interrupt (%s); ending the process", reply.error)
        except (ClaudeRequestTimeoutError, ClaudeProcessExitedError, TimeoutError):
            logger.warning("claude did not honour the interrupt in time; ending the process")
        if not self._member_mode or state.active is turn:
            await self._kill(state, proc, turn)

    async def _kill(self, state: _SessionState, proc: ClaudeProc, turn: _ActiveTurn) -> None:
        """End a process tree on purpose; the next send() resumes the session."""
        await proc.kill()
        if state.proc is proc:
            state.proc = None
            state.legacy.clear()
            state.late_text = ""
        if state.active is turn:
            self._end_turn(state)
            self._emit_interrupted(state, turn)

    # ------------------------------------------------------------------ quota and events

    async def read_quota(self) -> QuotaReading:
        for state in self._sessions.values():
            proc = state.proc
            if not state.closed and proc is not None and proc.alive:
                return await self._get_usage(proc, self._request_timeout)
        temp = await ClaudeProc.start(
            quota_argv(self._executable().argv),
            cwd=self._quota_cwd or Path(tempfile.gettempdir()),
            env=self._executable().env,
            job=self._job,
            on_message=lambda _proc, _message: None,
            on_exit=lambda _proc: None,
        )
        try:
            return await self._get_usage(temp, self._quota_timeout)
        finally:
            await temp.stop(self._shutdown_grace)

    @staticmethod
    async def _get_usage(proc: ClaudeProc, timeout_s: float) -> QuotaReading:
        reply = await proc.request({"subtype": "get_usage"}, timeout_s)
        limits = reply.body.get("rate_limits")
        if not reply.ok or not isinstance(limits, dict):
            raise ClaudeDriverError(
                "claude could not report usage "
                f"({reply.error or 'no rate limits in the response'}). The account may not be "
                "logged in with a subscription; run `claude` once in a terminal to check, "
                "then retry."
            )
        return reading_from_usage(limits)

    def events(self, s: Session) -> AsyncGenerator[DriverEvent]:
        return self._iterate(self._state(s))

    @staticmethod
    async def _iterate(state: _SessionState) -> AsyncGenerator[DriverEvent]:
        while True:
            event = await state.queue.get()
            if event is None:
                state.queue.put_nowait(None)
                return
            yield event

    # ------------------------------------------------------------------ diagnostics

    def init_info(self, s: Session) -> InitInfo | None:
        """What the latest ``system/init`` reported (MCP servers, skills); None before a turn."""
        return self._state(s).init

    def dropped_progress(self, s: Session) -> int:
        """How many ``progress`` events were dropped because the event queue was full."""
        return self._state(s).dropped_progress

    def process_pid(self, s: Session) -> int | None:
        proc = self._state(s).proc
        return proc.pid if proc is not None and proc.alive else None

    # ------------------------------------------------------------------ process handling

    def _state(self, s: Session) -> _SessionState:
        state = self._sessions.get(s.id)
        if state is None:
            raise ClaudeDriverError(
                f"Unknown Claude session {s.id}. Open it with open() or resume() on this "
                "driver first."
            )
        return state

    def _executable(self) -> ClaudeCommand:
        if self._command is None:
            self._command = locate_claude()
        return self._command

    async def _spawn(self, state: _SessionState) -> ClaudeProc:
        command = self._executable()
        argv = build_argv(
            command.argv,
            spec=state.spec,
            session_id=state.id,
            resume=state.started,
            contract_file=state.contract_file,
            mcp_file=state.mcp_file,
            settings_file=state.settings_file,
            lean=self._lean,
            skip_permissions=self._skip_permissions,
            disallowed_tools=self._disallowed,
            permission_prompts=self._permission_prompts,
            preauth_file=state.preauth_file,
            add_dirs=self._grant.extra_dirs if state.preauth_file and self._grant else (),
        )
        new_job: JobObject | None = None
        job = state.job or self._job
        if self._session_jobs and state.job is None:
            new_job = JobObject()
            job = new_job
        try:
            proc = await ClaudeProc.start(
                argv,
                cwd=state.spec.worktree,
                env={**command.env, **state.spec.env},
                job=job,
                on_message=lambda p, m: self._on_message(state, p, m),
                on_exit=lambda p: self._on_exit(state, p),
                on_control=self._control_handler,
                on_raw_line=lambda stream, line, task=state.spec.task: self._emit_raw(
                    task, stream, line
                ),
            )
        except BaseException:
            if new_job is not None:
                new_job.close()
            raise
        if new_job is not None:
            state.job = new_job
        state.proc = proc
        return proc

    def _on_exit(self, state: _SessionState, proc: ClaudeProc) -> None:
        if proc is not state.proc or state.closed:
            return
        turn = state.active
        if self._member_mode and turn is not None and turn.interrupted:
            # A broken stdout stream wakes interrupt(), but the process may still be alive.
            # Leave it attached until interrupt() has waited for it to exit.
            turn.done.set()
            return
        state.proc = None
        state.active = None
        state.legacy.clear()
        state.late_text = ""
        if turn is not None:
            turn.release()
            if turn.interrupted:
                return
            state.process_ended = True
        detail = proc.stderr_tail
        reason = (
            f"The claude process exited unexpectedly (exit code {proc.returncode})"
            f"{f'; stderr: {detail}' if detail else ''}. Retry the turn: the next send() "
            "starts a new process and resumes the session."
        )
        error: RateLimitError | ExecutionError = ExecutionError(category="transient", raw=reason)
        if detail:
            classified = classify_error(detail, now=self._clock.now()).error
            if isinstance(classified, RateLimitError):
                error = classified
        self._emit(
            state,
            ErrorEvent(turn=Turn(id=turn.id) if turn is not None else None, error=error),
        )

    @staticmethod
    def _end_turn(state: _SessionState) -> None:
        turn, state.active = state.active, None
        if turn is not None:
            turn.release()

    # ------------------------------------------------------------------ messages

    def _on_message(
        self, state: _SessionState, proc: ClaudeProc, message: dict[str, JsonValue]
    ) -> None:
        if proc is not state.proc or state.closed:
            return
        kind = message.get("type")
        subtype = message.get("subtype")
        if kind == "system" and subtype == "init":
            self._on_init(state, message)
        elif kind == "assistant":
            self._on_assistant(state, message)
        elif kind == "result":
            self._on_result(state, message)
        elif kind == "command_lifecycle":
            self._on_lifecycle(state, message)
        elif kind == "rate_limit_event":
            self._on_rate_limit(state, message)
        elif kind == "system" and subtype == "permission_denied":
            self._on_denied(state, message)
        elif kind == "stream_event" and self._member_mode:
            self._on_stream(state, message)
        # user (tool results) and other system notices are not needed.

    @staticmethod
    def _parse[
        M: (
            InitMessage,
            AssistantMessage,
            ResultMessage,
            RateLimitEvent,
            PermissionDeniedMessage,
            StreamEvent,
            CommandLifecycle,
        )
    ](model: type[M], message: dict[str, JsonValue]) -> M | None:
        try:
            return model.model_validate(message)
        except ValidationError:
            logger.warning("ignoring a malformed %s message", model.__name__, exc_info=True)
            return None

    def _on_init(self, state: _SessionState, message: dict[str, JsonValue]) -> None:
        init = self._parse(InitMessage, message)
        if init is None:
            return
        state.init = init_info(init)
        if init.session_id and init.session_id != state.id:
            logger.warning("claude reports session %s, expected %s", init.session_id, state.id)
        if not state.announced:
            state.announced = True
            self._emit(state, SessionStarted(session=Session(id=state.id)))

    def _on_stream(self, state: _SessionState, message: dict[str, JsonValue]) -> None:
        turn = state.active
        chunk = self._parse(StreamEvent, message)
        if turn is None or chunk is None or chunk.parent_tool_use_id is not None:
            return
        if self._legacy_running(state, turn):
            return
        turn.output_seen = True
        if chunk.event.type in ("message_start", "content_block_start"):
            turn.streamed_chars = 0
        delta = chunk.event.delta
        if (
            chunk.event.type == "content_block_delta"
            and delta is not None
            and delta.type == "text_delta"
            and delta.text
        ):
            turn.streamed_chars += len(delta.text)
            state.resume_unproven = False
            self._emit(state, Progress(turn=Turn(id=turn.id), text=delta.text))

    def _on_assistant(self, state: _SessionState, message: dict[str, JsonValue]) -> None:
        parsed = self._parse(AssistantMessage, message)
        turn = state.active
        if parsed is None:
            return
        if self._legacy_running(state, turn):
            # The CLI is running a steer of an earlier turn: its text is not this turn's.
            for block in parsed.message.content:
                if block.type == "text" and block.text and parsed.parent_tool_use_id is None:
                    state.late_text = block.text
            return
        if turn is None:
            return
        turn.output_seen = True
        for block in parsed.message.content:
            if block.type == "text" and block.text and parsed.parent_tool_use_id is None:
                turn.last_text = block.text
                turn.run_blocks.append(block.text)
                state.resume_unproven = False
                remaining = block.text[turn.streamed_chars :]
                turn.streamed_chars = 0
                if remaining:
                    self._emit(state, Progress(turn=Turn(id=turn.id), text=remaining))
            elif block.type == "tool_use":
                state.resume_unproven = False
                if block.id:
                    state.tool_inputs[block.id] = tool_summary(block.input)
                step = ToolStep(
                    turn=Turn(id=turn.id),
                    name=block.name or "?",
                    summary=tool_summary(block.input),
                )
                self._emit(state, step)

    def _on_result(self, state: _SessionState, message: dict[str, JsonValue]) -> None:
        result = self._parse(ResultMessage, message)
        turn = state.active
        if result is None:
            return
        if self._is_late(state, turn):
            self._take_late(state, turn, result)
            return
        if turn is None:
            logger.info("ignoring a result with no active turn (an extra result after a steer?)")
            return
        if not turn.interrupted and self._awaiting(state, turn, ("queued", "written")):
            # A message added mid-turn is queued behind this result: the CLI answers it with a
            # result of its own, in this turn. Hold this one until that has happened. A result
            # already held is an earlier run's answer: keep it, never overwrite it.
            self._keep_held(turn)
            turn.deferred = result
            turn.earlier_text = self._run_text(turn)
            if turn.guard is None:
                turn.guard = asyncio.get_running_loop().call_later(
                    self._steer_start_timeout, self._end_unstarted, state, turn
                )
            return
        # This result may answer a steer that ran after the held one: keep both answers.
        self._keep_held(turn)
        self._finish_result(state, turn, result)

    def _run_text(self, turn: _ActiveTurn) -> str:
        """The text of the current run: every block for a member, the last one otherwise."""
        if self._member_mode and turn.run_blocks:
            return "\n\n".join(turn.run_blocks)
        return turn.last_text

    def _keep_held(self, turn: _ActiveTurn) -> None:
        held, turn.deferred = turn.deferred, None
        if held is not None:
            member = self._member_mode and bool(turn.earlier_text)
            if member or held.result is None:
                turn.earlier.append(turn.earlier_text)
            else:
                turn.earlier.append(held.result)

    @staticmethod
    def _legacy_running(state: _SessionState, turn: _ActiveTurn | None) -> bool:
        """The CLI reported a steer of an earlier turn as started and the current turn (if any)
        has not started: what arrives now belongs to that steer."""
        if not state.receipts or (turn is not None and turn.opening_state != "written"):
            return False
        return any(v == "started" for v in state.legacy.values())

    def _is_late(self, state: _SessionState, turn: _ActiveTurn | None) -> bool:
        """Whether a result belongs to a steer of an earlier turn rather than to ``turn``.

        Decided from receipts and order only: a steer of a finished turn is still pending, and
        the current turn (if any) has shown no sign of having begun.
        """
        if not state.receipts or not state.legacy:
            return False
        if turn is None:
            return True
        return turn.opening_state == "written" and not turn.output_seen

    def _take_late(
        self, state: _SessionState, turn: _ActiveTurn | None, result: ResultMessage
    ) -> None:
        """Label a late answer and hand it to the user; it never ends or answers a turn."""
        order = {"started": 0, "completed": 1, "queued": 2}
        key = min(state.legacy, key=lambda u: order.get(state.legacy[u], 3))
        label = UNCERTAIN_LABEL if state.legacy.pop(key) == "queued" else LATE_LABEL
        words = result.result if result.result is not None else state.late_text
        state.late_text = ""
        if result.is_error or result.subtype.startswith("error"):
            words = f"{words or ''}\n(that run ended with {result.subtype or 'an error'})".strip()
        block = f"{label}\n\n{words or '(no text)'}"
        logger.warning("late result of an earlier steer kept as a labelled notice (%s)", label[:12])
        if turn is None:
            state.late.append(block)
            return
        turn.late.append(block)
        self._emit(state, Progress(turn=Turn(id=turn.id), text=f"\n\n{block}"))

    def _end_unstarted(self, state: _SessionState, turn: _ActiveTurn) -> None:
        """A steer was acknowledged as queued but the CLI never started it: end the turn with
        the result already in hand rather than wait for ever (the steer stays recorded as
        injected; the CLI may still answer it after this turn: that answer is kept as a labelled
        late answer, see :meth:`_take_late`)."""
        turn.guard = None
        held = turn.deferred
        if held is None or state.active is not turn:
            return
        if self._awaiting(state, turn, ("started",)):
            return
        logger.warning("claude never started the message added to turn %s; ending it", turn.id)
        turn.deferred = None
        self._finish_result(state, turn, held)

    def _on_lifecycle(self, state: _SessionState, message: dict[str, JsonValue]) -> None:
        receipt = self._parse(CommandLifecycle, message)
        if receipt is None:
            return
        state.receipts = True
        turn = state.active
        if receipt.command_uuid in state.legacy:
            state.legacy[receipt.command_uuid] = receipt.state
            return
        if turn is not None and receipt.command_uuid == turn.opening:
            turn.opening_state = receipt.state
            if receipt.state == "started":
                # The CLI runs messages one at a time: an earlier steer that has completed has
                # already given its answer, and one never started will not run before this.
                for key in [k for k, v in state.legacy.items() if v == "completed"]:
                    del state.legacy[key]
            return
        if turn is None or receipt.command_uuid not in turn.commands:
            return
        turn.commands[receipt.command_uuid] = receipt.state
        turn.queued[receipt.command_uuid].set()
        held = turn.deferred
        if held is not None and receipt.state == "started":
            if turn.guard is not None:
                turn.guard.cancel()
                turn.guard = None
            turn.earlier_text = self._run_text(turn)
            turn.run_blocks = []
            self._emit(state, Progress(turn=Turn(id=turn.id), text="\n\n"))
        if held is not None and not self._awaiting(state, turn, ("queued", "started", "written")):
            turn.deferred = None
            self._finish_result(state, turn, held)

    @staticmethod
    def _awaiting(state: _SessionState, turn: _ActiveTurn, states: tuple[str, ...]) -> bool:
        """Whether a steer of the turn is in one of ``states``. ``written`` only counts once
        the CLI is known to send receipts; an unacknowledged one (``lost``) never does."""
        return any(
            v in states and (v != "written" or state.receipts) for v in turn.commands.values()
        )

    def _finish_result(
        self, state: _SessionState, turn: _ActiveTurn, result: ResultMessage
    ) -> None:
        state.active = None
        turn.release()
        for command, value in turn.commands.items():
            if value in ("queued", "started"):
                state.legacy[command] = value
        for denial in result.permission_denials:
            summary = tool_summary(denial.tool_input) or state.tool_inputs.get(denial.tool_use_id)
            self._record_denial(state, denial.tool_use_id, denial.tool_name, summary)
        if turn.interrupted:
            state.late = [*turn.pre_late, *turn.late, *state.late]
            self._emit_interrupted(state, turn)
            return
        if result.is_error and str(result.api_error_status) == "404":
            state.model_not_found = True
        if result.is_error or result.subtype.startswith("error"):
            state.late = [*turn.pre_late, *turn.late, *state.late]
            self._emit(state, self._error_event(state, turn, result))
            return
        state.resume_unproven = False
        if self._member_mode and turn.run_blocks:
            text = "\n\n".join(turn.run_blocks)
        else:
            text = result.result if result.result is not None else turn.last_text
        text = "\n\n".join([*turn.pre_late, *(t for t in turn.earlier if t), text, *turn.late])
        self._emit(
            state,
            TurnCompleted(turn=Turn(id=turn.id), text=text, usage=token_usage(result.usage)),
        )

    def _emit_interrupted(self, state: _SessionState, turn: _ActiveTurn) -> None:
        if self._member_mode:
            # The input might still be unconfirmed. An interrupted turn is not a successful
            # result and must not advance the delivery cursor merely because it ended.
            self._emit(
                state,
                ErrorEvent(
                    turn=Turn(id=turn.id),
                    error=ExecutionError(category="transient", raw="Claude ended the stopped turn"),
                ),
            )

    def _on_denied(self, state: _SessionState, message: dict[str, JsonValue]) -> None:
        denied = self._parse(PermissionDeniedMessage, message)
        if denied is not None:
            summary = state.tool_inputs.get(denied.tool_use_id)
            self._record_denial(state, denied.tool_use_id, denied.tool_name, summary)

    @staticmethod
    def _record_denial(
        state: _SessionState, tool_use_id: str, tool_name: str, summary: str | None
    ) -> None:
        key = tool_use_id or f"#{len(state.denied)}"
        if key in state.denied:
            return
        name = tool_name or "a tool"
        action = short_action(f"{name}: {summary}" if summary else name)
        state.denied[key] = DeniedAction(action=action, reason=DENIED_REASON)
        logger.info("claude refused a %s call of a delegate session", name)

    async def observe(self, s: Session, *, final: bool) -> DelegateObservation:
        """What a delegate session was refused, the model ``system/init`` reported and the
        process running it (T-093)."""
        state = self._state(s)
        return DelegateObservation(
            denied=tuple(state.denied.values()),
            model=state.init.model if state.init is not None and state.init.model else None,
            model_not_found=state.model_not_found,
            pid=self.process_pid(s),
            process_ended=state.process_ended,
        )

    def _error_event(
        self, state: _SessionState, turn: _ActiveTurn, result: ResultMessage
    ) -> ErrorEvent:
        now = self._clock.now()
        classified = classify_error(error_raw(result), now=now)
        error = classified.error
        known = state.limit_resets_at
        if classified.estimated and known is not None and known > now:
            error = RateLimitError(resets_at=known, raw=error.raw)
        if (
            state.resume_unproven
            and isinstance(error, ExecutionError)
            and result.subtype == "error_during_execution"
            and not result.num_turns
            and not (result.result or "").strip()
            and not turn.last_text
        ):
            # `claude --resume <id>` fails after start-up, not at open: the CLI answers the first
            # message with an empty error result (zero turns) and a new session id.
            detail = self._stderr_of(state)
            suffix = f" (stderr: {detail})" if detail else ""
            raw = f"{error.raw}; the session could not be resumed{suffix}"
            error = ExecutionError(category=error.category, raw=raw, resume_failed=True)
        return ErrorEvent(turn=Turn(id=turn.id), error=error)

    @staticmethod
    def _stderr_of(state: _SessionState) -> str:
        return state.proc.stderr_tail if state.proc is not None else ""

    def _on_rate_limit(self, state: _SessionState, message: dict[str, JsonValue]) -> None:
        event = self._parse(RateLimitEvent, message)
        if event is None:
            return
        info = event.rate_limit_info
        if info.status != "allowed" and info.resets_at is not None:
            state.limit_resets_at = datetime.fromtimestamp(info.resets_at, UTC)
        reading = reading_from_event(info)
        if not reading.windows or reading == state.last_reading:
            return
        state.last_reading = reading
        self._emit(state, QuotaUpdated(reading=reading))

    # ------------------------------------------------------------------ event queue

    def _emit(self, state: _SessionState, event: DriverEvent) -> None:
        """Queue an event. Only ``Progress`` is dropped when the queue is full."""
        if isinstance(event, Progress) and state.queue.qsize() >= self._queue_size:
            state.dropped_progress += 1
            return
        state.queue.put_nowait(event)
