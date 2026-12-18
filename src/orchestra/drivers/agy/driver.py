"""agy driver: one ``agy acp`` JSON-RPC process per session (EXE-01, EXE-04, EXE-08).

State changes are written as events first; outbound writes follow (ADR-04 spirit). The driver
reads no clock except through the injected :class:`Clock`, which only classifies errors.

``open`` runs ``initialize`` -> ``session/new`` -> ``session/set_model`` and immediately learns
the ACP ``sessionId`` (announced via ``session.started``). ``resume`` runs ``initialize`` ->
``session/load`` -> ``session/set_model``. ``interrupt`` sends ``session/cancel`` so the
process and session stay alive for subsequent turns.
"""

import asyncio
import contextlib
import functools
import json
import logging
import os
import tempfile
from collections.abc import AsyncGenerator, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from pydantic import JsonValue, ValidationError

from orchestra.drivers.agy.errors import (
    AgyCommandError,
    AgyDriverError,
    AgyProcessExitedError,
    AgyRequestTimeoutError,
    AgyRpcError,
)
from orchestra.drivers.agy.launch import (
    AgyCommand,
    KernelMcpServer,
    build_argv,
    gemini_dir_for,
    locate_agy,
    mcp_servers_config,
    model_name,
    quota_argv,
    session_mcp_servers,
)
from orchestra.drivers.agy.proc import AcpClient, PermissionHandler, run_command
from orchestra.drivers.agy.protocol import (
    AcpUsage,
    PromptResult,
    SessionNewResult,
    approval_prompt_from_params,
    extract_quota_tail_line,
    input_text,
    is_quota_tail_line,
    permission_outcome,
    prompt_rate_limit,
    reading_from_usage,
    token_usage,
    tool_summary,
)
from orchestra.drivers.base import (
    Capabilities,
    DriverEvent,
    ErrorEvent,
    ExecutionError,
    Progress,
    QuotaReading,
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
from orchestra.drivers.caps import AGY_CAPABILITIES
from orchestra.drivers.delegate import (
    DENIED_REASON,
    DelegateModelError,
    DelegateObservation,
    short_action,
)
from orchestra.drivers.member import MemberApproval, ask_or_refuse
from orchestra.drivers.preauth import (
    AGY_SETTINGS_FILE_NAME,
    DelegateGrant,
    UnreadableSettingsError,
    agy_settings,
    relative_app_data_dir,
)
from orchestra.drivers.process import RawLineCallback
from orchestra.drivers.ratelimit import classify_error
from orchestra.drivers.winjob import JobObject
from orchestra.kernel.clock import Clock, SystemClock
from orchestra.schemas.common import TaskId, Vendor
from orchestra.schemas.personal import DeniedAction

logger = logging.getLogger(__name__)

DEFAULT_QUOTA_TIMEOUT = 60.0
DEFAULT_REQUEST_TIMEOUT = 60.0
DEFAULT_STARTUP_TIMEOUT = 60.0
DEFAULT_SHUTDOWN_GRACE = 5.0
DEFAULT_EVENT_QUEUE_SIZE = 1000
JSONRPC_INVALID_PARAMS = -32602


def _tool_call_action(call: Mapping[str, JsonValue]) -> str:
    raw = call.get("rawInput")
    command = raw.get("CommandLine") if isinstance(raw, dict) else None
    name = call.get("name") or call.get("kind")
    title = call.get("title")
    label = name if isinstance(name, str) and name else "tool"
    if isinstance(command, str) and command:
        return short_action(f"{label}: {command}")
    if isinstance(title, str) and title:
        return short_action(f"{label}: {title}")
    return short_action(label)


def _permission_action(params: Mapping[str, JsonValue]) -> str:
    """One line for a refused ``session/request_permission``: the command line, else the
    tool's title or name (probe H1: ``toolCall.rawInput.CommandLine``, ``toolCall.name``)."""
    call = params.get("toolCall")
    if not isinstance(call, dict):
        return "a tool call (not described)"
    return _tool_call_action(call)


@dataclass(slots=True)
class _ActiveTurn:
    id: str
    interrupted: bool = False
    terminated: bool = False
    text_chunks: list[str] = field(default_factory=list[str])
    pending_progress: str = ""
    tools_seen: set[str] = field(default_factory=set[str])
    last_usage: AcpUsage | None = None
    task: asyncio.Task[None] | None = None


@dataclass(slots=True)
class _SessionState:
    id: str
    spec: SessionSpec
    gemini_dir: Path | None
    started: bool
    queue: asyncio.Queue[DriverEvent | None] = field(
        default_factory=asyncio.Queue[DriverEvent | None]
    )
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    client: AcpClient | None = None
    active: _ActiveTurn | None = None
    closed: bool = False
    turn_count: int = 0
    dropped_progress: int = 0
    denied: list[DeniedAction] = field(default_factory=list[DeniedAction])
    """What a delegate session was refused (T-093), in order."""
    refused_call_ids: set[str] = field(default_factory=set[str])
    model: str | None = None
    """The model the session reported (``session/new``) or was set to."""
    process_ended: bool = False
    """The process exited by itself while a turn ran (T-094)."""
    job: JobObject | None = None
    """A delegate session's own job, closed with the session (T-094)."""


class AgyDriver:
    """Implements :class:`orchestra.drivers.base.Driver` on top of ``agy acp``."""

    vendor: Vendor = Vendor.AGY
    caps: Capabilities = AGY_CAPABILITIES

    def __init__(
        self,
        *,
        gemini_root: Path,
        clock: Clock | None = None,
        command: AgyCommand | None = None,
        job: JobObject | None = None,
        kernel_mcp: KernelMcpServer | None = None,
        extra_mcp: Sequence[KernelMcpServer] = (),
        skip_permissions: bool = True,
        allow_mcp_servers: Collection[str] = (),
        quota_timeout: float = DEFAULT_QUOTA_TIMEOUT,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
        shutdown_grace: float = DEFAULT_SHUTDOWN_GRACE,
        quota_cwd: Path | None = None,
        quota_gemini_dir: Path | None = None,
        event_queue_size: int = DEFAULT_EVENT_QUEUE_SIZE,
        blocked_mcp_servers: Sequence[str] = (),
        delegate: bool = False,
        grant: DelegateGrant | None = None,
        app_data_dir: Path | None = None,
        gemini_home: Path | None = None,
        user_settings_file: Path | None = None,
        member_mode: bool = False,
        member_approval: MemberApproval | None = None,
    ) -> None:
        """``blocked_mcp_servers`` (T-088): names left out of ``extra_mcp``. Each session has
        its own ``--gemini_dir``, so servers the user registered in agy are not loaded anyway.

        A console member may carry a ``grant`` too (T-158). Its ``settings.json`` is written
        per member under ``<root>/_app/<member>`` and reached relative to the member's own
        ``--gemini_dir``; only the ``permissions`` of the user's own settings are merged in (the
        user's deny and ask rules stay in force), never the user's MCP servers.

        ``delegate`` (T-093): personal delegates. No ``--gemini_dir`` (the user's own agy
        configuration, login and MCP servers), no skipped permissions, no kernel server; every
        ``session/request_permission`` is refused and recorded for :meth:`observe`. Orchestra's
        tools stay visible; the ``ORCHESTRA_DELEGATED`` mark in ``spec.env`` makes them refuse.

        ``grant`` (T-105, COOP-16): the delegates' pre-authorization. Before each process starts
        (open, resume, restart) ``<app_data_dir>/settings.json`` is rewritten from the grant and
        the user's own ``user_settings_file`` (default
        ``<gemini_home>/antigravity-cli/settings.json``, read only; ``gemini_home`` defaults to
        ``~/.gemini``), and the process gets ``--app-data-dir`` relative to ``gemini_home`` and
        ``--add-dir`` per extra directory. When the directory cannot be written relative to
        ``gemini_home``, or the user's settings cannot be read, a warning is logged and agy keeps
        its own behaviour (no ``--app-data-dir``). ``None`` or ``off`` adds nothing."""
        if delegate and (skip_permissions or kernel_mcp is not None or extra_mcp):
            raise ValueError(
                "an agy delegate keeps the user's permissions and servers; pass "
                "skip_permissions=False and no kernel_mcp or extra_mcp"
            )
        if grant is not None and not delegate and not (member_mode or member_approval is not None):
            raise ValueError("a pre-authorization grant is for delegate or member sessions only")
        if delegate and (member_mode or member_approval is not None):
            raise ValueError("an agy delegate cannot run in member mode")
        self._delegate = delegate
        self._member_mode = member_mode or member_approval is not None
        self._member_approval = member_approval
        self._grant = grant if grant is not None and grant.active else None
        self._app_data_dir = app_data_dir
        self._gemini_home = gemini_home
        self._user_settings_file = user_settings_file
        self._preauth_lock = asyncio.Lock()
        kept = session_mcp_servers(kernel_mcp, extra_mcp, blocked_mcp_servers)
        self._root = gemini_root
        self._clock: Clock = clock or SystemClock()
        self._command = command
        self._owns_job = job is None
        self._job = job if job is not None else JobObject()
        self._kernel_mcp = kernel_mcp
        self._extra_mcp = kept
        self._skip_permissions = skip_permissions
        self._allow_mcp_servers = tuple(allow_mcp_servers)
        self._quota_timeout = quota_timeout
        self._request_timeout = request_timeout
        self._startup_timeout = startup_timeout
        self._shutdown_grace = shutdown_grace
        self._quota_cwd = quota_cwd
        self._quota_gemini_dir = quota_gemini_dir
        self._queue_size = event_queue_size
        self._permission_handler: PermissionHandler | None = None
        self._sessions: dict[str, _SessionState] = {}
        self._raw_sinks: dict[TaskId, RawLineCallback] = {}
        self._closed = False

    def set_permission_handler(self, handler: PermissionHandler | None) -> None:
        """Decide the permission requests the driver does not approve by itself (T-079); without
        a handler they are refused (with a reject option, not an error)."""
        self._permission_handler = handler

    def set_member_approval(self, approval: MemberApproval | None) -> None:
        """Set the Console V2 member approval callback (T-134)."""
        if self._delegate and approval is not None:
            raise ValueError("an agy delegate cannot use a member approval callback")
        self._member_approval = approval

    async def _member_permission(
        self, state: _SessionState, params: Mapping[str, JsonValue]
    ) -> dict[str, JsonValue]:
        approval = self._member_approval
        if approval is None:
            return {"outcome": "cancelled"}
        req_session_id = params.get("sessionId")
        if req_session_id is not None and (
            not isinstance(req_session_id, str) or not state.id or req_session_id != state.id
        ):
            return permission_outcome(dict(params), allow=False)
        if state.closed or state.active is None or state.active.interrupted:
            return permission_outcome(dict(params), allow=False)
        prompt, real_ids = approval_prompt_from_params(dict(params))
        chosen = await ask_or_refuse(approval, prompt)
        if chosen in real_ids:
            return {"outcome": "selected", "optionId": chosen}
        return {"outcome": "cancelled"}

    async def _permission(self, params: Mapping[str, JsonValue]) -> bool:
        handler = self._permission_handler
        return False if handler is None else await handler(params)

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
        return await self._start(session_id=None, spec=spec)

    async def resume(self, session_id: str, spec: SessionSpec) -> Session:
        return await self._start(session_id=session_id, spec=spec)

    async def _start(self, *, session_id: str | None, spec: SessionSpec) -> Session:
        if self._closed:
            raise AgyDriverError("The agy driver is closed. Create a new AgyDriver to continue.")
        if session_id is not None:
            prior = self._sessions.get(session_id)
            if prior is not None and not prior.closed:
                raise AgyDriverError(
                    f"agy session {session_id} is already open in this driver. Close the session "
                    "before resuming it again."
                )
        model = model_name(spec) if spec.model else ""
        directory = None if self._delegate else gemini_dir_for(self._root, spec.task)
        for other in self._sessions.values():
            if directory is not None and not other.closed and other.gemini_dir == directory:
                raise AgyDriverError(
                    f"Task {spec.task} already has an open agy session ({other.id}) using "
                    f"{directory}. Two live agy processes must not share one --gemini_dir; "
                    "close that session first."
                )
        if directory is not None:
            directory.mkdir(parents=True, exist_ok=True)

        # Placeholder state until session/new or session/load yields the sessionId.
        state = _SessionState(
            id=session_id or "",
            spec=spec,
            gemini_dir=directory,
            started=session_id is not None,
        )
        async with self._start_guard():
            client = await self._spawn_client(state)
            try:
                mcp_servers = self._mcp_servers(spec)
                if session_id is None:
                    raw_new = await client.request(
                        "session/new",
                        {"cwd": str(spec.worktree), "mcpServers": mcp_servers},
                    )
                    try:
                        created = SessionNewResult.model_validate(raw_new)
                        sid = created.session_id
                        if created.models is not None:
                            state.model = created.models.current_model_id
                    except ValidationError as exc:
                        raise AgyDriverError(
                            f"`agy acp` session/new returned an unexpected shape: {exc}"
                        ) from exc
                else:
                    await client.request(
                        "session/load",
                        {
                            "sessionId": session_id,
                            "cwd": str(spec.worktree),
                            "mcpServers": mcp_servers,
                        },
                    )
                    sid = session_id
                await self._set_model(client, sid, model, state)
            except BaseException:
                try:
                    await client.kill()
                finally:
                    self._close_session_job(state)
                raise

        state.id = sid
        state.client = client
        self._sessions[sid] = state
        session = Session(id=sid)
        self._emit(state, SessionStarted(session=session))
        return session

    async def close(self, s: Session) -> None:
        state = self._state(s)
        if state.closed and state.client is None and state.job is None:
            return
        await self._close_state(state)

    async def aclose(self) -> None:
        """Close every session. The driver cannot be used afterwards."""
        self._closed = True
        try:
            for state in list(self._sessions.values()):
                if not state.closed or state.client is not None or state.job is not None:
                    await self._close_state(state)
        finally:
            if self._owns_job:
                self._job.close()

    @staticmethod
    def _close_session_job(state: _SessionState) -> None:
        job, state.job = state.job, None
        if job is not None:
            job.close()

    async def _close_state(self, state: _SessionState) -> None:
        state.closed = True
        active, state.active = state.active, None
        if active is not None and active.task is not None and not active.task.done():
            active.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await active.task
        state.queue.put_nowait(None)
        client, state.client = state.client, None
        try:
            if client is not None:
                await client.stop(self._shutdown_grace)
        finally:
            self._close_session_job(state)

    # ------------------------------------------------------------------ turns

    async def send(self, s: Session, inp: TurnInput) -> Turn:
        state = self._state(s)
        if state.closed:
            raise AgyDriverError(
                f"agy session {s.id} is closed. Open or resume it again to send a turn."
            )
        if state.active is not None:
            raise AgyDriverError(
                f"Turn {state.active.id} of session {s.id} is still running. agy cannot take a "
                "message into a running turn (it would run it as the next turn): wait for the "
                "turn to complete, then send() again."
            )
        async with state.lock:
            client = state.client
            if client is None or not client.alive:
                client = await self._respawn_and_load(state)
        text = input_text(inp)
        if not state.started and state.spec.instructions:
            # Stdin JSON-RPC, never the command line (EXE-07).
            text = f"{state.spec.instructions}\n\n{text}"
        state.started = True
        state.turn_count += 1
        turn = _ActiveTurn(id=f"turn-{state.turn_count:04d}")
        state.active = turn
        self._emit(state, TurnStarted(turn=Turn(id=turn.id)))
        turn.task = asyncio.create_task(
            self._run_prompt(state, client, turn, text), name=f"agy-turn-{turn.id}"
        )
        return Turn(id=turn.id)

    async def _run_prompt(
        self, state: _SessionState, client: AcpClient, turn: _ActiveTurn, text: str
    ) -> None:
        try:
            raw = await client.request(
                "session/prompt",
                {"sessionId": state.id, "prompt": [{"type": "text", "text": text}]},
                use_default_timeout=False,
            )
        except AgyRpcError as exc:
            if state.active is turn:
                state.active = None
            self._handle_prompt_rpc_error(state, turn, exc)
            return
        except (AgyProcessExitedError, AgyRequestTimeoutError, AgyDriverError):
            # _on_exit already emits ErrorEvent for unexpected process exits.
            if state.active is turn:
                state.active = None
            return
        except asyncio.CancelledError:
            if state.active is turn:
                state.active = None
            raise

        if state.active is turn:
            state.active = None
        if state.closed:
            return
        try:
            result = PromptResult.model_validate(raw)
        except ValidationError:
            result = PromptResult()
        if turn.interrupted or result.stop_reason == "cancelled":
            self._flush_progress(state, turn)
            self._emit_interrupted_once(state, turn, "Turn cancelled")
            return
        full_text = "".join(turn.text_chunks)
        if self._emit_prompt_rate_limit(state, turn, raw, result, full_text):
            return
        self._flush_progress(state, turn)
        usage = result.usage
        if (
            usage.input_tokens == 0
            and usage.output_tokens == 0
            and usage.cached_read_tokens == 0
            and turn.last_usage is not None
        ):
            usage = turn.last_usage
        turn.terminated = True
        self._emit(
            state,
            TurnCompleted(turn=Turn(id=turn.id), text=full_text, usage=token_usage(usage)),
        )

    async def steer(self, s: Session, t: Turn, inp: TurnInput) -> bool:
        """agy ACP cannot take a message into a running turn: decline; nothing is written."""
        self._state(s)
        logger.info("agy does not support steer; the caller queues the message for the next turn")
        return False

    async def interrupt(self, s: Session, t: Turn) -> None:
        """Send ``session/cancel``; the process and session stay alive for subsequent turns,
        unless the CLI ignores the cancel: then its process tree is ended."""
        state = self._state(s)
        turn, client = state.active, state.client
        if turn is None or turn.id != t.id or client is None or not client.alive:
            logger.info("interrupt for finished turn %s ignored", t.id)
            return
        turn.interrupted = True
        await client.notify("session/cancel", {"sessionId": state.id})
        if turn.task is not None and not turn.task.done():
            try:
                await asyncio.wait_for(asyncio.shield(turn.task), timeout=self._shutdown_grace)
            except TimeoutError:
                # A stopped turn must end: the user asked for it (T-050). End the process tree;
                # the next send() starts a new process and reloads the session.
                logger.warning(
                    "session/cancel did not settle within %g s; ending the process",
                    self._shutdown_grace,
                )
                await client.kill()
                if state.active is turn:
                    state.active = None
                self._emit_interrupted_once(
                    state,
                    turn,
                    "Turn interrupted; agy process did not settle and was ended",
                )

    # ------------------------------------------------------------------ quota and events

    async def read_quota(self) -> QuotaReading:
        """Run ``agy -p /usage --output-format json`` (no model call) and read both windows."""
        command = self._executable()
        result = await run_command(
            quota_argv(command.argv, self._quota_gemini_dir),
            cwd=self._quota_cwd or Path(tempfile.gettempdir()),
            env=command.env,
            job=self._job,
            timeout_s=self._quota_timeout,
            purpose="`/usage`",
        )
        if result.returncode != 0:
            raise AgyCommandError(
                f"`agy -p /usage` failed (exit code {result.returncode}"
                f"{f'; {result.stderr}' if result.stderr else ''}). The account may not be "
                "logged in; run `agy` once in a terminal to check, then retry."
            )
        return reading_from_usage(result.stdout)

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

    def gemini_dir(self, s: Session) -> Path | None:
        """The session's own ``--gemini_dir``; ``None`` for a delegate (the user's own)."""
        return self._state(s).gemini_dir

    async def _set_model(
        self, client: AcpClient, sid: str, model: str, state: _SessionState
    ) -> None:
        """``session/set_model``; none for an empty model (agy's own default). A delegate whose
        model agy refuses fails with :class:`DelegateModelError` (COOP-23: no silent fallback)."""
        if not model:
            return
        try:
            await client.request("session/set_model", {"sessionId": sid, "modelId": model})
        except AgyRpcError as exc:
            if self._delegate:
                raise DelegateModelError(model, exc.rpc_message) from exc
            raise
        state.model = model

    async def _refuse_for_delegate(
        self, state: _SessionState, params: Mapping[str, JsonValue]
    ) -> bool:
        """Refuse a delegate's permission request and record what it was for (COOP-16/17)."""
        call = params.get("toolCall")
        call_id = call.get("toolCallId") if isinstance(call, dict) else None
        if isinstance(call_id, str):
            state.refused_call_ids.add(call_id)
        state.denied.append(DeniedAction(action=_permission_action(params), reason=DENIED_REASON))
        logger.info("refused an agy permission request of a delegate session")
        return False

    async def observe(self, s: Session, *, final: bool) -> DelegateObservation:
        """What a delegate session was refused, its model as agy reported or was set, and the
        process running it (T-093)."""
        state = self._state(s)
        return DelegateObservation(
            denied=tuple(state.denied),
            model=state.model,
            pid=self.process_pid(s),
            process_ended=state.process_ended,
        )

    def dropped_progress(self, s: Session) -> int:
        """How many ``progress`` events were dropped because the event queue was full."""
        return self._state(s).dropped_progress

    def process_pid(self, s: Session) -> int | None:
        client = self._state(s).client
        return client.pid if client is not None and client.alive else None

    # ------------------------------------------------------------------ process handling

    def _state(self, s: Session) -> _SessionState:
        state = self._sessions.get(s.id)
        if state is None:
            raise AgyDriverError(
                f"Unknown agy session {s.id}. Open it with open() or resume() on this driver first."
            )
        return state

    def _executable(self) -> AgyCommand:
        if self._command is None:
            self._command = locate_agy()
        return self._command

    def _start_guard(self) -> contextlib.AbstractAsyncContextManager[object]:
        """Starts of pre-authorized sessions take turns: they share one ``settings.json``,
        which must hold a session's own directory until its process has loaded the session."""
        if self._grant is None:
            return contextlib.nullcontext()
        return self._preauth_lock

    def _preauth_flags(self, state: _SessionState) -> tuple[str | None, tuple[Path, ...]]:
        """Write the session's ``settings.json`` and return ``(--app-data-dir, --add-dir)``."""
        grant = self._grant
        spec = state.spec
        if grant is None:
            return None, ()
        member_dir = state.gemini_dir if not self._delegate else None
        target = self._app_data_dir
        home = self._gemini_home if self._gemini_home is not None else Path.home() / ".gemini"
        base = home
        if member_dir is not None:
            target = member_dir.parent / "_app" / member_dir.name
            base = member_dir
        add_dirs = _unique_paths((*grant.extra_dirs, *grant.read_dirs))
        relative = relative_app_data_dir(target, base) if target is not None else None
        if target is None or relative is None:
            logger.warning(
                "agy session: the app-data directory %s cannot be written relative to the agy "
                "home %s (another drive?); the session runs with agy's own settings, without "
                "Orchestra's pre-authorization. Put the Orchestra state directory on the same "
                "drive as the home directory to apply it.",
                target,
                home,
            )
            return None, add_dirs
        user_file = self._user_settings_file or home / "antigravity-cli" / "settings.json"
        try:
            user = _read_user_settings(user_file)
            if member_dir is not None:  # a member keeps its own servers: permissions only
                user = {k: v for k, v in user.items() if k == "permissions"}
            settings = agy_settings(grant, spec.worktree, user)
            if settings is None:
                return None, ()
            _write_json_atomic(target / AGY_SETTINGS_FILE_NAME, settings)
        except (OSError, ValueError) as exc:
            logger.warning(
                "agy session: cannot apply the pre-authorization (%s); the session runs with "
                "agy's own settings. Check that %s is valid JSON with lists of rules under "
                "'permissions', and that %s can be written.",
                exc,
                user_file,
                target,
            )
            return None, add_dirs
        return relative, add_dirs

    async def _spawn_client(self, state: _SessionState) -> AcpClient:
        command = self._executable()
        app_data_dir, add_dirs = self._preauth_flags(state)
        # A bare session (a model call, T-046) has no tools: it never skips permissions either
        # (T-184), so a tool call that slipped through would be refused, not run.
        skip_permissions = self._skip_permissions and not state.spec.bare
        argv = build_argv(
            command.argv,
            gemini_dir=state.gemini_dir,
            skip_permissions=skip_permissions,
            app_data_dir=app_data_dir,
            add_dirs=add_dirs,
        )
        new_job: JobObject | None = None
        job = state.job or self._job
        if self._delegate and state.job is None:
            new_job = JobObject()
            job = new_job
        try:
            client = await AcpClient.start(
                argv,
                cwd=state.spec.worktree,
                env={**command.env, **state.spec.env},
                job=job,
                request_timeout=self._request_timeout,
                startup_timeout=self._startup_timeout,
                skip_permissions=skip_permissions,
                allow_mcp_servers=self._allow_mcp_servers,
                permission_handler=(
                    functools.partial(self._refuse_for_delegate, state)
                    if self._delegate
                    else self._permission
                ),
                permission_outcome_handler=(
                    functools.partial(self._member_permission, state)
                    if (not self._delegate and self._member_approval is not None)
                    else None
                ),
                on_notification=lambda c, m, p: self._on_notification(state, c, m, p),
                on_exit=lambda c: self._on_exit(state, c),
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
        return client

    def _mcp_servers(self, spec: SessionSpec) -> list[JsonValue]:
        """The ``mcpServers`` of a session: none for a bare one (a model call, no tools)."""
        if spec.bare:
            return mcp_servers_config(None)
        return mcp_servers_config(self._kernel_mcp, self._extra_mcp)

    async def _respawn_and_load(self, state: _SessionState) -> AcpClient:
        async with self._start_guard():
            client = await self._spawn_client(state)
            try:
                mcp_servers = self._mcp_servers(state.spec)
                await client.request(
                    "session/load",
                    {
                        "sessionId": state.id,
                        "cwd": str(state.spec.worktree),
                        "mcpServers": mcp_servers,
                    },
                )
                model = model_name(state.spec) if state.spec.model else ""
                await self._set_model(client, state.id, model, state)
            except BaseException:
                try:
                    await client.kill()
                finally:
                    self._close_session_job(state)
                raise
        state.client = client
        return client

    def _on_exit(self, state: _SessionState, client: AcpClient) -> None:
        if client is not state.client or state.closed:
            return
        state.client = None
        turn = state.active
        state.active = None
        if turn is not None and turn.interrupted:
            return
        if turn is not None:
            state.process_ended = True
        detail = client.stderr_tail
        reason = (
            f"The agy acp process exited unexpectedly (exit code {client.returncode})"
            f"{f'; stderr: {detail}' if detail else ''}. Retry the turn: the next send() "
            "starts a new process and reloads the session."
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

    # ------------------------------------------------------------------ notifications

    def _on_notification(
        self,
        state: _SessionState,
        client: AcpClient,
        method: str,
        params: Mapping[str, JsonValue],
    ) -> None:
        if client is not state.client or state.closed or method != "session/update":
            return
        turn = state.active
        if turn is None:
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind == "agent_message_chunk":
            self._on_message_chunk(state, turn, update)
        elif kind == "tool_call":
            self._on_tool_call(state, turn, update)
        elif kind == "tool_call_update":
            self._on_tool_call_update(state, update)
        elif kind == "usage_update":
            with contextlib.suppress(ValidationError):
                turn.last_usage = AcpUsage.model_validate(update.get("usage") or update)

    def _on_message_chunk(
        self, state: _SessionState, turn: _ActiveTurn, update: Mapping[str, JsonValue]
    ) -> None:
        content = update.get("content")
        if not isinstance(content, dict) or content.get("type") != "text":
            return
        text = content.get("text")
        if not isinstance(text, str) or not text:
            return
        turn.text_chunks.append(text)
        turn.pending_progress += text
        if "\n" in turn.pending_progress:
            head, tail = turn.pending_progress.rsplit("\n", 1)
            if not tail.strip() and (quota_line := extract_quota_tail_line(head)) is not None:
                before = head[: head.rfind(quota_line)].strip()
                if before:
                    self._emit(state, Progress(turn=Turn(id=turn.id), text=before))
                turn.pending_progress = quota_line
            else:
                turn.pending_progress = tail
                stripped = head.strip()
                if stripped:
                    self._emit(state, Progress(turn=Turn(id=turn.id), text=stripped))

    def _emit_prompt_rate_limit(
        self,
        state: _SessionState,
        turn: _ActiveTurn,
        raw: JsonValue,
        result: PromptResult,
        full_text: str,
    ) -> bool:
        rate_limit = prompt_rate_limit(raw, result, full_text, now=self._clock.now())
        if rate_limit is None:
            return False
        if is_quota_tail_line(turn.pending_progress.strip()):
            turn.pending_progress = ""
        self._flush_progress(state, turn)
        turn.terminated = True
        self._emit(state, ErrorEvent(turn=Turn(id=turn.id), error=rate_limit))
        return True

    def _flush_progress(self, state: _SessionState, turn: _ActiveTurn) -> None:
        stripped = turn.pending_progress.strip()
        turn.pending_progress = ""
        if stripped:
            self._emit(state, Progress(turn=Turn(id=turn.id), text=stripped))

    def _on_tool_call(
        self, state: _SessionState, turn: _ActiveTurn, update: Mapping[str, JsonValue]
    ) -> None:
        call_id = update.get("toolCallId")
        if not isinstance(call_id, str) or call_id in turn.tools_seen:
            return
        turn.tools_seen.add(call_id)
        title = update.get("title")
        kind = update.get("kind")
        name = (
            title
            if isinstance(title, str) and title
            else (kind if isinstance(kind, str) and kind else "tool")
        )
        raw_input = update.get("rawInput")
        summary = tool_summary(name, raw_input if isinstance(raw_input, dict) else None)
        self._emit(state, ToolStep(turn=Turn(id=turn.id), name=name, summary=summary))

    def _on_tool_call_update(self, state: _SessionState, update: Mapping[str, JsonValue]) -> None:
        if not self._delegate or update.get("status") != "failed":
            return
        call_id = update.get("toolCallId")
        if isinstance(call_id, str) and call_id in state.refused_call_ids:
            return
        raw_output = update.get("rawOutput")
        if not isinstance(raw_output, str) or not raw_output.lstrip().lower().startswith(
            "permission check failed"
        ):
            return
        if isinstance(call_id, str):
            state.refused_call_ids.add(call_id)
        state.denied.append(
            DeniedAction(
                action=_tool_call_action(update),
                reason="refused by agy policy",
                kind="policy",
            )
        )

    # ------------------------------------------------------------------ event queue

    def _handle_prompt_rpc_error(
        self, state: _SessionState, turn: _ActiveTurn, exc: AgyRpcError
    ) -> None:
        if turn.interrupted:
            self._emit_interrupted_once(state, turn, "Turn cancelled")
            return
        if state.closed:
            return
        turn.terminated = True
        classified = classify_error(
            {"code": exc.code, "message": exc.rpc_message, "data": exc.data},
            now=self._clock.now(),
        )
        error = classified.error
        if isinstance(error, ExecutionError) and exc.code == JSONRPC_INVALID_PARAMS:
            error = error.model_copy(update={"input_rejected": True})
        self._emit(state, ErrorEvent(turn=Turn(id=turn.id), error=error))

    def _emit_interrupted_once(self, state: _SessionState, turn: _ActiveTurn, raw: str) -> None:
        if not self._member_mode or turn.terminated or state.closed:
            return
        turn.terminated = True
        self._emit(
            state,
            ErrorEvent(
                turn=Turn(id=turn.id),
                error=ExecutionError(category="transient", raw=raw),
            ),
        )

    def _emit(self, state: _SessionState, event: DriverEvent) -> None:
        """Queue an event. Only ``Progress`` is dropped when the queue is full."""
        if isinstance(event, Progress) and state.queue.qsize() >= self._queue_size:
            state.dropped_progress += 1
            return
        state.queue.put_nowait(event)


def _unique_paths(paths: Sequence[Path]) -> tuple[Path, ...]:
    return tuple(dict.fromkeys(paths))


def _read_user_settings(path: Path) -> dict[str, JsonValue]:
    """The user's own agy settings, read only; ``{}`` when there is no such file. Raises
    ``ValueError`` when the file is not a JSON object and ``OSError`` when it cannot be read."""
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    try:
        data: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise UnreadableSettingsError(f"{path} does not hold a JSON object")
    return cast("dict[str, JsonValue]", data)


def _write_json_atomic(path: Path, data: Mapping[str, JsonValue]) -> None:
    """Write ``data`` as UTF-8 JSON: a whole new file next to ``path``, then a rename."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(path)
