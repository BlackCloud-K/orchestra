"""Locate ``agy``, build its ACP command lines and the per-session ``--gemini_dir`` (EXE-04).

Everything here is pure (no process is started) so the flags can be tested directly.
"""

import os
import re
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from pydantic import JsonValue

from orchestra.drivers.agy.errors import AgyDriverError, AgyNotFoundError
from orchestra.drivers.base import SessionSpec
from orchestra.drivers.claude.launch import KernelMcpServer
from orchestra.drivers.mcp_names import same_server_name
from orchestra.schemas.common import FrozenModel
from orchestra.schemas.config import mcp_server_key

__all__ = [
    "EFFORTS",
    "AgyCommand",
    "KernelMcpServer",
    "build_argv",
    "default_gemini_root",
    "gemini_dir_for",
    "locate_agy",
    "mcp_servers_config",
    "model_name",
    "quota_argv",
    "session_mcp_servers",
]

EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
_TASK_DIR_RE = re.compile(r"[^A-Za-z0-9._-]")


class AgyCommand(FrozenModel):
    """How to start agy: ``argv`` is the executable prefix, driver flags follow."""

    argv: tuple[str, ...]
    env: Mapping[str, str] = {}


def _local_app_data(local_app_data: Path | None) -> Path:
    if local_app_data is not None:
        return local_app_data
    found = os.environ.get("LOCALAPPDATA")
    return Path(found) if found else Path.home() / "AppData" / "Local"


def locate_agy(
    which: Callable[[str], str | None] = shutil.which, local_app_data: Path | None = None
) -> AgyCommand:
    """Find ``agy`` on PATH, then at LOCALAPPDATA/agy/bin/agy.exe (the installer's location)."""
    found = which("agy")
    if found is not None:
        return AgyCommand(argv=(found,))
    native = _local_app_data(local_app_data) / "agy" / "bin" / "agy.exe"
    if native.is_file():
        return AgyCommand(argv=(str(native),))
    raise AgyNotFoundError(
        f"The `agy` command was not found on PATH or at {native}, so the agy driver cannot "
        "start a session. Install Antigravity CLI and make sure `agy --version` works in this "
        "shell, then restart the kernel; or pass an explicit AgyCommand to the driver."
    )


def default_gemini_root(local_app_data: Path | None = None) -> Path:
    """Production root of the per-session config directories (LOCALAPPDATA/Orchestra/agy)."""
    return _local_app_data(local_app_data) / "Orchestra" / "agy"


def gemini_dir_for(root: Path, task: str) -> Path:
    """The ``--gemini_dir`` of the sessions of ``task``.

    Named after the task (known on both ``open`` and ``resume``) so ``session/load`` finds
    the persisted session state inside ``gemini_dir``.
    """
    return root / (_TASK_DIR_RE.sub("_", task) or "session")


def model_name(spec: SessionSpec) -> str:
    """``gemini-4-hydrogen`` + ``low`` -> ``gemini-4-hydrogen-low`` (an old suffix is replaced)."""
    if spec.effort is None:
        return spec.model
    if spec.effort not in EFFORTS:
        raise AgyDriverError(
            f"Unknown agy effort {spec.effort!r}. agy encodes the thinking effort in the model "
            f"name; use one of {', '.join(EFFORTS)} (see `agy models`)."
        )
    base = spec.model
    for effort in EFFORTS:
        if base.endswith(f"-{effort}"):
            base = base[: -len(effort) - 1]
            break
    return f"{base}-{spec.effort}"


def build_argv(
    executable: tuple[str, ...],
    *,
    gemini_dir: Path | None,
    skip_permissions: bool,
    app_data_dir: str | None = None,
    add_dirs: Sequence[Path] = (),
) -> list[str]:
    """The full command line of one ``agy acp`` session process. ``gemini_dir=None`` (a
    personal delegate, T-093) passes no ``--gemini_dir``: agy uses the user's own.

    ``app_data_dir`` and ``add_dirs`` (T-105): a delegate's pre-authorization, the app-data
    directory written relative to the agy home (agy refuses an absolute one) and one
    ``--add-dir`` per extra directory. ``session/load`` needs the same values as the start."""
    argv = [*executable, "acp"]
    if gemini_dir is not None:
        argv += ["--gemini_dir", str(gemini_dir)]
    if app_data_dir is not None:
        argv += ["--app-data-dir", app_data_dir]
    for directory in add_dirs:
        argv += ["--add-dir", str(directory)]
    if skip_permissions:
        argv.append("--dangerously-skip-permissions")
    return argv


def mcp_servers_config(
    kernel_mcp: KernelMcpServer | None, extra: Sequence[KernelMcpServer] = ()
) -> list[JsonValue]:
    """Build the ``mcpServers`` list for ``session/new`` and ``session/load``: the kernel's
    server first, then the ``extra`` servers the user listed in the configuration."""
    entries: list[JsonValue] = []
    for server in (*(() if kernel_mcp is None else (kernel_mcp,)), *extra):
        env_list: list[JsonValue] = [
            {"name": key, "value": value} for key, value in server.env.items()
        ]
        entry: dict[str, JsonValue] = {
            "name": server.name,
            "command": server.command,
            "args": list(server.args),
            "env": env_list,
        }
        entries.append(entry)
    return entries


def session_mcp_servers(
    kernel_mcp: KernelMcpServer | None,
    extra: Sequence[KernelMcpServer] = (),
    blocked: Sequence[str] = (),
) -> tuple[KernelMcpServer, ...]:
    """The ``extra`` servers a session gets next to the kernel's (T-088): those not named in
    ``blocked`` (compared as :func:`mcp_server_key` does).

    agy's behaviour with two servers of one name in ``mcpServers`` is unknown, so a list that
    still has one is refused here, when the driver is set up, instead of being sent."""
    keys = {mcp_server_key(name) for name in blocked}
    kept = tuple(server for server in extra if mcp_server_key(server.name) not in keys)
    servers = (*(() if kernel_mcp is None else (kernel_mcp,)), *kept)
    clash = same_server_name(server.name for server in servers)
    if clash is not None:
        first, second = clash
        raise AgyDriverError(
            f"Two MCP servers for agy sessions have the same name ({first!r} and {second!r}, "
            "names are compared without case and punctuation); agy's choice between them is "
            "unknown. Rename or remove one of them (chat.gemini_mcp_servers in config.yaml), "
            "then restart the kernel."
        )
    return kept


def quota_argv(executable: tuple[str, ...], gemini_dir: Path | None) -> list[str]:
    """Command line of the short-lived process that only answers ``/usage`` (no model call)."""
    argv = list(executable)
    if gemini_dir is not None:
        argv += ["--gemini_dir", str(gemini_dir)]
    return [*argv, "-p", "/usage", "--output-format", "json"]
