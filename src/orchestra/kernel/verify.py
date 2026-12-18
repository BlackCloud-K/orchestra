"""Execute kernel-owned acceptance checks (ADR-11).

Use cmd.exe on Windows and /bin/sh elsewhere. These shells support command lines as written
in task specs and propagate the last command's exit code without PowerShell's exit handling.
On Windows a launcher joins a kill-on-close Job before it starts the shell so even descendants
of an already-exited shell are contained. Elsewhere each shell gets its own process group.
"""

import asyncio
import ctypes
import os
import signal
import subprocess
import sys
from collections.abc import Mapping, Sequence
from ctypes import wintypes
from datetime import timedelta
from pathlib import Path

from orchestra.drivers.process import NO_WINDOW
from orchestra.kernel.clock import Clock
from orchestra.schemas.checks import CheckResult, CheckSpec, ChecksReport
from orchestra.schemas.common import TaskId

OUTPUT_TAIL_BYTES = 16 * 1024
_MILLISECOND = timedelta(milliseconds=1)


class _BasicJobLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _JobLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicJobLimits),
        ("IoInfo", ctypes.c_ulonglong * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


def _windows_check() -> None:  # pragma: no cover - runs in a separate Python interpreter
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_job = kernel.CreateJobObjectW
    create_job.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    create_job.restype = wintypes.HANDLE
    set_limits = kernel.SetInformationJobObject
    set_limits.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    set_limits.restype = wintypes.BOOL
    current_process = kernel.GetCurrentProcess
    current_process.argtypes = []
    current_process.restype = wintypes.HANDLE
    assign = kernel.AssignProcessToJobObject
    assign.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    assign.restype = wintypes.BOOL

    job = create_job(None, None)
    if not job:
        raise ctypes.WinError()
    # The launcher owns the non-inheritable handle until exit.
    limits = _JobLimits()
    limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not set_limits(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError()
    if not assign(job, current_process()):
        raise ctypes.WinError()
    # No creationflags here: the shell must share this launcher's (already hidden) console and
    # inherit its piped stdout; a window flag would give it a fresh console and lose the output.
    raise SystemExit(subprocess.call(sys.argv[1], shell=True))  # noqa: S602  # shares-console


async def _start(
    command: str, worktree: Path, env: Mapping[str, str] | None
) -> asyncio.subprocess.Process:
    if sys.platform == "win32":
        argv = (
            sys.executable,
            "-I",
            "-m",
            "orchestra.kernel.verify",
            command,
        )
    else:
        argv = ("/bin/sh", "-c", command)
    return await asyncio.create_subprocess_exec(
        *argv,
        cwd=worktree,
        env=None if env is None else {**os.environ, **env},
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=sys.platform != "win32",
        creationflags=NO_WINDOW,
    )


async def _collect(process: asyncio.subprocess.Process, tail: bytearray) -> int:
    if process.stdout is None:  # pragma: no cover - _start always configures a pipe
        raise RuntimeError("Check output pipe is missing. Start the process through _start.")
    while chunk := await process.stdout.read(OUTPUT_TAIL_BYTES):
        tail.extend(chunk)
        del tail[:-OUTPUT_TAIL_BYTES]
    return await process.wait()


def _kill_tree(process: asyncio.subprocess.Process) -> None:
    try:
        if sys.platform == "win32":
            if process.returncode is None:
                process.kill()
        else:
            os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


async def _execute(
    spec: CheckSpec, worktree: Path, env: Mapping[str, str] | None
) -> tuple[int | None, bool, str]:
    launch = asyncio.create_task(_start(spec.cmd, worktree, env))
    try:
        process = await asyncio.shield(launch)
    except OSError as exc:
        return None, False, f"Check could not start: {exc}. Inspect the shell and worktree."
    except asyncio.CancelledError:
        process = await launch
        _kill_tree(process)
        await process.communicate()
        raise

    tail = bytearray()
    collect = asyncio.create_task(_collect(process, tail))
    try:
        code = await asyncio.wait_for(asyncio.shield(collect), spec.timeout_s)
    except (TimeoutError, asyncio.CancelledError) as exc:
        _kill_tree(process)
        await collect
        if isinstance(exc, asyncio.CancelledError):
            raise
        return None, True, tail.decode("utf-8", errors="replace")
    return code, False, tail.decode("utf-8", errors="replace")


async def run_checks(
    task: TaskId,
    worktree: Path,
    checks: Sequence[CheckSpec],
    *,
    clock: Clock,
    env: Mapping[str, str] | None = None,
) -> ChecksReport:
    """Run every check, in spec order, and record its independent result."""
    results: list[CheckResult] = []
    for spec in checks:
        started = clock.now()
        code, timed_out, output = await _execute(spec, worktree, env)
        elapsed = clock.now() - started
        results.append(
            CheckResult(
                name=spec.name,
                passed=code == spec.expect_exit,
                exit_code=code,
                timed_out=timed_out,
                duration_ms=max(0, elapsed // _MILLISECOND),
                output_tail=output,
            )
        )
    return ChecksReport(task=task, results=tuple(results))


async def write_checks_report(report: ChecksReport, directory: Path) -> Path:
    """Write checks.json in an existing report directory."""
    path = directory / "checks.json"
    await asyncio.to_thread(
        path.write_text, report.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return path


if __name__ == "__main__":  # pragma: no cover - Windows launcher entry point
    _windows_check()
