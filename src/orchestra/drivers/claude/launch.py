"""Locate ``claude`` and build its command line (EXE-03, EXE-07, EXE-08).

``build_argv`` is a pure function so the flags can be tested without starting anything.
"""

import json
import shutil
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from orchestra.drivers.base import SessionSpec
from orchestra.drivers.claude.errors import ClaudeNotFoundError
from orchestra.schemas.common import FrozenModel

CONTRACT_FILE_NAME = "contract.md"
MCP_CONFIG_FILE_NAME = "mcp.json"
SETTINGS_FILE_NAME = "settings.json"
PREAUTH_FILE_NAME = "preauth.json"
"""A delegate session's pre-authorization (T-105), written next to its other files."""


class ClaudeCommand(FrozenModel):
    """How to start Claude: ``argv`` is the executable prefix, driver flags follow."""

    argv: tuple[str, ...]
    env: Mapping[str, str] = {}


class KernelMcpServer(FrozenModel):
    """The kernel's MCP server, the only one an executor session may load (EXE-08)."""

    name: str = "orchestra"
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = {}
    always_load: bool = False
    """Claude only: write ``"alwaysLoad": true`` into the server's ``--mcp-config`` entry, so
    Claude Code puts the server's tools in the prompt of the first turn instead of deferring them
    behind its ``ToolSearch`` tool (which costs a model turn per session before the first call)."""


def settings_text(ask: tuple[str, ...] = ()) -> str:
    """The content of the settings file passed with ``--settings``: no "Co-Authored-By" or
    other Claude attribution in commits and pull requests (the user's rule, 12-12), and the
    ask rules of a chat brain (T-079) when there are any. ``includeCoAuthoredBy`` is the older
    name of the same setting."""
    settings: dict[str, object] = {
        "attribution": {"commit": "", "pr": ""},
        "includeCoAuthoredBy": False,
    }
    if ask:
        settings["permissions"] = {"ask": list(ask)}
    return json.dumps(settings, ensure_ascii=False, indent=2) + "\n"


class LeanMode(FrozenModel):
    """Executor lean mode (EXE-08).

    ``--strict-mcp-config --mcp-config <file>`` limits MCP servers to the kernel's, or to none
    when ``kernel_mcp`` is ``None`` (until M3 provides ``orchestra mcp``).
    ``--disable-slash-commands --setting-sources project,local`` disables user skills and
    user-installed plugins while keeping ``AGENTS.md`` and subscription auth intact.
    """

    kernel_mcp: KernelMcpServer | None = None
    settings_json: str | None = settings_text()
    """Settings the session is started with in addition to the user's (``--settings <file>``,
    a file the driver writes in the session's own folder): no attribution in commits, and a
    chat brain's ask rules (T-079)."""
    strict_mcp: bool = True
    """``False`` (a chat brain, T-079): the user's own MCP servers load next to the kernel's."""
    extra_args: tuple[str, ...] = ("--disable-slash-commands", "--setting-sources", "project,local")
    extra_mcp: tuple[KernelMcpServer, ...] = ()
    """More servers written into the ``--mcp-config`` file next to ``kernel_mcp`` (a console
    member's approval server, T-132). A name used twice keeps the first."""


BARE_ARGS = (
    "--disable-slash-commands",
    "--setting-sources",
    "project,local",
    "--tools",
    "",
)
"""Flags of a bare session: no skills, no user settings, no built-in tools."""


def locate_claude(
    which: Callable[[str], str | None] = shutil.which, home: Path | None = None
) -> ClaudeCommand:
    """Find ``claude`` on PATH, then in ``<home>/.local/bin`` (the native installer's location)."""
    found = which("claude")
    if found is not None:
        return ClaudeCommand(argv=(found,))
    base = home if home is not None else Path.home()
    native = base / ".local" / "bin" / "claude.exe"
    if native.is_file():
        return ClaudeCommand(argv=(str(native),))
    raise ClaudeNotFoundError(
        "The `claude` command was not found on PATH or at "
        f"{native}, so the Claude driver cannot start a session. Install Claude Code "
        "(https://claude.com/claude-code) and make sure `claude --version` works in this "
        "shell, then restart the kernel; or pass an explicit ClaudeCommand to the driver."
    )


def mcp_config_text(server: KernelMcpServer | None, *more: KernelMcpServer) -> str:
    """The JSON for ``--mcp-config``: the kernel's MCP server (and ``more``), or no server."""
    servers: dict[str, object] = {}
    for item in (() if server is None else (server,)) + more:
        if item.name in servers:
            continue
        entry: dict[str, object] = {"command": item.command, "args": list(item.args)}
        if item.env:
            entry["env"] = dict(item.env)
        if item.always_load:
            entry["alwaysLoad"] = True
        servers[item.name] = entry
    return json.dumps({"mcpServers": servers}, ensure_ascii=False, indent=2) + "\n"


def build_argv(
    executable: tuple[str, ...],
    *,
    spec: SessionSpec,
    session_id: str,
    resume: bool,
    contract_file: Path | None,
    mcp_file: Path | None,
    lean: LeanMode | None,
    skip_permissions: bool,
    settings_file: Path | None = None,
    disallowed_tools: Sequence[str] = (),
    permission_prompts: str | None = None,
    preauth_file: Path | None = None,
    add_dirs: Sequence[Path] = (),
) -> list[str]:
    """The full command line of one persistent stream-json session.

    ``disallowed_tools`` (T-088): ``--disallowedTools`` patterns that hide the tools of MCP
    servers the session must not use (see :func:`orchestra.drivers.mcp_names.
    claude_disallowed_tools`). They go on every start: ``--resume`` does not keep them (T-086
    C3). The user's other MCP servers stay; no ``--strict-mcp-config`` is added for them.

    ``permission_prompts`` (T-093): ``--permission-prompts <value>``; a personal delegate passes
    ``none``, so what the user's permission mode would ask for is refused instead. An empty
    ``spec.model`` passes no ``--model`` (the user's Claude default).

    ``preauth_file`` and ``add_dirs`` (T-105): a delegate's pre-authorization, passed as
    ``--settings`` and one ``--add-dir`` per extra directory on every start and resume (a
    resumed session keeps neither). Not for a bare or lean session."""
    argv = [
        *executable,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
    if spec.model:
        argv += ["--model", spec.model]
    if spec.effort is not None:
        argv += ["--effort", spec.effort]
    argv += ["--resume" if resume else "--session-id", session_id]
    if contract_file is not None:
        flag = "--system-prompt-file" if spec.bare else "--append-system-prompt-file"
        argv += [flag, str(contract_file)]
    if skip_permissions and not spec.bare:  # a bare session has no tools to allow (T-184)
        argv.append("--dangerously-skip-permissions")
    if permission_prompts is not None:
        argv += ["--permission-prompts", permission_prompts]
    if disallowed_tools and not spec.bare:
        argv += ["--disallowedTools", *disallowed_tools]
    if spec.bare:
        if mcp_file is None:
            raise ValueError("a bare session needs the MCP config file path; pass mcp_file")
        # No tools, no MCP server (the file lists none), no user skills or settings: the model
        # only answers. Neither the driver's lean allow-list nor its kernel server applies.
        argv += [
            "--strict-mcp-config",
            "--mcp-config",
            str(mcp_file),
            *BARE_ARGS,
        ]
    elif lean is not None:
        if mcp_file is None:
            raise ValueError("lean mode needs the MCP config file path; pass mcp_file")
        strict = ["--strict-mcp-config"] if lean.strict_mcp else []
        argv += [*strict, "--mcp-config", str(mcp_file), *lean.extra_args]
        if settings_file is not None:
            argv += ["--settings", str(settings_file)]
    elif preauth_file is not None:
        argv += _preauth_args(preauth_file, add_dirs)
    return argv


def _preauth_args(preauth_file: Path, add_dirs: Sequence[Path]) -> list[str]:
    args = ["--settings", str(preauth_file)]
    for directory in add_dirs:
        args += ["--add-dir", str(directory)]
    return args


def quota_argv(executable: tuple[str, ...]) -> list[str]:
    """Command line of the short-lived process that only answers ``get_usage``."""
    return [
        *executable,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
    ]
