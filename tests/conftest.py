"""Shared fixtures. Tests never touch the network, real CLIs or the user's home directory."""

import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.store import EventStore

# Git worktree paths are capped at 128 characters (gitops.MAX_WORKTREE_PATH). pytest's default
# base (<temp>/pytest-of-<user>/pytest-<n>/, plus popen-gw<n>/ under xdist) eats a third of
# that, so tests get a short per-run base instead: <temp>/ot/r<pid>/.
_SHORT_ROOT = Path(tempfile.gettempdir()) / "ot"
_STALE_AFTER_S = 24 * 3600


_CREATE_NO_WINDOW = 0x08000000
_OWN_CONSOLE = 0x00000008 | 0x00000010  # DETACHED_PROCESS | CREATE_NEW_CONSOLE


def _hide_child_windows() -> None:
    """On Windows, start every child of the test process without a console window.

    Without a visible console of its own (a background shell, an IDE runner) each console
    child -- git, cmd, the fake CLIs -- opens a window that flashes and takes keyboard focus.
    Source code passes ``NO_WINDOW`` itself (test_no_console_windows checks that); this covers
    the tests' own helpers. asyncio's Windows subprocesses go through ``subprocess.Popen`` too.
    """
    original = subprocess.Popen.__init__

    def init(self: subprocess.Popen[Any], *args: Any, **kwargs: Any) -> None:  # Any: mirrors Popen
        flags = int(kwargs.get("creationflags", 0))
        if not flags & _OWN_CONSOLE:
            kwargs["creationflags"] = flags | _CREATE_NO_WINDOW
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = init


def pytest_configure(config: pytest.Config) -> None:
    if sys.platform == "win32":
        _hide_child_windows()
    if os.environ.get("PYTEST_XDIST_WORKER") or config.option.basetemp:
        return  # xdist workers inherit <base>/popen-gw<n>; an explicit --basetemp wins
    _SHORT_ROOT.mkdir(exist_ok=True)
    cutoff = time.time() - _STALE_AFTER_S
    for old in _SHORT_ROOT.iterdir():
        if old.is_dir() and old.stat().st_mtime < cutoff:
            shutil.rmtree(old, ignore_errors=True)
    config.option.basetemp = str(_SHORT_ROOT / f"r{os.getpid()}")


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    base = Path(session.config.option.basetemp or "")
    if exitstatus == 0 and not os.environ.get("PYTEST_XDIST_WORKER") and base.parent == _SHORT_ROOT:
        shutil.rmtree(base, ignore_errors=True)  # failed runs keep their files for inspection


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock()


@pytest.fixture
def log_path(tmp_path: Path) -> Path:
    return tmp_path / ".orchestra" / "events.jsonl"


@pytest.fixture
async def store(log_path: Path, clock: ManualClock) -> AsyncIterator[EventStore]:
    s = EventStore.open(log_path, clock=clock)
    yield s
    await s.close()
