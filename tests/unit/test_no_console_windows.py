"""Every child process the source starts asks for no console window (NFR: Windows first).

A console child of a process without a visible console -- the detached kernel, a background
shell -- otherwise opens its own window, which flashes and takes the user's keyboard focus.
"""

import ast
import sys
from pathlib import Path

from orchestra.drivers.process import CREATE_NO_WINDOW, NO_WINDOW

SRC = Path(__file__).resolve().parents[2] / "src" / "orchestra"
SPAWNERS = {
    ("subprocess", name) for name in ("run", "Popen", "check_output", "check_call", "call")
} | {("asyncio", "create_subprocess_exec")}
SHELLS = {("asyncio", "create_subprocess_shell"), ("os", "system"), ("os", "startfile")}


def _shares_console(file: str, line: int) -> bool:
    """A call marked ``# shares-console`` runs inside an already hidden console on purpose."""
    return "# shares-console" in (SRC / file).read_text(encoding="utf-8").splitlines()[line - 1]


def _is_posix_only(call: ast.Call) -> bool:
    """``start_new_session=True`` marks a branch that never runs on Windows."""
    return any(
        k.arg == "start_new_session" and isinstance(k.value, ast.Constant) and k.value.value
        for k in call.keywords
    )


def _spawns() -> list[tuple[str, int, ast.Call, tuple[str, str]]]:
    found: list[tuple[str, int, ast.Call, tuple[str, str]]] = []
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and (key := (node.func.value.id, node.func.attr)) in SPAWNERS | SHELLS
            ):
                found.append((path.relative_to(SRC).as_posix(), node.lineno, node, key))
    return found


def test_the_source_spawns_children_somewhere() -> None:
    assert len(_spawns()) >= 8  # guards the scan itself


def test_every_spawn_passes_creationflags() -> None:
    missing = [
        f"{file}:{line}"
        for file, line, call, key in _spawns()
        if key in SPAWNERS
        and not _is_posix_only(call)
        and not _shares_console(file, line)
        and not any(k.arg == "creationflags" for k in call.keywords)
    ]
    assert missing == [], f"pass creationflags=NO_WINDOW (orchestra.drivers.process): {missing}"


def test_no_shell_helpers_that_cannot_hide_their_window() -> None:
    shells = [f"{f}:{n}" for f, n, _call, key in _spawns() if key in SHELLS]
    assert shells == []


def test_no_window_is_the_windows_flag_and_zero_elsewhere() -> None:
    assert (CREATE_NO_WINDOW if sys.platform == "win32" else 0) == NO_WINDOW


def test_no_child_is_started_without_any_console() -> None:
    """DETACHED_PROCESS leaves a child with no console, so its own console children (the venv's
    python.exe launcher starting the real interpreter, for one) open visible windows."""
    users = [
        p.relative_to(SRC).as_posix()
        for p in SRC.rglob("*.py")
        if "subprocess.DETACHED_PROCESS" in p.read_text(encoding="utf-8")
    ]
    assert users == []
