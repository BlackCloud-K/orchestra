"""Claude as a console member (architecture 13.5, T-132 W4a): :func:`create_member`.

``create_member(launch, config)`` implements :class:`orchestra.kernel.console.ports.
MemberDriverFactory` (``config`` binds with ``functools.partial``). It builds a
:class:`ClaudeDriver` of its own for the member and the :class:`SessionSpec` to open or resume
(``driver.resume(session_id, spec)`` is Claude's native resume) with these rules:

* The user's own Claude Code stays in force: user, project and local settings and the user's MCP
  servers load, no ``--permission-mode`` and never ``--dangerously-skip-permissions``.
* What the user's permission mode would ask goes to ``launch.approval`` tool call by tool call
  (``allow once`` or ``deny``, never ``always``). No answer, an exception, a timeout or an
  answer that is not an option is a refusal; so is a request the CLI withdraws (cancelled).
* The environment is the user's, without the parent agent's marks and every ``ORCHESTRA_*``
  variable, and without ``ORCHESTRA_DELEGATED`` (a member is not a delegate: it may delegate).
* MCP: the caller passes ``personal_mcp``, the entry of the service that hosts the member (the
  personal entry, never the engineering or chat brain entry), and it is always written into the
  session's ``--mcp-config``. A ``--mcp-config`` server named ``orchestra`` takes the place of
  the user's registration of that name (probed on Claude Code 2.1.339), so the member has one
  ``orchestra`` and its ``ask`` reaches this service whatever the user registered. No
  engineering tools, no user config written.

How approvals reach the user (``ClaudeMemberConfig.approval``):

``"stdio"`` (default): ``--permission-prompt-tool stdio``. The CLI sends ``can_use_tool``
control requests on stdout and the driver answers on stdin in this process, so no MCP
subprocess is needed. **Unverified against a real CLI** (gate P-E); the wire shape follows the
Claude Agent SDK.

``"mcp"``: ``--permission-prompts host --permission-prompt-tool mcp__<name>__permission_prompt``
(what the engineering brain uses). The question is then asked by a stdio MCP server that
**W7 provides** (``mcp/approval.py``); this module only writes its entry into ``--mcp-config``
and never starts it. The contract W7 meets:

* ``ClaudeMemberConfig.approval_mcp`` is a function ``MemberLaunch -> KernelMcpServer`` that W6
  hands over from W7. It returns the command line of one stdio MCP server whose only tool is
  ``permission_prompt(tool_name, input, tool_use_id)``, with whatever ticket (in ``args`` or
  ``env``) lets that server reach the kernel's :class:`ApprovalBroker` for exactly this
  member, generation and turn binding. The server name must not be ``orchestra``.
* The tool returns the CLI's decision as JSON text: ``{"behavior": "allow", "updatedInput":
  <input>}`` or ``{"behavior": "deny", "message": <why>}``. Every failure is a deny.
* ``launch.approval`` is not used in this mode.

Example (W6 wiring, mcp mode)::

    def approval_mcp(launch: MemberLaunch) -> KernelMcpServer:
        ticket = broker_endpoint.issue(launch.member)      # W7
        return KernelMcpServer(
            name="orchestra-approval",
            command=sys.executable,
            args=("-m", "orchestra.mcp.approval", "--endpoint", endpoint.url),
            env={"ORCHESTRA_APPROVAL_TICKET": ticket},
        )

    factory = partial(create_member, config=ClaudeMemberConfig(approval="mcp",
                                                               approval_mcp=approval_mcp))
"""

import asyncio
import json
import os
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import JsonValue

from orchestra.drivers.base import SessionSpec
from orchestra.drivers.claude.driver import ClaudeDriver
from orchestra.drivers.claude.launch import ClaudeCommand, KernelMcpServer, LeanMode
from orchestra.drivers.claude.proc import ControlHandler
from orchestra.drivers.delegate_env import delegate_server_env
from orchestra.drivers.member import ask_or_refuse
from orchestra.drivers.preauth import claude_settings
from orchestra.kernel.clock import Clock
from orchestra.kernel.console.ports import MemberLaunch, MemberSession
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import mcp_server_key
from orchestra.schemas.console import ApprovalKind, ApprovalOption, ApprovalPrompt

__all__ = [
    "ALLOW_ONCE",
    "DENY",
    "ApprovalMcpFactory",
    "ClaudeMemberConfig",
    "create_member",
    "member_lean",
    "prompt_for",
]

ALLOW_ONCE = "allow_once"
DENY = "deny"
DETAIL_LIMIT = 4000
PERSONAL_NAME = "orchestra"
APPROVAL_TOOL = "permission_prompt"

ApprovalMcpFactory = Callable[[MemberLaunch], KernelMcpServer]
"""W7's stdio approval server for one member (module docstring, ``"mcp"`` mode)."""

_COMMAND_TOOLS = frozenset({"Bash", "PowerShell"})
_FILE_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit", "Read"})


@dataclass(frozen=True, slots=True)
class ClaudeMemberConfig:
    """The named settings of :func:`create_member` beyond the launch."""

    command: ClaudeCommand | None = None
    """How to start ``claude``; ``None`` looks it up on first use (PATH, native installer)."""
    runtime_dir: Path | None = None
    """Where the driver keeps per-session files (the MCP config); default: a temp folder."""
    environ: Mapping[str, str] | None = None
    """The base environment (default ``os.environ``), cleaned of agent and Orchestra marks."""
    personal_mcp: KernelMcpServer | None = None
    """The personal ``orchestra`` server of the hosting service, always added for the session
    (it replaces a user registration of the same name; this module reads no user config)."""
    approval: Literal["stdio", "mcp"] = "stdio"
    approval_mcp: ApprovalMcpFactory | None = None
    """Required for ``approval="mcp"``: W7's approval server (module docstring)."""
    approval_timeout: float | None = None
    """Seconds a tool call may wait for the user before it is refused; ``None``: the broker's
    own expiry decides."""
    clock: Clock | None = None
    request_timeout: float = 30.0
    interrupt_timeout: float = 10.0
    shutdown_grace: float = 5.0
    steer_receipt_timeout: float = 5.0


def _text(value: JsonValue) -> str:
    return value if isinstance(value, str) else ""


def _short(text: str) -> str:
    return text if len(text) <= DETAIL_LIMIT else text[: DETAIL_LIMIT - 3] + "..."


def prompt_for(tool_name: str, tool_input: Mapping[str, JsonValue]) -> ApprovalPrompt:
    """The question for one tool call: allow once or deny, nothing broader."""
    if tool_name in _COMMAND_TOOLS:
        kind, detail = ApprovalKind.COMMAND, _text(tool_input.get("command"))
    elif tool_name in _FILE_TOOLS:
        path = _text(tool_input.get("file_path")) or _text(tool_input.get("notebook_path"))
        kind, detail = ApprovalKind.FILE, path
    elif tool_name.startswith("mcp__"):
        kind, detail = ApprovalKind.MCP, ""
    else:
        kind, detail = ApprovalKind.OTHER, ""
    if not detail:
        detail = _short(repr(dict(tool_input)))
    return ApprovalPrompt(
        kind=kind,
        title=f"Claude wants to use {tool_name or 'a tool'}",
        detail=_short(detail),
        options=(
            ApprovalOption(id=ALLOW_ONCE, label="Allow once", allow=True),
            ApprovalOption(id=DENY, label="Deny", allow=False),
        ),
    )


def _deny(message: str) -> dict[str, JsonValue]:
    return {"behavior": "deny", "message": message}


def _make_handler(launch: MemberLaunch, timeout: float | None) -> ControlHandler:
    """The ``can_use_tool`` answer of one member: every failure path is a refusal."""

    async def handle(request: dict[str, JsonValue]) -> dict[str, JsonValue]:
        raw = request.get("input")
        tool_input: dict[str, JsonValue] = raw if isinstance(raw, dict) else {}
        name = _text(request.get("tool_name"))
        prompt = prompt_for(name, tool_input)
        try:
            option = await asyncio.wait_for(ask_or_refuse(launch.approval, prompt), timeout)
        except TimeoutError:
            return _deny("No answer arrived in time, so the call was refused.")
        if any(o.id == option and o.allow for o in prompt.options):
            return {"behavior": "allow", "updatedInput": tool_input}
        return _deny("The user refused this tool call.")

    return handle


def member_lean(config: ClaudeMemberConfig, launch: MemberLaunch) -> LeanMode:
    """The member's flags: the user's sources and permission mode, plus the approval route."""
    if config.approval == "stdio":
        args: tuple[str, ...] = ("--permission-prompt-tool", "stdio")
        extra: tuple[KernelMcpServer, ...] = ()
    else:
        if config.approval_mcp is None:
            raise ValueError(
                "approval='mcp' needs ClaudeMemberConfig.approval_mcp (W7's approval server). "
                "Pass it, or use approval='stdio'."
            )
        server = config.approval_mcp(launch)
        if mcp_server_key(server.name) == PERSONAL_NAME:
            raise ValueError(
                "The approval MCP server must not be named 'orchestra': that name is the "
                "user's personal Orchestra. Give it its own name, e.g. 'orchestra-approval'."
            )
        tool = f"mcp__{mcp_server_key(server.name)}__{APPROVAL_TOOL}"
        args = ("--permission-prompts", "host", "--permission-prompt-tool", tool)
        extra = (server,)
    settings_json, add_dirs = _grant_flags(launch)
    return LeanMode(
        kernel_mcp=config.personal_mcp,
        extra_mcp=extra,
        settings_json=settings_json,
        strict_mcp=False,
        extra_args=(*args, *add_dirs, "--include-partial-messages"),
    )


def _grant_flags(launch: MemberLaunch) -> tuple[str | None, tuple[str, ...]]:
    """The ``--settings`` text and ``--add-dir`` flags of the member's grant (T-158): session
    level allow and deny rules only, never Claude's own Auto or ``--permission-mode``. The
    user's, the project's and the organization's deny and ask rules still win by Claude's own
    precedence. ``(None, ())`` adds nothing."""
    grant = launch.grant
    settings = claude_settings(grant, launch.cwd) if grant is not None else None
    if settings is None or grant is None:
        return None, ()
    flags: list[str] = []
    permissions = settings.get("permissions")
    if isinstance(permissions, dict):
        directories = permissions.get("additionalDirectories")
        if isinstance(directories, list):
            for directory in directories:
                flags += ["--add-dir", str(directory)]
    return json.dumps(settings, ensure_ascii=False, indent=2) + "\n", tuple(flags)


def create_member(launch: MemberLaunch, config: ClaudeMemberConfig | None = None) -> MemberSession:
    """The Claude driver and session spec of one console member (module docstring)."""
    cfg = config or ClaudeMemberConfig()
    if launch.vendor is not Vendor.CLAUDE:
        raise ValueError(
            f"The Claude adapter was given a {launch.vendor.value} member. Use the factory of "
            "that vendor instead."
        )
    if cfg.personal_mcp is not None and mcp_server_key(cfg.personal_mcp.name) != PERSONAL_NAME:
        raise ValueError(
            "personal_mcp must be the user's personal 'orchestra' server entry; it is the "
            "only Orchestra server a member may load."
        )
    lean = member_lean(cfg, launch)
    handler = _make_handler(launch, cfg.approval_timeout) if cfg.approval == "stdio" else None
    driver = ClaudeDriver(
        clock=cfg.clock,
        command=cfg.command,
        runtime_dir=cfg.runtime_dir or Path(tempfile.gettempdir()) / "orchestra-claude-members",
        lean=lean,
        skip_permissions=False,
        request_timeout=cfg.request_timeout,
        interrupt_timeout=cfg.interrupt_timeout,
        shutdown_grace=cfg.shutdown_grace,
        steer_receipt_timeout=cfg.steer_receipt_timeout,
        session_jobs=True,
        control_handler=handler,
        member_mode=True,
    )
    environ = os.environ if cfg.environ is None else cfg.environ
    spec = SessionSpec(
        task=launch.member,
        worktree=launch.cwd,
        model=launch.model or "",
        effort=launch.effort,
        env=delegate_server_env(environ),
    )
    return MemberSession(driver=driver, spec=spec)
