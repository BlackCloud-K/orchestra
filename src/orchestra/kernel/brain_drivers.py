"""The drivers that host the chat brains (CHT-01, CHT-05, T-079).

Each brain gets a driver of its own, set up differently from an executor's: it carries the
kernel's MCP server as a hosted chat brain (``orchestra mcp --entry chat``), so it commands with
the same tools as a native session. Since T-079 a brain is nearly as capable as the same CLI
used alone: it reads, searches, browses, edits the project and runs shell commands. What it
should not do alone goes to the user on a console card (:mod:`orchestra.kernel.tool_permissions`),
and what it must never touch is denied.

* Claude: the user's own settings, skills, plugins and MCP servers load as usual, and the
  kernel's server is added. ``--permission-mode acceptEdits`` plus an allow list make reading,
  searching, ``WebSearch``/``WebFetch``, editing and shell commands need no question. The ask
  rules (``git push``, merging into the mainline, ``git reset --hard``, deleting recursively,
  the list in the configuration) are passed in a settings file of Orchestra's own
  (``--settings``, never the user's); a call that matches one reaches the kernel's
  ``permission_prompt`` tool (``--permission-prompt-tool``), which asks the user. Deny rules keep
  ``Read``, ``Grep``, ``Glob`` and ``Edit`` out of ``.orchestra/`` (the event log holds the
  other brain's sealed blind answers, CHT-04) and of the Orchestra state directory (tokens),
  except its ``wt`` folder, where the kernel makes the workspaces of the work orders the
  commander does itself (T-071). With a shell the deny rules are best effort, as they are for a
  Claude Code used alone.
* Gemini (``agy``): a ``--gemini_dir`` and MCP config of its own under the Orchestra state
  directory, never ``agy mcp add``, which would write the user's configuration. A permission
  request is judged by the same rules (:mod:`orchestra.kernel.permissions`): calls to the
  orchestra MCP server and what the rules allow are approved, what they ask goes to the user,
  the rest is refused with a reject option.
"""

import asyncio
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

from orchestra.drivers.agy import AgyDriver
from orchestra.drivers.base import Driver, SessionSpec
from orchestra.drivers.claude import ClaudeDriver, LeanMode
from orchestra.drivers.claude.launch import KernelMcpServer, settings_text
from orchestra.drivers.codex import CodexCommand, CodexDriver
from orchestra.drivers.codex import KernelMcpServer as CodexKernelMcp
from orchestra.drivers.fake import FakeDriver, Reply
from orchestra.drivers.process import NO_WINDOW
from orchestra.kernel.clock import Clock
from orchestra.kernel.permissions import WORKTREE_DIR, PermissionPolicy
from orchestra.schemas.api import CHAT_BRAIN_ENTRY
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import BrainPermissionsConfig, McpServerSpec
from orchestra.schemas.payloads import ChatMember

log = logging.getLogger(__name__)

MCP_SERVER_NAME = "orchestra"
PERMISSION_TOOL = f"mcp__{MCP_SERVER_NAME}__permission_prompt"
"""The kernel's MCP tool Claude Code asks when a rule says ask (``--permission-prompt-tool``)."""
CLAUDE_ALLOWED = (
    f"mcp__{MCP_SERVER_NAME}",
    "Read",
    "Glob",
    "Grep",
    "Bash",
    "PowerShell",
    "WebSearch",
    "WebFetch",
)
"""Allowed without a question. Editing needs no rule: ``acceptEdits`` covers the project and the
workspace root (``--add-dir``); the ask and deny rules beat these, so ``Bash`` here is safe."""
CLAUDE_PERMISSION_MODE = "acceptEdits"
SHELLS = ("Bash", "PowerShell")
PATH_TOOLS = ("Read", "Grep", "Glob", "Edit")
STATE_PROTECTED = ("token", "kernel.json", "kernels", "claude-chat", "agy-chat", "config.yaml")
"""Names in the state directory that are off limits even before they exist."""
STATE_DIR_RULE = "./.orchestra/**"
"""The kernel's state directory in the project, relative to the brain's working directory."""


def path_rule(root: Path, *parts: str) -> str:
    """The Claude Code path rule for everything below ``root`` (plus ``parts``), in the ``//``
    absolute form (Windows paths are matched as POSIX ones: ``C:\\Users\\x`` is
    ``//c/Users/x``; the drive letter is lower case)."""
    posix = "/".join((root.absolute().as_posix().rstrip("/"), *parts)).rstrip("/")
    drive = re.match(r"^([A-Za-z]):(/.*)?$", posix)
    if drive is not None:
        return f"//{drive.group(1).lower()}{drive.group(2) or ''}/**"
    return f"/{posix}/**"


def worktree_rule(root: Path) -> str:
    """The rule for everything below the workspace root."""
    return path_rule(root)


def path_exact(root: Path, *parts: str) -> str:
    """The rule for the path itself (a file), not for what is below it."""
    return path_rule(root, *parts).removesuffix("/**")


def state_dir_names(state_dir: Path) -> tuple[str, ...]:
    """What is off limits in the Orchestra state directory: everything in it now except the
    workspace folder ``wt``, and the names that are always there."""
    names: dict[str, None] = dict.fromkeys(STATE_PROTECTED)
    try:
        for child in sorted(entry.name for entry in state_dir.iterdir()):
            if child != WORKTREE_DIR:
                names[child] = None
    except OSError:
        log.debug("cannot list %s; only the known names are denied", state_dir)
    return tuple(names)


def claude_denied(project_root: Path, state_dir: Path | None = None) -> tuple[str, ...]:
    """The deny rules of a brain (T-079): the project's ``.orchestra/`` and the Orchestra state
    directory (but its ``wt`` folder) are closed to reading, searching and writing, and a shell
    command that names them is refused. The shell patterns are best effort.

    ``Write(...)`` rules are not used: an ``Edit`` rule covers every tool that writes files
    (checked against a real Claude Code, T-074). Every rule is a path rule or a pattern that
    cannot also match the workspace folder."""
    denied: list[str] = []
    protected = [path_rule(project_root, ".orchestra"), STATE_DIR_RULE]
    if state_dir is not None:
        for name in state_dir_names(state_dir):
            protected += [path_rule(state_dir, name), path_exact(state_dir, name)]
    for tool in PATH_TOOLS:
        denied += [f"{tool}({rule})" for rule in protected]
    patterns = ["*.orchestra*"]
    if state_dir is not None:
        for name in state_dir_names(state_dir):
            patterns += [f"*Orchestra/{name}*", f"*Orchestra\\{name}*"]
    for shell in SHELLS:
        denied += [f"{shell}({pattern})" for pattern in patterns]
    return tuple(denied)


def claude_allowed(worktree_root: Path | None = None) -> tuple[str, ...]:
    """The allow rules; with a ``worktree_root`` editing below it is allowed too."""
    if worktree_root is None:
        return CLAUDE_ALLOWED
    return (*CLAUDE_ALLOWED, f"Edit({worktree_rule(worktree_root)})")


def claude_ask(permissions: BrainPermissionsConfig) -> tuple[str, ...]:
    """The ask rules for Claude Code: the configured command patterns for each shell, and every
    ``git merge`` (the kernel lets one through unless it merges into the mainline: Claude Code's
    rules do not know the branch)."""
    patterns: list[str] = []
    for pattern in permissions.ask_commands:
        patterns.append(pattern)
        if pattern.endswith(" *"):
            patterns.append(pattern[:-2])  # the bare command, with nothing after it
    patterns += ["git merge", "git merge *", "git * merge", "git * merge *"]
    return tuple(f"{shell}({pattern})" for shell in SHELLS for pattern in dict.fromkeys(patterns))


def state_root(config_dir: Path) -> Path:
    """Where the brains' per-session files live: ``%LOCALAPPDATA%/Orchestra`` on Windows, the
    config directory elsewhere (the same place the executors' drivers use)."""
    local_app = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    return Path(local_app) / "Orchestra" if local_app else config_dir


def kernel_mcp_for(vendor: Vendor, command: str, config_dir: Path) -> KernelMcpServer:
    """The kernel's MCP server as a hosted chat brain of ``vendor`` starts it."""
    return KernelMcpServer(
        name=MCP_SERVER_NAME,
        command=command,
        args=(
            "mcp",
            "--harness",
            vendor.value,
            "--entry",
            CHAT_BRAIN_ENTRY,
            "--config-dir",
            str(config_dir),
        ),
        # Claude Code defers MCP tools behind ToolSearch unless the server says otherwise
        # (a model turn before the first orchestra call of every session).
        always_load=vendor is Vendor.CLAUDE,
    )


def claude_lean(
    mcp: KernelMcpServer,
    *,
    project_root: Path,
    worktree_root: Path,
    state_dir: Path,
    permissions: BrainPermissionsConfig | None = None,
) -> LeanMode:
    """The brain's Claude Code flags (T-079): the user's own settings, skills, plugins and MCP
    servers load and the kernel's server is added; ``acceptEdits`` and the allow list let it
    work without questions; the ask rules (in ``settings_file``) and the deny rules apply; and a
    question goes to the kernel's ``permission_prompt`` tool. ``worktree_root`` (T-071) is a
    working directory too: the workspaces of the work orders the commander does itself."""
    return LeanMode(
        kernel_mcp=mcp,
        strict_mcp=False,
        settings_json=settings_text(claude_ask(permissions or BrainPermissionsConfig())),
        extra_args=(
            "--setting-sources",
            "user,project,local",
            "--permission-mode",
            CLAUDE_PERMISSION_MODE,
            "--permission-prompts",
            "host",
            "--permission-prompt-tool",
            PERMISSION_TOOL,
            "--add-dir",
            str(worktree_root),
            "--allowedTools",
            *claude_allowed(worktree_root),
            "--disallowedTools",
            *claude_denied(project_root, state_dir),
        ),
    )


def claude_brain_lean(
    state_dir: Path,
    config_dir: Path,
    command: str,
    project_root: Path,
    permissions: BrainPermissionsConfig | None = None,
) -> LeanMode:
    """The hosted Claude brain's flags."""
    return claude_lean(
        kernel_mcp_for(Vendor.CLAUDE, command, config_dir),
        project_root=project_root,
        worktree_root=state_dir / WORKTREE_DIR,
        state_dir=state_dir,
        permissions=permissions,
    )


def brain_policy(
    project_root: Path, state_dir: Path, permissions: BrainPermissionsConfig
) -> PermissionPolicy:
    """The rules the kernel judges a brain's tool requests by (both CLIs)."""
    return PermissionPolicy(
        project=str(project_root.absolute()),
        state_dir=str(state_dir.absolute()),
        ask_commands=permissions.ask_commands,
        ask_outside_project=permissions.ask_outside_project,
        mainline_branches=permissions.mainline_branches,
        allow_mcp_servers=permissions.allow_mcp_servers,
    )


async def project_branch(project: Path) -> str | None:
    """The branch checked out in ``project`` (``None``: detached, not a repository, no git)."""

    def read() -> str | None:
        try:
            done = subprocess.run(  # noqa: S603 - a fixed git command in the project directory
                ["git", "-C", str(project), "symbolic-ref", "--short", "-q", "HEAD"],  # noqa: S607
                capture_output=True,
                creationflags=NO_WINDOW,
                text=True,
                encoding="utf-8",
                timeout=5,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        name = done.stdout.strip()
        return name if done.returncode == 0 and name else None

    return await asyncio.to_thread(read)


CODEX_MCP_GRACE = 5.0
"""How long the Codex brain's first turn waits for Codex to say the kernel's MCP server is
starting (T-083 live check: without it the first turn ran without the Orchestra tools)."""


def build_brain_drivers(
    state_dir: Path,
    config_dir: Path,
    clock: Clock,
    *,
    project_root: Path,
    command: str | None = None,
    permissions: BrainPermissionsConfig | None = None,
    codex_command: str | None = None,
    gemini_mcp_servers: tuple[McpServerSpec, ...] = (),
) -> dict[ChatMember, Driver]:
    """Real drivers for Claude, Gemini and Codex. Constructing a driver starts nothing: the CLI is
    found when the first session opens, so a missing CLI shows up as a system message in the
    chat the first time that brain is asked."""
    if command is None:
        from orchestra.cli.plugin import resolve_orchestra_command  # noqa: PLC0415

        command = resolve_orchestra_command()
    return {
        ChatMember.CLAUDE: ClaudeDriver(
            clock=clock,
            runtime_dir=state_dir / "claude-chat",
            lean=claude_brain_lean(state_dir, config_dir, command, project_root, permissions),
            skip_permissions=False,
        ),
        ChatMember.GEMINI: AgyDriver(
            gemini_root=state_dir / "agy-chat",
            clock=clock,
            kernel_mcp=kernel_mcp_for(Vendor.AGY, command, config_dir),
            extra_mcp=tuple(
                KernelMcpServer(name=s.name, command=s.command, args=s.args, env=s.env)
                for s in gemini_mcp_servers
            ),
            skip_permissions=False,
            # The brain's own orchestra tools are approved at once; every other request goes
            # to the permission handler the brain host installs (T-079).
            allow_mcp_servers=(MCP_SERVER_NAME,),
        ),
        ChatMember.CODEX: codex_brain_driver(
            clock,
            command,
            config_dir,
            project_root,
            codex_command,
            approve_mcp=permissions.allow_mcp_servers if permissions is not None else (),
        ),
    }


def codex_brain_driver(
    clock: Clock,
    command: str,
    config_dir: Path,
    project_root: Path,
    codex_command: str | None = None,
    *,
    approve_mcp: tuple[str, ...] = (),
) -> CodexDriver:
    """The Codex driver of the chat brain (T-083): an app-server of its own, apart from the
    executors'; every approval goes to the kernel (``untrusted``, nothing sandboxed), the
    user's own MCP servers stay on, and the kernel's tools are the ``--entry chat`` ones."""
    mcp = kernel_mcp_for(Vendor.CODEX, command, config_dir)
    return CodexDriver(
        clock=clock,
        command=CodexCommand(argv=(codex_command,)) if codex_command else None,
        kernel_mcp=CodexKernelMcp(name=mcp.name, command=mcp.command, args=mcp.args),
        disable_user_mcp=False,
        server_cwd=project_root,
        brain=True,
        mcp_grace=CODEX_MCP_GRACE,
        approve_mcp=approve_mcp,
    )


def _fake_reply(_spec: SessionSpec) -> Reply:
    return Reply("Fake brain: heard you.")


def fake_brain_drivers() -> dict[ChatMember, Driver]:
    """Scripted brains for ``orchestra serve --fake``: they answer every turn the same way."""
    return {
        ChatMember.CLAUDE: FakeDriver((), vendor=Vendor.CLAUDE, default=_fake_reply),
        ChatMember.GEMINI: FakeDriver((), vendor=Vendor.AGY, default=_fake_reply),
        ChatMember.CODEX: FakeDriver((), vendor=Vendor.CODEX, default=_fake_reply),
    }
