"""Launch and stop CLI child processes (EXE-06, EXE-07, NFR-05, NFR-11).

All children join one kill-on-close :class:`~orchestra.drivers.winjob.JobObject` on Windows and a
private process group elsewhere. Environment variables are passed through a whitelist.
"""

import asyncio
import contextlib
import json
import logging
import os
import queue
import signal
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

from orchestra.drivers.winjob import JobObject

logger = logging.getLogger(__name__)

RawLineCallback = Callable[[str, str], None]


def raw_stream_path(project: Path, task_id: str, attempt: int) -> Path:
    """Return ``<project>/.orchestra/runs/<task_id>/<attempt>/stream.jsonl`` (architecture 4.1)."""
    return project / ".orchestra" / "runs" / task_id / str(attempt) / "stream.jsonl"


class RawStreamWriter:
    """Non-blocking JSONL writer for raw CLI output streams (OBS-02).

    ``write_line`` only enqueues onto a thread-safe ``SimpleQueue`` so it never blocks a driver's
    stdout/stderr read loop. Disk errors are logged and ignored so they never fail a task.
    """

    def __init__(
        self,
        path: Path,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._path = path
        self._now = now_fn or (lambda: datetime.now(UTC))
        self._queue: queue.SimpleQueue[str | None] = queue.SimpleQueue()
        self._closed = False
        self._failed = False
        self._thread = threading.Thread(
            target=self._drain,
            name=f"raw-stream-{path.parent.parent.name}",
            daemon=True,
        )
        self._thread.start()

    @property
    def path(self) -> Path:
        return self._path

    def write_line(self, stream: str, line: str) -> None:
        """Enqueue one raw line for background writing; never blocks or raises."""
        if self._closed or self._failed:
            return
        payload = json.dumps(
            {
                "ts": self._now().isoformat(),
                "stream": stream,
                "line": line,
            },
            ensure_ascii=False,
        )
        self._queue.put_nowait(payload + "\n")

    def close(self, timeout: float = 2.0) -> None:
        """Flush queued lines and stop the background writer thread."""
        if self._closed:
            return
        self._closed = True
        self._queue.put_nowait(None)
        self._thread.join(timeout=timeout)

    def _drain(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            with self._path.open("a", encoding="utf-8", newline="\n") as handle:
                while True:
                    item = self._queue.get()
                    if item is None:
                        break
                    handle.write(item)
                    handle.flush()
        except OSError as exc:
            self._failed = True
            logger.warning("Failed to write raw CLI stream %s: %s", self._path, exc)


CREATE_NO_WINDOW = 0x08000000
# Every child gets this: a console child of a process without a visible console (the detached
# kernel, a background shell) otherwise opens its own window, which flashes and takes focus.
NO_WINDOW = CREATE_NO_WINDOW if sys.platform == "win32" else 0

ENV_WHITELIST: frozenset[str] = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "USERPROFILE",
        "USERNAME",
        "USERDOMAIN",
        "HOMEDRIVE",
        "HOMEPATH",
        "HOME",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "TEMP",
        "TMP",
        "TMPDIR",
        "OS",
        "PROCESSOR_ARCHITECTURE",
        "NUMBER_OF_PROCESSORS",
        "LANG",
        "LC_ALL",
        "TERM",
        "SHELL",
        "USER",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
    }
)
"""Not here on purpose (T-088): ``ORCHESTRA_TASK_TOKEN`` and ``ORCHESTRA_PROJECT``. They belong to
one session and reach its processes only through ``extra_env`` (``SessionSpec.env``); a value
left in the kernel's own environment must never leak into a child."""

# Variables that make a CLI believe it already runs inside another agent (see probes/_common.py).
AGENT_MARKER_PREFIXES: tuple[str, ...] = ("CLAUDECODE", "CLAUDE_CODE_", "CODEX_THREAD", "GROUPCHAT")


def build_env(base: Mapping[str, str], extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return the child environment: whitelisted ``base`` entries, ``extra``, PYTHONUTF8=1.

    Names are matched case-insensitively (Windows semantics). Agent-marker variables are
    dropped from ``base``; ``extra`` is the caller's explicit choice and is passed unchanged.
    """
    env: dict[str, str] = {}
    for key, value in base.items():
        upper = key.upper()
        if upper in ENV_WHITELIST and not upper.startswith(AGENT_MARKER_PREFIXES):
            env[key] = value
    env.update(extra or {})
    env["PYTHONUTF8"] = "1"
    return env


def write_prompt_file(session_dir: Path, name: str, text: str) -> Path:
    """Write ``text`` as UTF-8 (no newline translation) to ``session_dir/name``; return the path.

    Drivers hand the path to the CLI through stdin redirection or a ``--*-file`` option so the
    prompt never appears on a command line (EXE-07).
    """
    if Path(name).name != name or not name:
        raise ValueError(
            f"prompt file name {name!r} must be a plain file name without directories; "
            "pass the directory through session_dir instead."
        )
    session_dir.mkdir(parents=True, exist_ok=True)
    path = session_dir / name
    path.write_bytes(text.encode("utf-8"))
    return path


class CliProcess:
    """A running CLI child with piped UTF-8 streams and tree-aware shutdown."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc

    @property
    def pid(self) -> int:
        return self.proc.pid

    @property
    def returncode(self) -> int | None:
        return self.proc.returncode

    @property
    def stdin(self) -> asyncio.StreamWriter:
        assert self.proc.stdin is not None  # noqa: S101 - spawn always pipes stdin
        return self.proc.stdin

    @property
    def stdout(self) -> asyncio.StreamReader:
        assert self.proc.stdout is not None  # noqa: S101 - spawn always pipes stdout
        return self.proc.stdout

    @property
    def stderr(self) -> asyncio.StreamReader:
        assert self.proc.stderr is not None  # noqa: S101 - spawn always pipes stderr
        return self.proc.stderr

    async def read_stdout_line(self) -> str | None:
        """Read one stdout line decoded as UTF-8; None at end of stream."""
        return _decode(await self.stdout.readline())

    async def read_stderr_line(self) -> str | None:
        """Read one stderr line decoded as UTF-8; None at end of stream."""
        return _decode(await self.stderr.readline())

    async def write_stdin(self, text: str) -> None:
        """Write ``text`` as UTF-8 to stdin and flush."""
        self.stdin.write(text.encode("utf-8"))
        await self.stdin.drain()

    async def shutdown(self, grace_seconds: float = 5.0) -> int:
        """Close stdin and wait ``grace_seconds`` for a clean exit, then kill the tree."""
        if self.proc.returncode is None:
            with contextlib.suppress(OSError, RuntimeError):
                self.stdin.close()
            try:
                await asyncio.wait_for(self.proc.wait(), grace_seconds)
            except TimeoutError:
                logger.warning("pid %s ignored a clean shutdown; killing its tree", self.pid)
                await self.kill_tree()
        return await self.proc.wait()

    async def kill_tree(self) -> int:
        """Forcefully end the process and all of its descendants; return the exit code."""
        if self.proc.returncode is None:
            await asyncio.to_thread(_kill_tree, self.pid)
            with contextlib.suppress(ProcessLookupError):
                self.proc.kill()
        return await self.proc.wait()


def _decode(raw: bytes) -> str | None:
    if not raw:
        return None
    return raw.decode("utf-8", errors="replace")


def _kill_tree(pid: int) -> None:
    if sys.platform == "win32":
        subprocess.run(  # noqa: S603 - fixed system tool, integer pid, no shell
            ["taskkill", "/PID", str(pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
            check=False,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
        )
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(pid, signal.SIGKILL)


async def spawn_cli(
    argv: Sequence[str],
    *,
    cwd: Path,
    job: JobObject | None = None,
    extra_env: Mapping[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> CliProcess:
    """Start ``argv`` with piped stdio, a whitelisted environment and no console window.

    ``job`` receives the new process on Windows (descendants inherit membership). On other
    platforms the child leads its own process group so :meth:`CliProcess.kill_tree` can reach it.
    ``base_env`` defaults to the current environment; tests pass an explicit mapping.
    """
    env = build_env(os.environ if base_env is None else base_env, extra_env)
    if sys.platform == "win32":
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
        )
        if job is not None:
            try:
                job.assign(proc.pid)
            except OSError:
                with contextlib.suppress(ProcessLookupError):
                    proc.kill()
                await proc.wait()
                raise
    else:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    return CliProcess(proc)


def get_process_start_token(pid: int) -> int | None:
    """Return an OS-level process creation token for ``pid`` if it is still running.

    On Windows, returns the 64-bit ``FILETIME`` creation timestamp from ``GetProcessTimes``
    (strictly distinguishing a reused PID from the original process). Returns ``None`` if the
    process does not exist or has already exited.
    """
    if pid <= 0:
        return None
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except OSError:
            return None
        return 0

    import ctypes  # noqa: PLC0415
    from ctypes import wintypes  # noqa: PLC0415

    process_query_limited = 0x1000
    still_active = 259
    inherit_handle = 0
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(process_query_limited, inherit_handle, pid)
    if not handle:
        return None
    try:
        exit_code = wintypes.DWORD()
        creation = wintypes.FILETIME()
        exit_ft = wintypes.FILETIME()
        kernel_ft = wintypes.FILETIME()
        user_ft = wintypes.FILETIME()
        ok = (
            kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            and exit_code.value == still_active
            and kernel32.GetProcessTimes(
                handle,
                ctypes.byref(creation),
                ctypes.byref(exit_ft),
                ctypes.byref(kernel_ft),
                ctypes.byref(user_ft),
            )
        )
        if not ok:
            return None
        return (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
    finally:
        kernel32.CloseHandle(handle)


def spawn_detached(
    argv: Sequence[str],
    *,
    cwd: Path,
    extra_env: Mapping[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> int:
    """Start ``argv`` detached from the kernel's Job Object so it survives kernel restarts."""
    env = build_env(os.environ if base_env is None else base_env, extra_env)
    if sys.platform == "win32":
        # Not DETACHED_PROCESS: a child with no console at all (such as the venv's python.exe
        # launcher) starts its own children in new, visible console windows. A hidden console of
        # its own is inherited down the tree instead.
        flags = CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
        proc = subprocess.Popen(  # noqa: S603 - explicit argv list, no shell
            list(argv),
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=flags,
        )
        # Detached background jobs intentionally outlive the kernel; suppress Popen.__del__ warning.
        proc.returncode = 0
        return proc.pid
    proc = subprocess.Popen(  # noqa: S603 - explicit argv list, no shell
        list(argv),
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    proc.returncode = 0
    return proc.pid


CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_ERROR_ACCESS_DENIED = 5


def spawn_background(
    argv: Sequence[str],
    *,
    cwd: Path,
    log_path: Path,
    env: Mapping[str, str] | None = None,
    popen: Callable[..., subprocess.Popen[bytes]] = subprocess.Popen,
    on_job_bound: Callable[[], None] | None = None,
) -> int:
    """Start a long-lived background service (the personal service, T-092) and return its pid.

    No console window opens; its output is appended to ``log_path``. On Windows it gets its own
    process group and, where the caller's Job Object allows it, leaves that Job, so closing the
    terminal or host that ran ``orchestra service start`` does not end it. A Job that forbids
    breaking away gets the process anyway (it then ends with that Job) and ``on_job_bound`` is
    called so the caller can say so. ``env`` defaults to this
    process's environment: the service runs as the user, with the user's settings.
    """
    log_path.parent.mkdir(parents=True, exist_ok=True)
    environment = dict(os.environ if env is None else env)
    with log_path.open("ab") as log:
        if sys.platform != "win32":
            proc = popen(
                list(argv),
                cwd=cwd,
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
        else:
            base = CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                proc = popen(
                    list(argv),
                    cwd=cwd,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=base | CREATE_BREAKAWAY_FROM_JOB,
                )
            except OSError as exc:
                if getattr(exc, "winerror", None) != _ERROR_ACCESS_DENIED:
                    raise
                if on_job_bound is not None:
                    on_job_bound()
                proc = popen(
                    list(argv),
                    cwd=cwd,
                    env=environment,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    creationflags=base,
                )
    # The service outlives this process on purpose; keep Popen.__del__ from warning about it.
    proc.returncode = 0
    return proc.pid
