"""The service builds the real vendor drivers without starting any CLI (EXE-01..04)."""

from pathlib import Path

from orchestra.drivers.agy import AgyDriver
from orchestra.drivers.claude import ClaudeDriver
from orchestra.drivers.codex import CodexDriver
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects.runtime import build_real_drivers
from orchestra.schemas.common import Vendor


async def test_real_drivers_are_built_lazily_and_close_cleanly(tmp_path: Path) -> None:
    drivers = build_real_drivers(tmp_path, ManualClock())
    codex, claude, agy = drivers[Vendor.CODEX], drivers[Vendor.CLAUDE], drivers[Vendor.AGY]
    assert isinstance(codex, CodexDriver)
    assert isinstance(claude, ClaudeDriver)
    assert isinstance(agy, AgyDriver)
    await codex.aclose()
    await claude.aclose()
    await agy.aclose()
    assert not any(tmp_path.iterdir())  # nothing was started or written


async def test_configured_commands_replace_discovery(tmp_path: Path) -> None:
    """``vendors.<v>.command`` in config.yaml is what the drivers start (T-067 finding).

    A set path that does not exist is kept, so only the tasks routed to that vendor fail."""
    claude_exe = tmp_path / "bin" / "claude.exe"
    claude_exe.parent.mkdir()
    claude_exe.write_bytes(b"")
    missing = str(tmp_path / "nowhere" / "codex.exe")
    commands = {Vendor.CLAUDE: str(claude_exe), Vendor.CODEX: missing, Vendor.AGY: None}
    drivers = build_real_drivers(tmp_path / "state", ManualClock(), commands)
    codex, claude, agy = drivers[Vendor.CODEX], drivers[Vendor.CLAUDE], drivers[Vendor.AGY]
    assert isinstance(codex, CodexDriver)
    assert isinstance(claude, ClaudeDriver)
    assert isinstance(agy, AgyDriver)
    started = {  # the launch commands are private to the drivers
        "claude": claude._command,  # pyright: ignore[reportPrivateUsage]
        "codex": codex._command,  # pyright: ignore[reportPrivateUsage]
        "agy": agy._command,  # pyright: ignore[reportPrivateUsage]
    }
    assert started["claude"] is not None and started["claude"].argv == (str(claude_exe),)
    assert started["codex"] is not None and started["codex"].argv == (missing,)
    assert started["agy"] is None  # unset keeps the discovery on PATH
    await codex.aclose()
    await claude.aclose()
    await agy.aclose()
