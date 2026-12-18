"""One ``agy acp`` JSON-RPC child process and a bounded one-shot command runner (EXE-04, EXE-06).

:class:`AcpClient` owns the child process, JSON-RPC request numbering, per-request timeouts,
incoming server requests (auto-approving ``session/request_permission`` when configured), and the
stdout/stderr read loops.
"""

import asyncio
import contextlib
import json
import logging
import re
from collections.abc import Awaitable, Callable, Collection, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import JsonValue

from orchestra.drivers.agy.errors import (
    AgyCommandError,
    AgyDriverError,
    AgyProcessExitedError,
    AgyRequestTimeoutError,
    AgyRpcError,
)
from orchestra.drivers.agy.protocol import is_allowed_mcp_call, parse_line, permission_outcome
from orchestra.drivers.process import CliProcess, RawLineCallback, spawn_cli
from orchestra.drivers.winjob import JobObject

logger = logging.getLogger(__name__)

STDERR_TAIL_BYTES = 4096
READ_CHUNK_BYTES = 64 * 1024
JSONRPC_METHOD_NOT_FOUND = -32601
# glog info lines ("I1207 21:52:25.1 file.go:12] ...") are noise, not errors.
_GLOG_INFO = re.compile(r"^(?:ERROR: logging before google\.Init: )?I\d{4} ")

PermissionHandler = Callable[[Mapping[str, JsonValue]], Awaitable[bool]]
"""Decides a ``session/request_permission`` request (its ``params``): ``True`` selects an allow
option, ``False`` a reject option (T-079)."""
PermissionOutcomeHandler = Callable[[Mapping[str, JsonValue]], Awaitable[dict[str, JsonValue]]]
"""Decides a ``session/request_permission`` request and returns the ACP ``outcome`` object."""
NotificationHandler = Callable[["AcpClient", str, Mapping[str, JsonValue]], None]
ExitHandler = Callable[["AcpClient"], None]


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True, slots=True)
class _Pending:
    method: str
    future: "asyncio.Future[JsonValue]"


def _tail(stderr: bytes) -> str:
    lines = stderr.decode("utf-8", errors="replace").splitlines()
    return "\n".join(line for line in lines if line.strip() and not _GLOG_INFO.match(line)).strip()


class AcpClient:
    """A started ``agy acp`` child speaking JSON-RPC 2.0 over stdio."""

    def __init__(
        self,
        proc: CliProcess,
        *,
        request_timeout: float,
        skip_permissions: bool,
        on_notification: NotificationHandler,
        on_exit: ExitHandler,
        on_raw_line: RawLineCallback | None = None,
        allow_mcp_servers: Collection[str] = (),
        permission_handler: PermissionHandler | None = None,
        permission_outcome_handler: PermissionOutcomeHandler | None = None,
    ) -> None:
        self._allow_mcp_servers = frozenset(allow_mcp_servers)
        self._permission_handler = permission_handler
        self._permission_outcome_handler = permission_outcome_handler
        self._proc = proc
        self._timeout = request_timeout
        self._skip_permissions = skip_permissions
        self._on_notification = on_notification
        self._on_exit = on_exit
        self._on_raw_line = on_raw_line
        self._next_id = 0
        self._pending: dict[int, _Pending] = {}
        self._background: set[asyncio.Task[None]] = set()
        self._write_lock = asyncio.Lock()
        self._stderr_tail = b""
        self.expected_exit = False
        self._exited = False
        self._reader = asyncio.create_task(self._read_loop(), name="agy-acp-stdout")
        self._stderr_task = asyncio.create_task(self._drain_stderr(), name="agy-acp-stderr")

    @classmethod
    async def start(
        cls,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        job: JobObject | None,
        request_timeout: float,
        startup_timeout: float,
        skip_permissions: bool,
        on_notification: NotificationHandler,
        on_exit: ExitHandler,
        on_raw_line: RawLineCallback | None = None,
        allow_mcp_servers: Collection[str] = (),
        permission_handler: PermissionHandler | None = None,
        permission_outcome_handler: PermissionOutcomeHandler | None = None,
    ) -> "AcpClient":
        """Spawn ``agy acp`` and complete the ACP ``initialize`` handshake."""
        try:
            proc = await spawn_cli(list(argv), cwd=cwd, job=job, extra_env=env)
        except OSError as exc:
            raise AgyDriverError(
                f"Could not start {argv[0]}: {exc}. Check that the file exists and can be run "
                "(`agy --version` in a terminal) and that the working directory exists, "
                "then retry."
            ) from exc
        client = cls(
            proc,
            request_timeout=request_timeout,
            skip_permissions=skip_permissions,
            on_notification=on_notification,
            on_exit=on_exit,
            on_raw_line=on_raw_line,
            allow_mcp_servers=allow_mcp_servers,
            permission_handler=permission_handler,
            permission_outcome_handler=permission_outcome_handler,
        )
        try:
            await client.request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientInfo": {"name": "orchestra", "version": "0.1"},
                    "clientCapabilities": {},
                },
                timeout_s=startup_timeout,
            )
        except AgyDriverError as exc:
            tail = client.stderr_tail
            await client.kill()
            raise AgyDriverError(
                f"{exc} The `agy acp` process did not finish its start-up handshake"
                f"{f' (stderr: {tail})' if tail else ''}. Check that `agy --version` runs in "
                "a terminal and that you are logged in (`agy` in a terminal)."
            ) from exc
        return client

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def returncode(self) -> int | None:
        return self._proc.returncode

    @property
    def alive(self) -> bool:
        return not self._exited and self._proc.returncode is None

    @property
    def stderr_tail(self) -> str:
        return _tail(self._stderr_tail)

    async def request(
        self,
        method: str,
        params: Mapping[str, JsonValue] | None = None,
        *,
        timeout_s: float | None = None,
        use_default_timeout: bool = True,
    ) -> JsonValue:
        """Send a JSON-RPC request and wait for its result.

        Pass ``use_default_timeout=False`` (with ``timeout_s=None``) for unbounded requests
        such as ``session/prompt``.
        """
        limit = self._timeout if (timeout_s is None and use_default_timeout) else timeout_s
        if not self.alive:
            raise AgyProcessExitedError(
                f"Cannot send {method}: the agy acp process has already exited. "
                "The driver restarts it and reloads the session on the next send(); retry."
            )
        self._next_id += 1
        rid = self._next_id
        future: asyncio.Future[JsonValue] = asyncio.get_running_loop().create_future()
        self._pending[rid] = _Pending(method, future)
        try:
            await self._send(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": dict(params or {})}
            )
            if limit is None:
                return await future
            return await asyncio.wait_for(future, limit)
        except TimeoutError:
            raise AgyRequestTimeoutError(
                f"`agy acp` did not answer {method} within {limit:g} s. Check your network "
                "connection and login (`agy` in a terminal), then retry."
            ) from None
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: Mapping[str, JsonValue] | None = None) -> None:
        """Send a JSON-RPC notification (no response expected)."""
        if not self.alive:
            return
        await self._send({"jsonrpc": "2.0", "method": method, "params": dict(params or {})})

    async def _send(self, message: Mapping[str, JsonValue]) -> None:
        line = json.dumps(message, ensure_ascii=False) + "\n"
        async with self._write_lock:
            try:
                await self._proc.write_stdin(line)
            except (OSError, RuntimeError) as exc:
                raise AgyProcessExitedError(
                    f"Writing to the agy acp process failed ({exc}); it has probably exited. "
                    "The driver restarts it and reloads the session on the next send(); retry."
                ) from exc

    async def stop(self, grace_seconds: float = 5.0) -> None:
        """Close stdin and wait for a clean exit; kill the process tree after the grace time."""
        self.expected_exit = True
        await self._proc.shutdown(grace_seconds)
        await self._finish()

    async def kill(self) -> None:
        """End the process tree immediately."""
        self.expected_exit = True
        await self._proc.kill_tree()
        await self._finish()

    async def _finish(self) -> None:
        tasks = [t for t in (self._reader, self._stderr_task, *self._background) if not t.done()]
        if tasks:
            _, unfinished = await asyncio.wait(tasks, timeout=2.0)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)

    async def _read_loop(self) -> None:
        buffer = b""
        try:
            while True:
                chunk = await self._proc.stdout.read(READ_CHUNK_BYTES)
                if not chunk:
                    break
                buffer += chunk
                *lines, buffer = buffer.split(b"\n")
                for raw in lines:
                    self._handle_line(raw)
            if buffer.strip():
                self._handle_line(buffer)
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError):
            logger.exception("reading agy acp stdout failed")
        finally:
            self._exited = True
            if not self.expected_exit:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._proc.proc.wait(), timeout=1.0)
                await asyncio.wait({self._stderr_task}, timeout=1.0)
                try:
                    self._on_exit(self)
                except Exception:
                    logger.exception("handling the exit of the agy acp process failed")
            self._fail_pending()

    def _fail_pending(self) -> None:
        tail = self.stderr_tail
        exc = AgyProcessExitedError(
            f"The agy acp process exited unexpectedly (code {self._proc.returncode})"
            f"{f'; stderr: {tail}' if tail else ''}. Retry the turn."
        )
        for pending in self._pending.values():
            if not pending.future.done():
                pending.future.set_exception(exc)

    async def _drain_stderr(self) -> None:
        try:
            while True:
                chunk = await self._proc.stderr.read(READ_CHUNK_BYTES)
                if not chunk:
                    return
                self._stderr_tail = (self._stderr_tail + chunk)[-STDERR_TAIL_BYTES:]
                if self._on_raw_line is not None:
                    for line in chunk.decode("utf-8", errors="replace").splitlines():
                        if line:
                            self._on_raw_line("stderr", line)
        except (OSError, ValueError):
            logger.debug("reading agy acp stderr failed", exc_info=True)

    def _handle_line(self, raw: bytes) -> None:
        if self._on_raw_line is not None:
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if text:
                self._on_raw_line("stdout", text)
        message = parse_line(raw)
        if message is None:
            if raw.strip():
                logger.warning("ignoring a non-JSON line from agy acp: %.200r", raw)
            return
        if "id" in message and "method" not in message:
            self._handle_response(message)
        elif "id" in message and "method" in message:
            self._spawn_bg(self._handle_server_request(message))
        elif "method" in message:
            method = message["method"]
            params = message.get("params")
            if isinstance(method, str):
                mapping = params if isinstance(params, dict) else {}
                try:
                    self._on_notification(self, method, mapping)
                except Exception:
                    logger.exception("handling agy acp notification %s failed", method)

    def _handle_response(self, message: Mapping[str, JsonValue]) -> None:
        rid = message.get("id")
        if not isinstance(rid, int):
            return
        pending = self._pending.get(rid)
        if pending is None or pending.future.done():
            return
        error = message.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            msg = error.get("message")
            pending.future.set_exception(
                AgyRpcError(
                    pending.method,
                    code if isinstance(code, int) else -1,
                    msg if isinstance(msg, str) else json.dumps(error, ensure_ascii=False),
                    error.get("data"),
                )
            )
            return
        pending.future.set_result(message.get("result"))

    async def _handle_server_request(self, message: Mapping[str, JsonValue]) -> None:
        rid = message.get("id")
        method = message.get("method")
        if rid is None or not isinstance(method, str):
            return
        params = message.get("params")
        if method == "session/request_permission":
            if self._skip_permissions or is_allowed_mcp_call(params, self._allow_mcp_servers):
                outcome = permission_outcome(params, allow=True)
            elif self._permission_outcome_handler is not None and isinstance(params, dict):
                try:
                    outcome = await self._permission_outcome_handler(params)
                except asyncio.CancelledError:
                    outcome = permission_outcome(params, allow=False)
                    if self.alive:
                        with contextlib.suppress(AgyProcessExitedError):
                            await self._send(
                                {"jsonrpc": "2.0", "id": rid, "result": {"outcome": outcome}}
                            )
                    raise
                except Exception:
                    logger.exception("deciding an agy permission request failed; refusing it")
                    outcome = permission_outcome(params, allow=False)
            elif self._permission_handler is not None and isinstance(params, dict):
                allow = False
                try:
                    allow = await self._permission_handler(params)
                except Exception:
                    logger.exception("deciding an agy permission request failed; refusing it")
                outcome = permission_outcome(params, allow)
            else:
                outcome = permission_outcome(params, allow=False)
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": rid,
                    "result": {"outcome": outcome},
                }
            )
            return
        await self._send(
            {
                "jsonrpc": "2.0",
                "id": rid,
                "error": {"code": JSONRPC_METHOD_NOT_FOUND, "message": f"Unsupported: {method}"},
            }
        )

    def _spawn_bg(self, coro: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(coro)
        self._background.add(task)
        task.add_done_callback(self._background.discard)


async def run_command(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    job: JobObject | None,
    timeout_s: float,
    purpose: str,
) -> CommandResult:
    """Run a short ``agy`` command to completion; end its process tree when it overruns.

    Raises :class:`AgyCommandError` (cause + next step) when it cannot start or times out; a
    non-zero exit is returned, not raised, so the caller can word the failure for its purpose.
    """
    try:
        proc = await spawn_cli(list(argv), cwd=cwd, job=job, extra_env=env)
    except OSError as exc:
        raise AgyCommandError(
            f"Could not start {argv[0]} for {purpose}: {exc}. Check that `agy --version` works "
            "in a terminal and that the working directory exists, then retry."
        ) from exc
    proc.stdin.close()
    try:
        async with asyncio.timeout(timeout_s):
            out, err, code = await asyncio.gather(
                proc.stdout.read(), proc.stderr.read(), proc.proc.wait()
            )
    except TimeoutError:
        await proc.kill_tree()
        raise AgyCommandError(
            f"agy did not finish {purpose} within {timeout_s:g} s and was ended. Check your "
            "network connection and login (`agy` in a terminal), then retry; raise the "
            "timeout if the machine is slow."
        ) from None
    except BaseException:
        await proc.kill_tree()
        raise
    return CommandResult(code, out.decode("utf-8", errors="replace"), _tail(err))
