"""One ``claude`` stream-json child process (EXE-03).

The class owns the process, the read loop and control-request bookkeeping. Messages that are not
control responses are handed to a synchronous callback, which must not block.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import JsonValue, ValidationError

from orchestra.drivers.claude.errors import (
    ClaudeDriverError,
    ClaudeProcessExitedError,
    ClaudeRequestTimeoutError,
)
from orchestra.drivers.claude.protocol import ControlResponse, control_request, parse_line
from orchestra.drivers.process import CliProcess, RawLineCallback, spawn_cli
from orchestra.drivers.winjob import JobObject

logger = logging.getLogger(__name__)

STDERR_TAIL_BYTES = 4096
READ_CHUNK_BYTES = 64 * 1024

MessageHandler = Callable[["ClaudeProc", dict[str, JsonValue]], None]
ExitHandler = Callable[["ClaudeProc"], None]
ControlHandler = Callable[[dict[str, JsonValue]], Awaitable[dict[str, JsonValue]]]
"""Answers one ``can_use_tool`` control request (the request body: ``tool_name``, ``input``...)
with the response body (``{"behavior": "allow", "updatedInput": ...}`` or ``{"behavior":
"deny", "message": ...}``). It runs as its own task and is cancelled when the CLI withdraws the
request or the process ends. An exception is answered with a refusal."""


@dataclass(frozen=True, slots=True)
class ControlReply:
    """The answer to a control request: ``ok`` is False for ``subtype: "error"``."""

    ok: bool
    body: dict[str, JsonValue]
    error: str | None = None


class ClaudeProc:
    """A started ``claude`` child. Create with :meth:`start`; end with :meth:`stop`/:meth:`kill`."""

    def __init__(
        self,
        proc: CliProcess,
        *,
        on_message: MessageHandler,
        on_exit: ExitHandler,
        on_raw_line: RawLineCallback | None = None,
        on_control: ControlHandler | None = None,
    ) -> None:
        self._proc = proc
        self._on_control = on_control
        self._answering: dict[str, asyncio.Task[None]] = {}
        self._on_message = on_message
        self._on_exit = on_exit
        self._on_raw_line = on_raw_line
        self._next_id = 0
        self._pending: dict[str, asyncio.Future[ControlReply]] = {}
        self._background: set[asyncio.Task[None]] = set()
        self._write_lock = asyncio.Lock()
        self._stderr_tail = b""
        self.expected_exit = False
        self._exited = False
        self._reader = asyncio.create_task(self._read_loop(), name="claude-stdout")
        self._stderr_task = asyncio.create_task(self._drain_stderr(), name="claude-stderr")

    @classmethod
    async def start(
        cls,
        argv: Sequence[str],
        *,
        cwd: Path,
        env: Mapping[str, str],
        job: JobObject | None,
        on_message: MessageHandler,
        on_exit: ExitHandler,
        on_raw_line: RawLineCallback | None = None,
        on_control: ControlHandler | None = None,
    ) -> "ClaudeProc":
        try:
            proc = await spawn_cli(list(argv), cwd=cwd, job=job, extra_env=env)
        except OSError as exc:
            raise ClaudeDriverError(
                f"Could not start {argv[0]}: {exc}. Check that the file exists and can be run "
                "(`claude --version` in a terminal) and that the working directory exists, "
                "then retry."
            ) from exc
        return cls(
            proc,
            on_message=on_message,
            on_exit=on_exit,
            on_raw_line=on_raw_line,
            on_control=on_control,
        )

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
        return self._stderr_tail.decode("utf-8", errors="replace").strip()

    async def send(self, message: Mapping[str, JsonValue]) -> None:
        """Write one JSON line to stdin."""
        if not self.alive:
            raise ClaudeProcessExitedError(
                "Cannot write to the claude process: it has already exited. The driver starts "
                "a new process with --resume on the next send(); retry the operation."
            )
        line = json.dumps(message, ensure_ascii=False) + "\n"
        async with self._write_lock:
            try:
                await self._proc.write_stdin(line)
            except (OSError, RuntimeError) as exc:
                raise ClaudeProcessExitedError(
                    f"Writing to the claude process failed ({exc}); it has probably exited. "
                    "The driver starts a new process with --resume on the next send(); retry "
                    "the operation."
                ) from exc

    async def request(self, payload: dict[str, JsonValue], timeout_s: float) -> ControlReply:
        """Send a control request and wait for its response."""
        self._next_id += 1
        rid = f"orc-{self._next_id}"
        subtype = payload.get("subtype")
        future: asyncio.Future[ControlReply] = asyncio.get_running_loop().create_future()
        self._pending[rid] = future
        try:
            await self.send(control_request(rid, payload))
            return await asyncio.wait_for(future, timeout_s)
        except TimeoutError:
            raise ClaudeRequestTimeoutError(
                f"claude did not answer the {subtype} control request within {timeout_s:g} s. "
                "The process may be stuck; the driver ends it when this blocks an interrupt. "
                "Retry, and raise the timeout if the machine is slow."
            ) from None
        finally:
            self._pending.pop(rid, None)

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
        tasks = [t for t in (self._reader, self._stderr_task) if not t.done()]
        if tasks:
            _, unfinished = await asyncio.wait(tasks, timeout=2.0)
            for task in unfinished:
                task.cancel()
            await asyncio.gather(*unfinished, return_exceptions=True)
        self._cancel_answering()
        self._fail_pending("The claude process was stopped while a request was pending.")

    def _cancel_answering(self) -> None:
        for task in list(self._answering.values()):
            task.cancel()
        self._answering.clear()

    def _fail_pending(self, reason: str) -> None:
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(
                    ClaudeProcessExitedError(
                        f"{reason} Retry the operation after the session is resumed."
                    )
                )
        self._pending.clear()

    async def _read_loop(self) -> None:
        # Raw chunks, not readline(): the init message exceeds the 64 KiB readline limit.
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
            logger.exception("reading claude stdout failed")
        finally:
            self._exited = True
            self._cancel_answering()
            detail = self.stderr_tail
            self._fail_pending(
                "The claude process exited while a request was pending"
                f"{f' (stderr: {detail})' if detail else ''}."
            )
            if not self.expected_exit:
                try:
                    self._on_exit(self)
                except Exception:
                    logger.exception("handling the exit of the claude process failed")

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
            logger.debug("reading claude stderr failed", exc_info=True)

    def _handle_line(self, raw: bytes) -> None:
        if self._on_raw_line is not None:
            text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if text:
                self._on_raw_line("stdout", text)
        message = parse_line(raw)
        if message is None:
            if raw.strip():
                logger.warning("ignoring a non-JSON line from claude: %.200r", raw)
            return
        kind = message.get("type")
        if kind == "control_response":
            self._resolve(message)
        elif kind == "control_request":
            self._on_control_request(message)
        elif kind == "control_cancel_request":
            rid = message.get("request_id")
            task = self._answering.pop(rid, None) if isinstance(rid, str) else None
            if task is not None:
                task.cancel()
        else:
            try:
                self._on_message(self, message)
            except Exception:
                logger.exception("handling a claude %s message failed", kind)

    def _resolve(self, message: dict[str, JsonValue]) -> None:
        try:
            parsed = ControlResponse.model_validate(message)
        except ValidationError:
            logger.warning("ignoring a malformed control_response", exc_info=True)
            return
        body = parsed.response
        future = self._pending.get(body.request_id)
        if future is None or future.done():
            return
        ok = body.subtype != "error"
        future.set_result(ControlReply(ok=ok, body=body.response or {}, error=body.error))

    def _on_control_request(self, message: dict[str, JsonValue]) -> None:
        rid = message.get("request_id")
        request = message.get("request")
        if (
            self._on_control is None
            or not isinstance(rid, str)
            or not isinstance(request, dict)
            or request.get("subtype") != "can_use_tool"
        ):
            self._refuse(message)
            return
        task = asyncio.create_task(self._answer(rid, request, self._on_control))
        self._answering[rid] = task
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _answer(
        self, rid: str, request: dict[str, JsonValue], handler: ControlHandler
    ) -> None:
        body: dict[str, JsonValue]
        try:
            body = await handler(request)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("answering a claude permission request failed; refusing it")
            body = {"behavior": "deny", "message": "Orchestra could not ask for approval."}
        finally:
            self._answering.pop(rid, None)
        inner: dict[str, JsonValue] = {
            "subtype": "success",
            "request_id": rid,
            "response": body,
        }
        reply: dict[str, JsonValue] = {"type": "control_response", "response": inner}
        await self._send_quietly(reply)

    def _refuse(self, message: dict[str, JsonValue]) -> None:
        """Answer a request from claude (permission prompt, hook callback) with an error.

        Sessions run with permission prompts off, so none is expected. The reply shape is not
        verified against a real CLI.
        """
        rid = message.get("request_id")
        if not isinstance(rid, str):
            return
        logger.warning("refusing a control request from claude: %.200s", json.dumps(message))
        reply: dict[str, JsonValue] = {
            "type": "control_response",
            "response": {
                "subtype": "error",
                "request_id": rid,
                "error": "Orchestra does not handle control requests from claude.",
            },
        }
        task = asyncio.create_task(self._send_quietly(reply))
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def _send_quietly(self, message: Mapping[str, JsonValue]) -> None:
        with contextlib.suppress(ClaudeDriverError):
            await self.send(message)
