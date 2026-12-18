"""One ``codex app-server`` process speaking JSON-RPC over stdio (EXE-02).

The class owns the child process, request numbering, per-request timeouts and the read loop.
Notifications are handed to a synchronous callback; the callback must not block.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import JsonValue

from orchestra.drivers.codex.errors import (
    AppServerExitedError,
    CodexDriverError,
    RequestTimeoutError,
    RpcError,
)
from orchestra.drivers.process import CliProcess, RawLineCallback, spawn_cli
from orchestra.drivers.winjob import JobObject

logger = logging.getLogger(__name__)

STDERR_TAIL_BYTES = 4096
READ_CHUNK_BYTES = 64 * 1024
JSONRPC_METHOD_NOT_FOUND = -32601
JSONRPC_INTERNAL_ERROR = -32603

NotificationHandler = Callable[[str, Mapping[str, JsonValue]], None]
ExitHandler = Callable[["AppServer"], None]


@dataclass(frozen=True, slots=True)
class ServerReply:
    """The answer to a server request: the JSON-RPC ``result``, and what to do once it has been
    written (for example a ``turn/steer`` that must come after the decision)."""

    result: JsonValue
    after: Callable[[], Awaitable[None]] | None = None


RequestHandler = Callable[[str, Mapping[str, JsonValue]], Awaitable[ServerReply | None]]
"""Answers a request the server sends to us; ``None`` means "no such method" (-32601). It runs
in its own task, so it may wait as long as it needs without blocking the read loop."""


@dataclass(frozen=True, slots=True)
class _Pending:
    method: str
    future: "asyncio.Future[JsonValue]"


class AppServer:
    """A started app-server child. Create with :meth:`start`; end with :meth:`stop`/:meth:`kill`."""

    def __init__(
        self,
        proc: CliProcess,
        *,
        request_timeout: float,
        on_notification: NotificationHandler,
        on_exit: ExitHandler,
        on_raw_line: RawLineCallback | None = None,
        on_request: RequestHandler | None = None,
    ) -> None:
        self._on_request = on_request
        self._proc = proc
        self._timeout = request_timeout
        self._on_notification = on_notification
        self._on_exit = on_exit
        self._on_raw_line = on_raw_line
        self._next_id = 0
        self._pending: dict[int, _Pending] = {}
        self._background: set[asyncio.Task[None]] = set()
        self._write_lock = asyncio.Lock()
        self._stderr_tail = b""
        self._closing = False
        self._exited = False
        self._reader = asyncio.create_task(self._read_loop(), name="codex-stdout")
        self._stderr_task = asyncio.create_task(self._drain_stderr(), name="codex-stderr")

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
        client_info: Mapping[str, JsonValue],
        on_notification: NotificationHandler,
        on_exit: ExitHandler,
        on_raw_line: RawLineCallback | None = None,
        on_request: RequestHandler | None = None,
    ) -> "AppServer":
        """Spawn the child and complete the ``initialize`` / ``initialized`` handshake."""
        proc = await spawn_cli(list(argv), cwd=cwd, job=job, extra_env=env)
        server = cls(
            proc,
            request_timeout=request_timeout,
            on_notification=on_notification,
            on_exit=on_exit,
            on_raw_line=on_raw_line,
            on_request=on_request,
        )
        try:
            await server.request(
                "initialize", {"clientInfo": dict(client_info)}, timeout_s=startup_timeout
            )
            await server.notify("initialized")
        except CodexDriverError as exc:
            tail = server.stderr_tail
            await server.kill()
            raise CodexDriverError(
                f"{exc} The app-server process did not finish its start-up handshake"
                f"{f' (stderr: {tail})' if tail else ''}. Check that `codex app-server` runs "
                "in a terminal and that you are logged in (`codex login`)."
            ) from exc
        return server

    @property
    def pid(self) -> int:
        return self._proc.pid

    @property
    def alive(self) -> bool:
        return not self._exited and self._proc.returncode is None

    @property
    def stderr_tail(self) -> str:
        return self._stderr_tail.decode("utf-8", errors="replace").strip()

    async def request(
        self, method: str, params: Mapping[str, JsonValue], *, timeout_s: float | None = None
    ) -> JsonValue:
        """Send a request and wait for its result.

        Raises :class:`RequestTimeoutError`, :class:`AppServerExitedError` or
        :class:`RpcError`.
        """
        limit = self._timeout if timeout_s is None else timeout_s
        if not self.alive:
            raise AppServerExitedError(
                f"Cannot send {method}: the codex app-server process has already exited. "
                "The driver restarts it on the next call; retry the operation."
            )
        self._next_id += 1
        rid = self._next_id
        future: asyncio.Future[JsonValue] = asyncio.get_running_loop().create_future()
        self._pending[rid] = _Pending(method, future)
        try:
            await self._send(
                {"jsonrpc": "2.0", "id": rid, "method": method, "params": dict(params)}
            )
            return await asyncio.wait_for(future, limit)
        except TimeoutError:
            raise RequestTimeoutError(
                f"codex app-server did not answer {method} within {limit:g} s. The process is "
                "probably stuck. The driver restarts it and resumes open sessions; retry the "
                "operation, and raise the request timeout if the machine is slow."
            ) from None
        finally:
            self._pending.pop(rid, None)

    async def notify(self, method: str, params: Mapping[str, JsonValue] | None = None) -> None:
        message: dict[str, JsonValue] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = dict(params)
        await self._send(message)

    async def stop(self, grace_seconds: float = 5.0) -> None:
        """Close stdin and wait for a clean exit; kill the process tree after the grace time."""
        self._closing = True
        await self._proc.shutdown(grace_seconds)
        await self._finish()

    async def kill(self) -> None:
        """End the process tree immediately (used for a stuck server)."""
        self._closing = True
        await self._proc.kill_tree()
        await self._finish()

    async def _finish(self) -> None:
        tasks = [t for t in (self._reader, self._stderr_task) if not t.done()]
        if tasks:
            _, unfinished = await asyncio.wait(tasks, timeout=2.0)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
        self._fail_pending(
            AppServerExitedError(
                "The codex app-server process was stopped while a request was pending. "
                "Retry the operation."
            )
        )

    async def _send(self, message: Mapping[str, JsonValue]) -> None:
        line = json.dumps(message, ensure_ascii=False) + "\n"
        async with self._write_lock:
            try:
                await self._proc.write_stdin(line)
            except (OSError, RuntimeError) as exc:
                raise AppServerExitedError(
                    f"Writing to the codex app-server failed ({exc}); the process has probably "
                    "exited. The driver restarts it on the next call; retry the operation."
                ) from exc

    def _fail_pending(self, error: Exception) -> None:
        for pending in list(self._pending.values()):
            if not pending.future.done():
                pending.future.set_exception(error)
        self._pending.clear()

    async def _read_loop(self) -> None:
        # Read raw chunks and split lines here: StreamReader.readline() has a 64 KiB limit and
        # a long command output line would otherwise be dropped.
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
        except asyncio.CancelledError:
            raise
        except (OSError, ValueError):
            logger.exception("reading codex app-server stdout failed")
        finally:
            self._exited = True
            detail = self.stderr_tail
            self._fail_pending(
                AppServerExitedError(
                    "The codex app-server process exited while a request was pending"
                    f"{f' (stderr: {detail})' if detail else ''}. The driver restarts it on "
                    "the next call; retry the operation."
                )
            )
            if not self._closing:
                self._on_exit(self)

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
            logger.debug("reading codex app-server stderr failed", exc_info=True)

    def _handle_line(self, raw: bytes) -> None:
        text = raw.decode("utf-8", errors="replace").strip()
        if not text:
            return
        if self._on_raw_line is not None:
            self._on_raw_line("stdout", text)
        try:
            message: JsonValue = json.loads(text)
        except ValueError:
            logger.warning("ignoring non-JSON line from codex app-server: %.200s", text)
            return
        if not isinstance(message, dict):
            logger.warning("ignoring non-object message from codex app-server: %.200s", text)
            return
        message_id = message.get("id")
        method = message.get("method")
        if isinstance(method, str) and message_id is not None:
            params = message.get("params")
            self._serve_request(message_id, method, params if isinstance(params, dict) else {})
        elif isinstance(method, str):
            params = message.get("params")
            try:
                self._on_notification(method, params if isinstance(params, dict) else {})
            except Exception:
                logger.exception("handling codex notification %s failed", method)
        elif isinstance(message_id, int):
            self._resolve(message_id, message)

    def _resolve(self, message_id: int, message: Mapping[str, JsonValue]) -> None:
        pending = self._pending.get(message_id)
        if pending is None or pending.future.done():
            return
        future = pending.future
        error = message.get("error")
        if isinstance(error, dict):
            code = error.get("code")
            text = error.get("message")
            future.set_exception(
                RpcError(
                    pending.method,
                    code if isinstance(code, int) else None,
                    text if isinstance(text, str) else json.dumps(error)[:300],
                )
            )
        else:
            future.set_result(message.get("result"))

    def _serve_request(
        self, message_id: JsonValue, method: str, params: Mapping[str, JsonValue]
    ) -> None:
        """Answer a request of the server in a task of its own, so that the read loop goes on
        (an approval can wait for the user for minutes). Every request is answered once."""
        if self._on_request is None:
            self._reject_server_request(message_id, method)
            return
        task = asyncio.create_task(self._answer_request(message_id, method, params))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _answer_request(
        self, message_id: JsonValue, method: str, params: Mapping[str, JsonValue]
    ) -> None:
        handler = self._on_request
        assert handler is not None  # noqa: S101 - _serve_request checked
        try:
            reply = await handler(method, params)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("handling codex server request %s failed", method)
            await self._send_quietly(
                {
                    "jsonrpc": "2.0",
                    "id": message_id,
                    "error": {
                        "code": JSONRPC_INTERNAL_ERROR,
                        "message": f"Orchestra could not handle server request {method}",
                    },
                }
            )
            return
        if reply is None:
            logger.warning("refusing server request %s from codex app-server", method)
            await self._send_quietly(self._not_found(message_id, method))
            return
        await self._send_quietly({"jsonrpc": "2.0", "id": message_id, "result": reply.result})
        if reply.after is not None:
            try:
                await reply.after()
            except Exception:
                logger.exception("the follow-up to codex server request %s failed", method)

    @staticmethod
    def _not_found(message_id: JsonValue, method: str) -> dict[str, JsonValue]:
        return {
            "jsonrpc": "2.0",
            "id": message_id,
            "error": {
                "code": JSONRPC_METHOD_NOT_FOUND,
                "message": f"Orchestra does not handle server request {method}",
            },
        }

    def _reject_server_request(self, message_id: JsonValue, method: str) -> None:
        """Answer a server-to-client request with an error so the server never waits for us
        (an executor thread never asks: approvalPolicy ``never``)."""
        logger.warning("refusing server request %s from codex app-server", method)
        task = asyncio.create_task(self._send_quietly(self._not_found(message_id, method)))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _send_quietly(self, message: Mapping[str, JsonValue]) -> None:
        with contextlib.suppress(CodexDriverError):
            await self._send(message)
