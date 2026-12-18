"""Codex driver: one shared ``codex app-server``, one thread per session (EXE-01, EXE-02).

State changes are written as events first; outbound JSON-RPC calls follow (ADR-04 spirit). The
driver reads no clock except through the injected :class:`Clock`, which only classifies errors.
"""

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import JsonValue, TypeAdapter, ValidationError

from orchestra.drivers.base import (
    Capabilities,
    DriverEvent,
    ErrorEvent,
    ExecutionError,
    Progress,
    QuotaReading,
    QuotaUpdated,
    QuotaWindow,
    RateLimitError,
    Session,
    SessionSpec,
    SessionStarted,
    TokenUsage,
    ToolStep,
    Turn,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)
from orchestra.drivers.caps import CODEX_CAPABILITIES
from orchestra.drivers.codex.approvals import (
    ACCEPT,
    APPROVAL_METHODS,
    DECLINE,
    ELICITATION_REQUEST,
    FILE_CHANGE_APPROVAL,
    MEMBER_REQUEST_METHODS,
    ApprovalHandler,
    ApprovalVerdict,
    member_approval_prompt,
)
from orchestra.drivers.codex.classify import classify_turn_error, error_kind
from orchestra.drivers.codex.errors import (
    AppServerExitedError,
    CodexDriverError,
    RequestTimeoutError,
    RpcError,
)
from orchestra.drivers.codex.launch import CodexCommand, locate_codex
from orchestra.drivers.codex.protocol import (
    DeltaNotice,
    ErrorNotice,
    ItemNotice,
    JsonObject,
    KernelMcpServer,
    LimitsNotice,
    McpStartupNotice,
    ProtocolModel,
    RateLimitSnapshot,
    RateLimitsResult,
    ThreadItem,
    ThreadReadResult,
    ThreadResult,
    TokenUsageNotice,
    TurnNotice,
    TurnResult,
    thread_params,
    turn_start_params,
    user_input,
)
from orchestra.drivers.codex.server import AppServer, ServerReply
from orchestra.drivers.delegate import DENIED_REASON, DelegateObservation, short_action
from orchestra.drivers.delegate_env import delegate_server_env
from orchestra.drivers.mcp_names import orchestra_servers
from orchestra.drivers.member import ApprovalPrompt, MemberApproval, ask_or_refuse
from orchestra.drivers.preauth import (
    CodexGrant,
    DelegateGrant,
    codex_thread_grant,
    codex_user_limits,
)
from orchestra.drivers.process import RawLineCallback
from orchestra.drivers.winjob import JobObject
from orchestra.kernel.clock import Clock, SystemClock
from orchestra.schemas.common import TaskId, Vendor
from orchestra.schemas.config import mcp_server_key
from orchestra.schemas.personal import DeniedAction

logger = logging.getLogger(__name__)
JsonObjectAdapter = TypeAdapter(JsonObject)

DEFAULT_REQUEST_TIMEOUT = 60.0
DEFAULT_STARTUP_TIMEOUT = 30.0
DEFAULT_EVENT_QUEUE_SIZE = 1000
SUMMARY_LIMIT = 200
APPROVAL_ANSWER_WAIT = 5.0
MCP_READY_TIMEOUT = 30.0
MODEL_NOT_FOUND = "modelNotFound"
"""Longest a first turn waits for the kernel's MCP server once Codex said it is starting."""
CLIENT_INFO: dict[str, JsonValue] = {"name": "orchestra", "title": "Orchestra", "version": "0"}

_TOOL_ITEMS = frozenset(
    {"commandExecution", "fileChange", "mcpToolCall", "dynamicToolCall", "webSearch"}
)


@dataclass(slots=True)
class _Usage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


@dataclass(eq=False, slots=True)
class _Approval:
    """One approval request of the server that has not been answered yet."""

    thread_id: str
    forced: asyncio.Future[None] = field(default_factory=asyncio.Future[None])
    """Set to answer ``decline`` at once (the turn is stopped, the session closed, the process
    gone)."""
    answered: asyncio.Event = field(default_factory=asyncio.Event)
    """Set once the answer has been written to the server."""


@dataclass(slots=True)
class _SessionState:
    spec: SessionSpec
    instruction_sources: tuple[str, ...] = ()
    queue: asyncio.Queue[DriverEvent | None] = field(
        default_factory=asyncio.Queue[DriverEvent | None]
    )
    active_turn: str | None = None
    closed: bool = False
    usage: dict[str, _Usage] = field(default_factory=dict[str, _Usage])
    deltas: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    final_text: dict[str, str] = field(default_factory=dict[str, str])
    messages: dict[str, list[str]] = field(default_factory=dict[str, list[str]])
    """Every completed agent message of a turn, in order (a member shows all of them)."""
    errored: set[str] = field(default_factory=set[str])
    mcp_status: dict[str, str] = field(default_factory=dict[str, str])
    mcp_changed: asyncio.Event = field(default_factory=asyncio.Event)
    sent: bool = False
    """A turn was started on the thread: the kernel's MCP server is only waited for once."""
    pending_text: dict[tuple[str, str], list[str]] = field(
        default_factory=dict[tuple[str, str], list[str]]
    )
    """Deltas of each agent message (by turn and item) not yet given as progress: the text is
    given whole when the message ends, as the other drivers give a text block."""
    dropped_progress: int = 0
    file_changes: dict[str, JsonObject] = field(default_factory=dict[str, JsonObject])
    """``fileChange`` items by id, as ``item/started`` announced them: their approval request
    carries no path."""
    approvals: set[_Approval] = field(default_factory=set[_Approval])
    denied: list[DeniedAction] = field(default_factory=list[DeniedAction])
    """What a delegate thread was refused (T-093), in order."""
    model_not_found: bool = False
    process_ended: bool = False
    """The app-server ended (or was restarted) while a turn of the thread ran (T-094)."""
    unconfirmed_stop: bool = False
    """Local session closed while its turn was still active on a shared server."""
    grant: CodexGrant | None = None
    """The pre-authorization the thread was opened or resumed with (T-105); sent again when
    a new app-server resumes the thread."""

    def forget(self, turn_id: str) -> None:
        self.usage.pop(turn_id, None)
        self.deltas.pop(turn_id, None)
        for key in [k for k in self.pending_text if k[0] == turn_id]:
            del self.pending_text[key]
        self.final_text.pop(turn_id, None)
        self.messages.pop(turn_id, None)
        self.errored.discard(turn_id)


def _short(text: str) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= SUMMARY_LIMIT else one_line[: SUMMARY_LIMIT - 3] + "..."


def _tool_name_and_detail(item: ThreadItem) -> tuple[str, str]:
    match item.type:
        case "commandExecution":
            return "command", item.command or ""
        case "fileChange":
            return "file_change", f"{len(item.changes or [])} file(s)"
        case "mcpToolCall":
            return f"mcp:{item.server or '?'}/{item.tool or '?'}", item.tool or ""
        case "dynamicToolCall":
            return f"tool:{item.tool or '?'}", item.tool or ""
        case _:
            return "web_search", item.query or ""


def _tool_summary(item: ThreadItem, detail: str, *, completed: bool) -> str:
    if not completed:
        return _short(f"started: {detail}")
    status = item.status or "completed"
    if item.exit_code is not None:
        status += f" (exit {item.exit_code})"
    summary = f"{status}: {detail}"
    if isinstance(item.error, dict):
        message = item.error.get("message")
        if isinstance(message, str):
            summary += f" - {message}"
    return _short(summary)


def _change_paths(item: JsonObject | None) -> list[str]:
    changes = item.get("changes") if item is not None else None
    if not isinstance(changes, list):
        return []
    return [str(c["path"]) for c in changes if isinstance(c, dict) and c.get("path")]


def _command_text(command: JsonValue) -> str:
    if isinstance(command, str):
        return command
    if isinstance(command, list):
        return " ".join(str(part) for part in command)
    return ""


def _denied_action(method: str, params: Mapping[str, JsonValue], state: _SessionState) -> str:
    """A one-line description of a refused request: the command, the files, the MCP tool."""
    if method == FILE_CHANGE_APPROVAL:
        item_id = params.get("itemId")
        item = state.file_changes.get(item_id) if isinstance(item_id, str) else None
        paths = _change_paths(item)
        return short_action("file change: " + (", ".join(paths) or "(paths not reported)"))
    if method in APPROVAL_METHODS:
        text = _command_text(params.get("command"))
        return short_action("command: " + (text or "(not reported)"))
    if method == ELICITATION_REQUEST:
        meta = params.get("_meta")
        tool = meta.get("tool_name") if isinstance(meta, dict) else None
        server = params.get("serverName")
        name = "/".join(x for x in (server, tool) if isinstance(x, str) and x)
        return short_action("MCP tool: " + (name or "(not reported)"))
    return short_action(f"server request: {method}")


def _extract_thread_id(line: str) -> str | None:
    try:
        parsed = JsonObjectAdapter.validate_json(line)
    except ValidationError:
        return None
    params = parsed.get("params")
    if isinstance(params, dict):
        tid = params.get("threadId")
        if isinstance(tid, str):
            return tid
        thread = params.get("thread")
        if isinstance(thread, dict):
            nested = thread.get("id")
            if isinstance(nested, str):
                return nested
    return None


def _reading(snapshot: RateLimitSnapshot) -> QuotaReading:
    """Primary (5 hour) and secondary (weekly) windows; names match ``reserve_pct`` keys."""
    windows: list[QuotaWindow] = []
    for name, window in (("five_hour", snapshot.primary), ("weekly", snapshot.secondary)):
        if window is None:
            continue
        resets = (
            datetime.fromtimestamp(window.resets_at, UTC) if window.resets_at is not None else None
        )
        percent = min(max(window.used_percent, 0), 100)
        windows.append(QuotaWindow(name=name, used_percent=percent, resets_at=resets))
    return QuotaReading(windows=tuple(windows))


class CodexDriver:
    """Implements :class:`orchestra.drivers.base.Driver` on top of ``codex app-server``."""

    vendor: Vendor = Vendor.CODEX
    caps: Capabilities = CODEX_CAPABILITIES

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        command: CodexCommand | None = None,
        job: JobObject | None = None,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
        kernel_mcp: KernelMcpServer | None = None,
        disabled_mcp_servers: Sequence[str] = (),
        disable_user_mcp: bool = False,
        server_cwd: Path | None = None,
        event_queue_size: int = DEFAULT_EVENT_QUEUE_SIZE,
        brain: bool = False,
        mcp_grace: float = 0.0,
        approve_mcp: Sequence[str] = (),
        block_orchestra_mcp: bool = False,
        delegate: bool = False,
        grant: DelegateGrant | None = None,
        member_approval: MemberApproval | None = None,
    ) -> None:
        """``block_orchestra_mcp`` (T-088, COOP-07): switch off, in every thread, each server of
        the user's Codex config that :func:`orchestra_servers` judges to be Orchestra's, under
        whatever name it is registered; the user's other servers stay as configured.

        ``delegate`` (T-093): the threads of personal delegates. ``on-request`` in
        ``workspace-write``; every command and file approval is answered ``decline``, every MCP
        tool approval (``mcpServer/elicitation/request``) ``{"action": "decline"}``, any other
        server request is rejected, and each is recorded for :meth:`observe`.

        ``grant`` (T-105, COOP-16): the delegates' pre-authorization. Before every
        ``thread/start`` and ``thread/resume`` the user's configuration is read again
        (``config/read``) and the grant is applied only where it does not loosen it
        (:func:`codex_thread_grant`); turns then carry no ``sandboxPolicy``. ``None`` or
        ``off``: threads are started as before."""
        if delegate and brain:
            raise ValueError("a Codex driver hosts either a chat brain or delegates, not both")
        if grant is not None and not delegate and member_approval is None:
            raise ValueError("a pre-authorization grant is for delegate or member threads only")
        if member_approval is not None and (
            brain or delegate or block_orchestra_mcp or disable_user_mcp
        ):
            raise ValueError(
                "a Codex member driver cannot be combined with brain, delegate, or MCP "
                "blocking modes (a member may carry a grant, T-158)"
            )
        self._delegate = delegate
        self._grant = grant if grant is not None and grant.active else None
        self._member_approval: MemberApproval | None = member_approval
        self._member_mcp_checked = False
        self._clock: Clock = clock or SystemClock()
        self._block_orchestra = block_orchestra_mcp
        self._orchestra_read = False
        self._command = command
        self._owns_job = job is None
        self._job = job if job is not None else JobObject()
        self._request_timeout = request_timeout
        self._startup_timeout = startup_timeout
        self._kernel_mcp = kernel_mcp
        self._disabled_mcp = tuple(disabled_mcp_servers)
        self._disable_user_mcp = disable_user_mcp
        self._user_mcp_read = False
        self._approve_mcp = tuple(approve_mcp)
        self._approved_mcp: tuple[str, ...] = ()
        self._approved_read = False
        self._server_cwd = server_cwd
        self._queue_size = event_queue_size
        self._server: AppServer | None = None
        self._server_job: JobObject | None = None
        """T-094: a delegate driver's app-server and everything it starts live in a job of
        their own, closed when that server stops, so a command a delegate left running ends
        with its server and not only when the service stops."""
        self._lock = asyncio.Lock()
        self._mcp_init_lock = asyncio.Lock()
        self._sessions: dict[str, _SessionState] = {}
        self._raw_sinks: dict[TaskId, RawLineCallback] = {}
        self._limits: RateLimitSnapshot | None = None
        self._last_reading: QuotaReading | None = None
        self._closed = False
        self._brain = brain
        self._mcp_grace = mcp_grace
        self._early_mcp: dict[str, dict[str, str]] = {}
        self._approval_handler: ApprovalHandler | None = None

    def set_approval_handler(self, handler: ApprovalHandler | None) -> None:
        """Decide the approval requests of a chat brain's threads (T-083). Without a handler
        they are declined."""
        self._approval_handler = handler

    def attach_raw_sink(self, task: TaskId, sink: RawLineCallback) -> None:
        """Register a non-blocking callback receiving ``(stream, line)`` for ``task``."""
        self._raw_sinks[task] = sink

    def detach_raw_sink(self, task: TaskId) -> None:
        """Unregister the raw output callback for ``task``."""
        self._raw_sinks.pop(task, None)

    def _emit_raw(self, stream: str, line: str) -> None:
        if not self._raw_sinks:
            return
        if stream == "stderr":
            for sink in list(self._raw_sinks.values()):
                sink(stream, line)
            return
        thread_id = _extract_thread_id(line)
        if thread_id is not None and thread_id in self._sessions:
            sink = self._raw_sinks.get(self._sessions[thread_id].spec.task)
            if sink is not None:
                sink(stream, line)
            return
        if len(self._raw_sinks) == 1:
            next(iter(self._raw_sinks.values()))(stream, line)

    # ------------------------------------------------------------------ session lifecycle

    async def _initialize_mcp_overrides(self) -> None:
        # All threads must wait for the overrides before building their RPC parameters.
        async with self._mcp_init_lock:
            await self._exclude_user_mcp()
            await self._block_orchestra_mcp()
            await self._approve_user_mcp()
            await self._dedupe_member_orchestra_mcp()

    async def _dedupe_member_orchestra_mcp(self) -> None:
        """Member mode (T-157, PCH-11): the thread's ``orchestra`` is always ``kernel_mcp``, the
        entry of the service that hosts the member. A thread-level ``mcp_servers.<name>`` takes
        over a user entry of the same name (P0-3); every other Orchestra server in the user's
        configuration (another name or case, the engineering one) is switched off for the
        thread, so the member sees exactly one."""
        if self._member_approval is None or self._kernel_mcp is None or self._member_mcp_checked:
            return
        keep = self._kernel_mcp.name
        others = {n for n in orchestra_servers(await self._configured_mcp_entries()) if n != keep}
        self._disabled_mcp = tuple(sorted(set(self._disabled_mcp) | others))
        self._member_mcp_checked = True

    async def _exclude_user_mcp(self) -> None:
        """Lean mode (EXE-08): switch off every MCP server from the user's Codex config, once.

        The names come from ``config/read``, which lists servers without starting them; the
        kernel's own server stays on.
        """
        if not self._disable_user_mcp or self._user_mcp_read:
            return
        keep = self._kernel_mcp.name if self._kernel_mcp is not None else None
        names = {name for name in await self.configured_mcp_servers() if name != keep}
        self._disabled_mcp = tuple(sorted(set(self._disabled_mcp) | names))
        self._user_mcp_read = True

    async def _block_orchestra_mcp(self) -> None:
        """Add the user's Orchestra servers to the switched-off ones, once (``config/read``
        lists them without starting them). The kernel's own server, if any, stays on."""
        if not self._block_orchestra or self._orchestra_read:
            return
        keep = self._kernel_mcp.name if self._kernel_mcp is not None else None
        names = {n for n in orchestra_servers(await self._configured_mcp_entries()) if n != keep}
        self._disabled_mcp = tuple(sorted(set(self._disabled_mcp) | names))
        self._orchestra_read = True

    async def _approve_user_mcp(self) -> None:
        """T-084: the servers of the user's Codex config that ``approve_mcp`` names (by
        :func:`mcp_server_key`) get ``default_tools_approval_mode = approve``, so the brain's
        calls to them raise no approval."""
        if not self._approve_mcp or self._approved_read:
            return
        wanted = {mcp_server_key(name) for name in self._approve_mcp}
        keep = self._kernel_mcp.name if self._kernel_mcp is not None else None
        found = await self.configured_mcp_servers()
        self._approved_mcp = tuple(
            sorted(n for n in found if n != keep and mcp_server_key(n) in wanted)
        )
        self._approved_read = True

    async def open(self, spec: SessionSpec) -> Session:
        await self._initialize_mcp_overrides()
        grant = await self._thread_grant()
        params = self._thread_params(spec, grant)
        result = ThreadResult.model_validate(await self._call("thread/start", params))
        return self._register(result, spec, grant)

    async def resume(self, session_id: str, spec: SessionSpec) -> Session:
        await self._initialize_mcp_overrides()
        grant = await self._thread_grant()
        params = self._thread_params(spec, grant)
        params["threadId"] = session_id
        params["excludeTurns"] = True
        result = ThreadResult.model_validate(await self._call("thread/resume", params))
        return self._register(result, spec, grant)

    async def _thread_grant(self) -> CodexGrant | None:
        """The grant under the user's current limits, read fresh for every thread (T-105).
        A ``config/read`` that fails or cannot be judged stops the thread; nothing is
        loosened on a guess."""
        if self._grant is None:
            return None
        config = await self._read_config()
        try:
            limits = codex_user_limits(config)
        except ValueError as exc:
            raise CodexDriverError(
                f"Codex config/read returned a configuration whose {exc}; cannot tell whether "
                "the delegate's pre-authorization would loosen the user's own settings. Fix "
                "that key in the Codex config.toml (or set delegates.permissions.level: off "
                "in Orchestra's config.yaml), then retry."
            ) from exc
        injected = (self._kernel_mcp.name,) if self._kernel_mcp is not None else ()
        return codex_thread_grant(self._grant, limits, injected)

    def _thread_params(self, spec: SessionSpec, grant: CodexGrant | None) -> JsonObject:
        return thread_params(
            spec,
            kernel=self._kernel_mcp,
            disabled=self._disabled_mcp,
            brain=self._brain,
            approved=self._approved_mcp,
            delegate=self._delegate,
            grant=grant,
            member=self._member_approval is not None,
        )

    def _register(
        self, result: ThreadResult, spec: SessionSpec, grant: CodexGrant | None
    ) -> Session:
        session = Session(id=result.thread.id)
        prior = self._sessions.get(session.id)
        if prior is not None and not prior.closed:
            raise CodexDriverError(
                f"Codex thread {session.id} is already open in this driver. Close the session "
                "before resuming it again."
            )
        state = _SessionState(spec, tuple(result.instruction_sources), grant=grant)
        state.mcp_status.update(self._early_mcp.pop(session.id, {}))
        self._sessions[session.id] = state
        self._emit(state, SessionStarted(session=session))
        return session

    async def close(self, s: Session) -> None:
        state = self._state(s)
        if state.closed:
            return
        all_closed = all(st.closed or st is state for st in self._sessions.values())
        running_on_shared = (
            not all_closed
            and state.active_turn is not None
            and self._server is not None
            and self._server.alive
        )
        state.closed = True
        if running_on_shared:
            state.unconfirmed_stop = True
        else:
            state.active_turn = None
            state.unconfirmed_stop = False
        self._decline_all(state)
        state.queue.put_nowait(None)
        if all_closed:
            await self._stop_server()

    async def aclose(self) -> None:
        """Close every session and end the app-server. The driver cannot be used afterwards."""
        self._closed = True
        for state in self._sessions.values():
            if not state.closed:
                state.closed = True
                state.active_turn = None
                self._decline_all(state)
                state.queue.put_nowait(None)
        try:
            await self._stop_server()
        finally:
            if self._owns_job:
                self._job.close()

    # ------------------------------------------------------------------ turns

    async def send(self, s: Session, inp: TurnInput) -> Turn:
        state = self._state(s)
        if not state.sent:
            state.sent = True
            await self._await_kernel_mcp(state)
        params = turn_start_params(
            s.id,
            state.spec,
            inp,
            sandbox_override=self._grant is None and self._member_approval is None,
        )
        raw = await self._call("turn/start", params)
        turn_id = TurnResult.model_validate(raw).turn.id
        if state.active_turn is None and not state.closed:
            state.active_turn = turn_id
        return Turn(id=turn_id)

    async def _await_kernel_mcp(self, state: _SessionState) -> None:
        """Codex starts a thread's MCP servers after ``thread/start`` answers and does not wait
        for them before the first turn, which then runs without the kernel's tools. Wait (at
        most ``mcp_grace`` for the first word, ``MCP_READY_TIMEOUT`` once it is starting) until
        the kernel's server is ready or has failed."""
        if self._kernel_mcp is None or self._mcp_grace <= 0:
            return
        name = self._kernel_mcp.name
        loop = asyncio.get_running_loop()
        first = loop.time() + self._mcp_grace
        last = loop.time() + MCP_READY_TIMEOUT
        while not state.closed:
            status = state.mcp_status.get(name)
            if status is not None and status != "starting":
                return
            left = (first if status is None else last) - loop.time()
            if left <= 0:
                logger.info("codex: MCP server %s not ready (%s); starting the turn", name, status)
                return
            state.mcp_changed.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(state.mcp_changed.wait(), left)

    async def steer(self, s: Session, t: Turn, inp: TurnInput) -> bool:
        self._state(s)
        params: JsonObject = {
            "threadId": s.id,
            "expectedTurnId": t.id,
            "input": user_input(inp),
        }
        try:
            await self._call("turn/steer", params)
        except RpcError as exc:
            logger.warning("turn/steer refused for %s: %s", t.id, exc.message)
            return False
        return True

    async def interrupt(self, s: Session, t: Turn) -> None:
        state = self._state(s)
        # Whatever Codex still asks is declined first: it would otherwise wait for an answer
        # that the interrupted turn no longer needs.
        await self._decline_and_wait(state)
        try:
            await self._call("turn/interrupt", {"threadId": s.id, "turnId": t.id})
        except RpcError:
            if state.active_turn == t.id:
                raise
            logger.info("turn/interrupt for finished turn %s ignored", t.id)

    # ------------------------------------------------------------------ quota and events

    async def read_quota(self) -> QuotaReading:
        raw = await self._call("account/rateLimits/read", {})
        snapshot = RateLimitsResult.model_validate(raw).rate_limits
        self._limits = snapshot
        return _reading(snapshot)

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

    async def configured_mcp_servers(self) -> tuple[str, ...]:
        """Return MCP server names in Codex's active config without starting them."""
        return tuple(await self._configured_mcp_entries())

    async def _read_config(self) -> Mapping[str, JsonValue]:
        """Codex's active config (``config/read``); never logged (it can hold secrets)."""
        raw = await self._call("config/read", {})
        if not isinstance(raw, dict):
            raise CodexDriverError(
                "Codex config/read returned an unexpected response; cannot verify Orchestra MCP "
                "servers safely."
            )
        config = raw.get("config")
        if not isinstance(config, dict):
            raise CodexDriverError(
                "Codex config/read response is missing a 'config' object; cannot verify Orchestra "
                "MCP servers safely."
            )
        return config

    async def _configured_mcp_entries(self) -> Mapping[str, JsonValue]:
        """``mcp_servers`` of Codex's active config, ``name -> entry``; never logged (a user's
        entries can hold secrets)."""
        config = await self._read_config()
        if "mcp_servers" not in config or config["mcp_servers"] is None:
            return {}
        servers = config["mcp_servers"]
        if not isinstance(servers, dict):
            raise CodexDriverError(
                "Codex config/read returned a malformed 'mcp_servers' entry; cannot verify "
                "Orchestra MCP servers safely."
            )
        return {str(name): entry for name, entry in servers.items()}

    def instruction_sources(self, s: Session) -> tuple[str, ...]:
        """Instruction files Codex loaded for the thread (``instructionSources``)."""
        return self._state(s).instruction_sources

    def mcp_startup(self, s: Session) -> Mapping[str, str]:
        """Last ``mcpServer/startupStatus/updated`` status per MCP server for the thread."""
        return dict(self._state(s).mcp_status)

    @property
    def server_pid(self) -> int | None:
        server = self._server
        return server.pid if server is not None and server.alive else None

    # ------------------------------------------------------------------ app-server handling

    def _state(self, s: Session) -> _SessionState:
        state = self._sessions.get(s.id)
        if state is None:
            raise CodexDriverError(
                f"Unknown Codex session {s.id}. Open it with open() or resume() on this driver "
                "first."
            )
        return state

    async def _call(self, method: str, params: Mapping[str, JsonValue]) -> JsonValue:
        server = await self._ensure_server()
        try:
            return await server.request(method, params)
        except RequestTimeoutError:
            await self._recover(server)
            raise

    async def _ensure_server(self) -> AppServer:
        async with self._lock:
            if self._closed:
                raise CodexDriverError(
                    "The Codex driver is closed. Create a new CodexDriver to continue."
                )
            server = self._server
            if server is not None and server.alive:
                return server
            return await self._boot()

    async def _boot(self) -> AppServer:
        """Start a server and resume every open session on it. Caller holds the lock."""
        command = self._command or locate_codex()
        self._command = command
        personal = self._delegate or self._member_approval is not None
        env = {**delegate_server_env(os.environ), **command.env} if personal else command.env
        try:
            server = await AppServer.start(
                [*command.argv, "app-server"],
                cwd=self._server_cwd or Path.cwd(),
                env=env,
                job=self._job_for_server(),
                request_timeout=self._request_timeout,
                startup_timeout=self._startup_timeout,
                client_info=CLIENT_INFO,
                on_notification=self._on_notification,
                on_exit=self._on_exit,
                on_raw_line=self._emit_raw,
                on_request=self._on_request
                if (self._brain or self._delegate or self._member_approval is not None)
                else None,
            )
        except OSError as exc:
            self._close_server_job()
            raise CodexDriverError(
                f"Could not start {command.argv[0]} app-server: {exc}. Check that the file "
                "exists and can be run (`codex --version` in a terminal), then retry."
            ) from exc
        except BaseException:
            self._close_server_job()
            raise
        self._server = server
        for thread_id, state in list(self._sessions.items()):
            if not state.closed:
                await self._resume_on(server, thread_id, state)
        return server

    async def _resume_on(self, server: AppServer, thread_id: str, state: _SessionState) -> None:
        params = self._thread_params(state.spec, state.grant)
        params["threadId"] = thread_id
        params["excludeTurns"] = True
        try:
            await server.request("thread/resume", params)
        except (RequestTimeoutError, AppServerExitedError) as exc:
            self._emit_error(state, None, ExecutionError(category="transient", raw=str(exc)))
        except CodexDriverError as exc:
            self._emit_error(state, None, ExecutionError(category="fatal", raw=str(exc)))

    async def _recover(self, stuck: AppServer) -> None:
        """Restart after a request timeout and resume the sessions. Failures are logged."""
        async with self._lock:
            if self._server is not stuck or self._closed:
                return
            self._abort_active_turns("the codex app-server timed out and was restarted")
            await stuck.kill()
            self._server = None
            try:
                await self._boot()
            except CodexDriverError:
                logger.exception("restarting the codex app-server failed; will retry on next call")

    def _job_for_server(self) -> JobObject:
        """The job a new app-server joins: the driver's, or (delegates) a new one of its own;
        the job of the server before it is closed first, which ends what that server left."""
        if not self._delegate:
            return self._job
        self._close_server_job()
        self._server_job = JobObject()
        return self._server_job

    def _close_server_job(self) -> None:
        job, self._server_job = self._server_job, None
        if job is not None:
            job.close()

    async def _stop_server(self) -> None:
        async with self._lock:
            server, self._server = self._server, None
            try:
                if server is not None:
                    await server.stop()
            finally:
                for state in self._sessions.values():
                    state.active_turn = None
                    state.unconfirmed_stop = False
                self._close_server_job()

    def _on_exit(self, server: AppServer) -> None:
        if server is self._server:
            self._abort_active_turns("the codex app-server process exited unexpectedly")
            self._close_server_job()

    def _abort_active_turns(self, reason: str) -> None:
        for state in self._sessions.values():
            self._decline_all(state)
            turn_id = state.active_turn
            state.unconfirmed_stop = False
            if turn_id is not None:
                state.active_turn = None
                state.forget(turn_id)
                if not state.closed:
                    state.process_ended = True
                    raw = f"{reason}. Retry the turn; the session is resumed automatically."
                    self._emit_error(state, turn_id, ExecutionError(category="transient", raw=raw))

    # ------------------------------------------------------------------ notifications

    def _on_notification(self, method: str, params: Mapping[str, JsonValue]) -> None:
        match method:
            case "turn/started":
                self._on_turn_started(params)
            case "turn/completed":
                self._on_turn_completed(params)
            case "item/started":
                self._on_item(params, completed=False)
            case "item/completed":
                self._on_item(params, completed=True)
            case "item/agentMessage/delta":
                self._on_delta(params)
            case "thread/tokenUsage/updated":
                self._on_usage(params)
            case "account/rateLimits/updated":
                self._on_limits(params)
            case "error":
                self._on_error(params)
            case "mcpServer/startupStatus/updated":
                self._on_mcp_status(params)
            case _:
                return  # thread/status, output deltas, account/remote-control updates: not needed

    @staticmethod
    def _parse[M: ProtocolModel](model: type[M], params: Mapping[str, JsonValue]) -> M | None:
        try:
            return model.model_validate(params)
        except ValidationError:
            logger.warning("ignoring malformed %s notification", model.__name__, exc_info=True)
            return None

    def _live(self, thread_id: str) -> _SessionState | None:
        state = self._sessions.get(thread_id)
        return state if state is not None and not state.closed else None

    def _on_turn_started(self, params: Mapping[str, JsonValue]) -> None:
        notice = self._parse(TurnNotice, params)
        state = self._live(notice.thread_id) if notice else None
        if notice is None or state is None:
            return
        state.active_turn = notice.turn.id
        self._emit(state, TurnStarted(turn=Turn(id=notice.turn.id)))

    def _on_delta(self, params: Mapping[str, JsonValue]) -> None:
        notice = self._parse(DeltaNotice, params)
        state = self._live(notice.thread_id) if notice else None
        if notice is None or state is None or not notice.delta:
            return
        state.deltas.setdefault(notice.turn_id, []).append(notice.delta)
        key = (notice.turn_id, notice.item_id)
        state.pending_text.setdefault(key, []).append(notice.delta)

    def _flush_text(self, state: _SessionState, turn_id: str, item_id: str | None = None) -> None:
        """Give the buffered text of one message (or of every message of the turn) as progress."""
        keys = [k for k in state.pending_text if k[0] == turn_id and item_id in (None, k[1])]
        for key in keys:
            text = "".join(state.pending_text.pop(key))
            if text.strip():
                self._emit(state, Progress(turn=Turn(id=turn_id), text=text))

    def _on_item(self, params: Mapping[str, JsonValue], *, completed: bool) -> None:
        notice = self._parse(ItemNotice, params)
        state = self._live(notice.thread_id) if notice else None
        if notice is None or state is None:
            return
        item = notice.item
        if item.type == "fileChange":
            if completed:
                state.file_changes.pop(item.id, None)
            else:
                state.file_changes[item.id] = {"type": "fileChange", "changes": item.changes or []}
        if item.type == "agentMessage" and completed:
            if item.text:
                state.final_text[notice.turn_id] = item.text
                state.messages.setdefault(notice.turn_id, []).append(item.text)
                state.pending_text[(notice.turn_id, item.id)] = [item.text]
            self._flush_text(state, notice.turn_id, item.id)
        elif item.type in _TOOL_ITEMS:
            name, detail = _tool_name_and_detail(item)
            summary = _tool_summary(item, detail, completed=completed)
            self._emit(state, ToolStep(turn=Turn(id=notice.turn_id), name=name, summary=summary))

    def _on_usage(self, params: Mapping[str, JsonValue]) -> None:
        notice = self._parse(TokenUsageNotice, params)
        state = self._live(notice.thread_id) if notice else None
        if notice is None or state is None:
            return
        # ``total`` is cumulative per thread; the sum of ``last`` over a turn is the turn's use.
        usage = state.usage.setdefault(notice.turn_id, _Usage())
        last = notice.token_usage.last
        usage.input_tokens += last.input_tokens
        usage.cached_input_tokens += last.cached_input_tokens
        usage.output_tokens += last.output_tokens

    def _on_turn_completed(self, params: Mapping[str, JsonValue]) -> None:
        notice = self._parse(TurnNotice, params)
        if notice is None:
            return
        raw_state = self._sessions.get(notice.thread_id)
        if raw_state is not None and raw_state.closed:
            if raw_state.active_turn == notice.turn.id:
                raw_state.active_turn = None
                raw_state.unconfirmed_stop = False
                raw_state.forget(notice.turn.id)
            return
        state = self._live(notice.thread_id)
        if state is None:
            return
        turn = notice.turn
        if state.active_turn == turn.id:
            state.active_turn = None
        self._flush_text(state, turn.id)
        try:
            if turn.status == "completed":
                self._emit(state, self._completed(state, notice))
            elif turn.status == "failed" and turn.id not in state.errored:
                if turn.error is not None and error_kind(turn.error.codex_error_info) == (
                    MODEL_NOT_FOUND
                ):
                    state.model_not_found = True
                if turn.error is not None:
                    error = classify_turn_error(
                        turn.error, now=self._clock.now(), snapshot=self._limits
                    )
                else:
                    error = ExecutionError(
                        category="fatal", raw="Codex reported a failed turn without details."
                    )
                self._emit(state, ErrorEvent(turn=Turn(id=turn.id), error=error))
            elif turn.status == "interrupted" and self._member_approval is not None:
                self._emit(state, self._completed(state, notice))
            # Non-member modes: "interrupted" writes no event.
        finally:
            state.forget(turn.id)

    def _completed(self, state: _SessionState, notice: TurnNotice) -> TurnCompleted:
        turn = notice.turn
        texts = [i.text for i in turn.items if i.type == "agentMessage" and i.text]
        seen = state.messages.get(turn.id, [])
        if len(seen) > len(texts):
            texts = seen
        if self._member_approval is not None:
            text = "\n\n".join(texts)
        else:
            text = texts[-1] if texts else ""
        if not text:
            text = state.final_text.get(turn.id) or "".join(state.deltas.get(turn.id, []))
        used = state.usage.get(turn.id, _Usage())
        usage = TokenUsage(
            input_tokens=used.input_tokens,
            cached_input_tokens=used.cached_input_tokens,
            output_tokens=used.output_tokens,
        )
        return TurnCompleted(turn=Turn(id=turn.id), text=text, usage=usage)

    def _on_error(self, params: Mapping[str, JsonValue]) -> None:
        notice = self._parse(ErrorNotice, params)
        state = self._live(notice.thread_id) if notice else None
        if notice is None or state is None:
            return
        if notice.will_retry:
            logger.info("codex is retrying turn %s: %s", notice.turn_id, notice.error.message)
            return
        if error_kind(notice.error.codex_error_info) == MODEL_NOT_FOUND:
            state.model_not_found = True
        error = classify_turn_error(notice.error, now=self._clock.now(), snapshot=self._limits)
        state.errored.add(notice.turn_id)
        self._emit_error(state, notice.turn_id, error)

    def _on_limits(self, params: Mapping[str, JsonValue]) -> None:
        notice = self._parse(LimitsNotice, params)
        if notice is None:
            return
        self._limits = notice.rate_limits
        reading = _reading(notice.rate_limits)
        if reading == self._last_reading:
            return
        self._last_reading = reading
        for state in self._sessions.values():
            if not state.closed:
                self._emit(state, QuotaUpdated(reading=reading))

    def _on_mcp_status(self, params: Mapping[str, JsonValue]) -> None:
        notice = self._parse(McpStartupNotice, params)
        if notice is None or not notice.thread_id:
            return
        state = self._live(notice.thread_id)
        if state is None:
            if notice.thread_id not in self._sessions:
                # The notice can come before ``thread/start``'s answer has been handled.
                self._early_mcp.setdefault(notice.thread_id, {})[notice.name] = notice.status
            return
        state.mcp_status[notice.name] = notice.status
        state.mcp_changed.set()

    # ------------------------------------------------------------------ approval requests

    def _decline_all(self, state: _SessionState) -> None:
        for approval in list(state.approvals):
            if not approval.forced.done():
                approval.forced.set_result(None)

    async def _decline_and_wait(self, state: _SessionState) -> None:
        """Answer every open request of the thread ``decline`` and wait until it is written."""
        pending = list(state.approvals)
        self._decline_all(state)
        for approval in pending:
            try:
                await asyncio.wait_for(approval.answered.wait(), APPROVAL_ANSWER_WAIT)
            except TimeoutError:
                logger.warning("a declined approval was not written within the wait")

    async def _on_request(self, method: str, params: Mapping[str, JsonValue]) -> ServerReply | None:
        """A request of the app-server to us. Member mode surfaces commands, files and simple
        MCP elicitations; delegates refuse everything; brains handle command/file approvals."""
        if self._member_approval is not None:
            return await self._handle_member_request(method, params)
        if self._delegate:
            return self._refuse_for_delegate(method, params)
        if method not in APPROVAL_METHODS:
            return None
        thread_id = params.get("threadId")
        state = self._live(thread_id) if isinstance(thread_id, str) else None
        if state is None or not isinstance(thread_id, str):
            return ServerReply({"decision": DECLINE})
        approval = _Approval(thread_id)
        state.approvals.add(approval)
        verdict = await self._verdict(state, approval, method, params)
        turn_id = params.get("turnId")

        async def after() -> None:
            approval.answered.set()
            state.approvals.discard(approval)
            if verdict.allow or not verdict.note or not isinstance(turn_id, str):
                return
            steered = await self._steer_note(thread_id, turn_id, verdict.note)
            if verdict.steered is not None:
                verdict.steered(steered)

        accept = verdict.allow and not approval.forced.done()
        return ServerReply({"decision": ACCEPT if accept else DECLINE}, after=after)

    async def _handle_member_request(
        self, method: str, params: Mapping[str, JsonValue]
    ) -> ServerReply | None:
        """Surface command, file and simple MCP elicitation approvals to ``MemberApproval``;
        refuse anything that cannot be reliably surfaced (T-133, PCH-10)."""
        if method not in MEMBER_REQUEST_METHODS:
            return None
        callback = self._member_approval
        assert callback is not None  # noqa: S101 - caller checked _member_approval
        thread_id = params.get("threadId")
        state = self._live(thread_id) if isinstance(thread_id, str) else None
        if state is None or not isinstance(thread_id, str):
            return self._member_reply(method, allow=False)
        turn_id = params.get("turnId")
        if turn_id is not None and (
            not isinstance(turn_id, str)
            or not turn_id
            or (state.active_turn is not None and turn_id != state.active_turn)
        ):
            return self._member_reply(method, allow=False)
        file_item = None
        if method == FILE_CHANGE_APPROVAL:
            item_id = params.get("itemId")
            file_item = state.file_changes.get(item_id) if isinstance(item_id, str) else None
        prompt = member_approval_prompt(method, params, file_item)
        if prompt is None:
            return self._member_reply(method, allow=False)
        approval = _Approval(thread_id)
        state.approvals.add(approval)
        allow = await self._ask_member(callback, approval, prompt)

        async def after() -> None:
            approval.answered.set()
            state.approvals.discard(approval)

        return self._member_reply(method, allow=allow, after=after)

    @staticmethod
    def _member_reply(
        method: str, *, allow: bool, after: Callable[[], Awaitable[None]] | None = None
    ) -> ServerReply:
        decision = ACCEPT if allow else DECLINE
        if method == ELICITATION_REQUEST:
            return ServerReply({"action": decision}, after=after)
        return ServerReply({"decision": decision}, after=after)

    @staticmethod
    async def _ask_member(
        callback: MemberApproval, approval: _Approval, prompt: ApprovalPrompt
    ) -> bool:
        asked = asyncio.ensure_future(ask_or_refuse(callback, prompt))
        try:
            await asyncio.wait({asked, approval.forced}, return_when=asyncio.FIRST_COMPLETED)
            if approval.forced.done() or not asked.done():
                return False
            return asked.result() == ACCEPT
        except Exception:
            logger.exception("member approval callback failed; declining %s", prompt.kind)
            return False
        finally:
            if not asked.done():
                asked.cancel()

    def _refuse_for_delegate(
        self, method: str, params: Mapping[str, JsonValue]
    ) -> ServerReply | None:
        """Decline, record, never ask anyone (COOP-16). A request that names no known thread
        is refused without a record: a refusal is never attributed by guess (COOP-17)."""
        thread_id = params.get("threadId")
        state = self._live(thread_id) if isinstance(thread_id, str) else None
        if method in APPROVAL_METHODS:
            reply: ServerReply | None = ServerReply({"decision": DECLINE})
        elif method == ELICITATION_REQUEST:
            reply = ServerReply({"action": "decline"})
        else:
            reply = None  # "no such method": an unknown request is rejected
        if state is not None:
            action = _denied_action(method, params, state)
            state.denied.append(DeniedAction(action=action, reason=DENIED_REASON))
        logger.info("declined a codex %s request of a delegate thread", method)
        return reply

    async def observe(self, s: Session, *, final: bool) -> DelegateObservation:
        """What a delegate thread was refused, the app-server's pid and, with ``final``, the
        model of the thread after the turn (``thread/read``; the start echo does not count)."""
        state = self._state(s)
        model = None
        server = self._server
        # After a crash the model is unknown: reading it would start a new app-server.
        if (
            final
            and not state.process_ended
            and not state.unconfirmed_stop
            and server is not None
            and server.alive
        ):
            try:
                raw = await self._call("thread/read", {"threadId": s.id})
                model = ThreadReadResult.model_validate(raw).thread.model
            except (CodexDriverError, ValidationError) as exc:
                logger.info("thread/read of %s failed: %s", s.id, type(exc).__name__)
        turn_active = state.unconfirmed_stop or (
            state.active_turn is not None and server is not None and server.alive
        )
        return DelegateObservation(
            denied=tuple(state.denied),
            model=model or None,
            model_not_found=state.model_not_found,
            pid=self.server_pid,
            process_ended=state.process_ended,
            turn_active=turn_active,
        )

    async def _verdict(
        self,
        state: _SessionState,
        approval: _Approval,
        method: str,
        params: Mapping[str, JsonValue],
    ) -> ApprovalVerdict:
        refused = ApprovalVerdict(allow=False)
        handler = self._approval_handler
        if handler is None:
            return refused
        item = None
        if method == FILE_CHANGE_APPROVAL:
            item_id = params.get("itemId")
            item = state.file_changes.get(item_id) if isinstance(item_id, str) else None
        asked = asyncio.ensure_future(handler(approval.thread_id, method, params, item))
        try:
            await asyncio.wait({asked, approval.forced}, return_when=asyncio.FIRST_COMPLETED)
            if approval.forced.done() or not asked.done():
                return refused
            return asked.result()
        except Exception:
            logger.exception("the approval handler failed; declining %s", method)
            return refused
        finally:
            if not asked.done():
                asked.cancel()

    async def _steer_note(self, thread_id: str, turn_id: str, note: str) -> bool:
        params: JsonObject = {
            "threadId": thread_id,
            "expectedTurnId": turn_id,
            "input": user_input(TurnInput(text=note)),
        }
        try:
            await self._call("turn/steer", params)
        except CodexDriverError as exc:
            logger.warning("could not steer the refusal note into %s: %s", turn_id, exc)
            return False
        return True

    # ------------------------------------------------------------------ event queue

    def _emit_error(
        self,
        state: _SessionState,
        turn_id: str | None,
        error: ExecutionError | RateLimitError,
    ) -> None:
        turn = Turn(id=turn_id) if turn_id is not None else None
        self._emit(state, ErrorEvent(turn=turn, error=error))

    def _emit(self, state: _SessionState, event: DriverEvent) -> None:
        """Queue an event. Only ``Progress`` is dropped when the queue is full."""
        if isinstance(event, Progress) and state.queue.qsize() >= self._queue_size:
            state.dropped_progress += 1
            return
        state.queue.put_nowait(event)
