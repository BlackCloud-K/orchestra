"""Helpers for tests that start stand-in CLI processes (Python scripts, never real CLIs)."""

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable

WAIT_TIMEOUT = 20.0

GRANDCHILD_SCRIPT = "import time\nwhile True:\n    time.sleep(1)\n"

# Stand-in CLI: starts a grandchild, records both pids in argv[1], then waits for stdin EOF
# (argv[2] == "stdin") or forever (argv[2] == "forever").
CHILD_SCRIPT = """
import json, subprocess, sys, time, os
from pathlib import Path
grand = subprocess.Popen([sys.executable, sys.argv[3]])
Path(sys.argv[1]).write_text(json.dumps({"child": os.getpid(), "grandchild": grand.pid}))
if sys.argv[2] == "stdin":
    sys.stdin.buffer.read()
    grand.kill()
else:
    while True:
        time.sleep(1)
"""


def pid_alive(pid: int) -> bool:
    if sys.platform == "win32":
        import ctypes  # noqa: PLC0415

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.restype = ctypes.c_void_p
        handle = kernel.OpenProcess(0x1000, False, pid)  # noqa: FBT003 - PROCESS_QUERY_LIMITED
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def force_kill(pid: int) -> None:
    """Best-effort cleanup used in ``finally`` blocks so no stand-in process survives a test."""
    if sys.platform == "win32":
        subprocess.run(  # noqa: S603
            ["taskkill", "/PID", str(pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
            check=False,
        )
    else:
        with contextlib.suppress(OSError):
            os.kill(pid, signal.SIGKILL)


def wait_until(predicate: Callable[[], bool], timeout: float = WAIT_TIMEOUT) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()
