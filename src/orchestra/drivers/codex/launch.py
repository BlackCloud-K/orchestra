"""Locate the native ``codex.exe`` (EXE-02, architecture 3.10).

The npm package's ``codex.cmd`` runs node, which would stay alive as a parent process on
Windows. The driver starts the native binary directly with the two variables the wrapper sets.
"""

import os
import shutil
from collections.abc import Callable, Mapping
from pathlib import Path

from orchestra.drivers.codex.errors import CodexNotFoundError
from orchestra.schemas.common import FrozenModel

_NATIVE_PARTS = (
    "node_modules",
    "@openai",
    "codex-win32-x64",
    "vendor",
    "x86_64-pc-windows-msvc",
    "bin",
    "codex.exe",
)


class CodexCommand(FrozenModel):
    """How to start the app-server: ``argv`` is the executable prefix, ``app-server`` follows."""

    argv: tuple[str, ...]
    env: Mapping[str, str] = {}


def _local_app_data(local_app_data: Path | None) -> Path:
    if local_app_data is not None:
        return local_app_data
    found = os.environ.get("LOCALAPPDATA")
    return Path(found) if found else Path.home() / "AppData" / "Local"


def _find_desktop_codex(local_app_data: Path | None) -> Path | None:
    """Return the newest ``codex.exe`` under ``%LOCALAPPDATA%/OpenAI/Codex/bin/<hash>/``."""
    bin_root = _local_app_data(local_app_data) / "OpenAI" / "Codex" / "bin"
    if not bin_root.is_dir():
        return None
    candidates: list[tuple[int, str, Path]] = []
    for child in bin_root.iterdir():
        if not child.is_dir():
            continue
        exe = child / "codex.exe"
        if exe.is_file():
            try:
                mtime = exe.stat().st_mtime_ns
            except OSError:
                continue
            candidates.append((mtime, str(exe), exe))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return candidates[0][2]


def _from_npm_shim(shim: str) -> CodexCommand:
    if Path(shim).suffix.lower() == ".exe":
        return CodexCommand(argv=(shim,))
    package = Path(shim).parent / "node_modules" / "@openai" / "codex"
    exe = package.joinpath(*_NATIVE_PARTS)
    if not exe.is_file():
        raise CodexNotFoundError(
            f"Found the Codex shim at {shim} but not the native binary at {exe}. The npm layout "
            "may have changed or the platform package is missing. Reinstall Codex CLI "
            "(`npm install -g @openai/codex`) or pass an explicit CodexCommand to the driver."
        )
    return CodexCommand(
        argv=(str(exe),),
        env={"CODEX_MANAGED_PACKAGE_ROOT": str(package), "CODEX_MANAGED_BY_NPM": "1"},
    )


def locate_codex(
    which: Callable[[str], str | None] = shutil.which,
    *,
    local_app_data: Path | None = None,
    explicit_path: str | Path | None = None,
) -> CodexCommand:
    """Find the native ``codex.exe`` via explicit path, PATH, or Codex Desktop's bin dir."""
    if explicit_path is not None:
        candidate = Path(explicit_path)
        if not candidate.is_file():
            raise CodexNotFoundError(
                f"Configured Codex path {candidate} does not exist or is not a file. "
                "Update `vendors.codex.command` in config.yaml or remove it to use auto-discovery."
            )
        return _from_npm_shim(str(candidate))
    shim = which("codex")
    if shim is not None:
        return _from_npm_shim(shim)
    desktop_exe = _find_desktop_codex(local_app_data)
    if desktop_exe is not None:
        return CodexCommand(argv=(str(desktop_exe),))
    desktop_glob = _local_app_data(local_app_data) / "OpenAI" / "Codex" / "bin" / "*" / "codex.exe"
    raise CodexNotFoundError(
        "The `codex` command was not found on PATH or at "
        f"{desktop_glob}, so the Codex driver cannot start `codex app-server`. Install Codex CLI "
        "(`npm install -g @openai/codex`), install Codex Desktop, or set `vendors.codex.command` "
        "in config.yaml, then restart the kernel."
    )
