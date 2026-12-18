"""Pre-authorization of personal delegates (COOP-16, T-105): one grant, three native settings.

The user decided (2026-12-13, after the A0 probe) that a personal delegate may do class 1 and
class 2 work without asking and is never granted class 3. Each vendor expresses that in its own
session-level settings, built here from one :class:`DelegateGrant`:

- Claude: a ``--settings`` file with ``permissions.allow``, ``deny`` and
  ``additionalDirectories`` (:func:`claude_settings`); the user's and the project's deny and ask
  rules win by Claude's own precedence.
- Codex: thread-level ``config`` and parameters (:func:`codex_thread_grant`), never looser than
  what the user's ``config/read`` shows (:func:`codex_user_limits`).
- agy: a ``settings.json`` in an app-data directory of Orchestra's own
  (:func:`agy_settings`), the user's own settings merged in, reached by a path relative to the
  agy home (:func:`relative_app_data_dir`).

Console members (T-158) use the same machinery through :func:`member_grant`: ``manual`` adds
nothing but a read-only upload folder (:attr:`DelegateGrant.read_dirs`), ``auto`` is the
configured delegate grant plus Orchestra's four personal tools. Vendor Auto modes and Codex's
``auto_review`` are never switched on (A0): the grant is only session-level allow and deny rules.

Everything here is pure: no file is read or written and no clock is read. The direct limits
(``git push``, recursive deletes, publishing, vendor and credential folders) only stop the
plain spellings; they are not a sandbox (accepted residual risk, design 0.2).
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePath, PureWindowsPath
from typing import cast

from pydantic import JsonValue

from orchestra.schemas.common import FrozenModel
from orchestra.schemas.config import DelegatePermissionsConfig, PreauthLevel, mcp_server_key
from orchestra.schemas.console import ApprovalMode

JsonObject = dict[str, JsonValue]

ORCHESTRA_MCP_SERVER = "orchestra"
ORCHESTRA_MCP_TOOLS: tuple[str, ...] = ("ask_models", "ask", "ask_get", "ask_cancel")
"""The personal service's MCP tools, denied to agy delegates by name as well as by ``*``."""
MEMBER_MCP_TOOLS: tuple[str, ...] = tuple(
    f"{ORCHESTRA_MCP_SERVER}/{t}" for t in ORCHESTRA_MCP_TOOLS
)
"""``server/tool`` entries a console member in ``auto`` mode may call without asking (T-158)."""

VENDOR_DIRS: tuple[str, ...] = (".claude", ".codex", ".gemini", ".ssh")
"""Folders under the user's home a delegate must not write (vendor configuration, keys)."""
VENDOR_FILES: tuple[str, ...] = (".claude.json", ".git-credentials", ".gitconfig")
"""Files under the user's home a delegate must not write."""

COMMAND_PREFIXES: tuple[str, ...] = (
    "git push",
    "rm -r",
    "rm -R",
    "rm -rf",
    "rm -fr",
    "rd /s",
    "rmdir /s",
    "npm publish",
    "uv publish",
    "twine upload",
    "cargo publish",
    "gh release",
)
"""Commands refused at the start of a command line and anywhere inside one (class 3)."""
COMMAND_WILDCARDS: tuple[str, ...] = (
    "*git*push*",
    "*Remove-Item*-Recurse*",
    "*remove-item*-recurse*",
)
"""Spellings with words in between (``git -C x push``, ``Remove-Item x -Recurse``)."""

CLAUDE_CLASS1_TOOLS: tuple[str, ...] = ("WebSearch", "WebFetch", "Skill", "Agent")
CLAUDE_SHELLS: tuple[str, ...] = ("Bash", "PowerShell")

CODEX_APPROVALS_REVIEWER = "user"
"""Approval requests go to the client (the driver, which declines them), never to Codex's own
reviewer, which could approve on the delegate's behalf."""
CODEX_LOOSE_POLICIES = frozenset({"never", "on-failure", "on-request"})
"""User approval policies the delegate's ``on-request`` does not loosen; anything else
(``untrusted``, a granular table, an unknown value) is left as the user set it."""


class UnreadableSettingsError(ValueError):
    """A user setting this module must judge has a shape it cannot read."""


class DelegateGrant(FrozenModel):
    """What a personal delegate (or, T-158, a console member) may do without asking, from
    ``delegates.permissions``."""

    level: PreauthLevel
    extra_dirs: tuple[Path, ...] = ()
    mcp_tools: tuple[str, ...] = ()
    """``server/tool`` entries (format checked by the configuration)."""
    protected_dirs: tuple[Path, ...] = ()
    """Folders no delegate may write: the vendors', the keys', and Orchestra's own."""
    protected_files: tuple[Path, ...] = ()
    read_dirs: tuple[Path, ...] = ()
    """Folders that are read without asking and never written (a console member's uploads,
    T-158). They count even at level ``off``."""
    orchestra_tools: bool = False
    """The holder may use Orchestra's own personal tools (a console member, not a delegate):
    agy's deny of ``orchestra/*`` is left out."""

    @property
    def active(self) -> bool:
        """``False`` when the drivers add nothing: level ``off`` and no read-only folder."""
        return self.level != "off" or bool(self.read_dirs)

    @property
    def works(self) -> bool:
        """The level opens class 1 work (writes in the working directory and the like)."""
        return self.level != "off"

    @property
    def extended(self) -> bool:
        return self.level == "extended"

    def tools(self) -> tuple[tuple[str, str], ...]:
        """``mcp_tools`` split into ``(server, tool)``."""
        pairs: list[tuple[str, str]] = []
        for entry in self.mcp_tools:
            server, _, tool = entry.partition("/")
            pairs.append((server, tool))
        return tuple(pairs)


def delegate_grant(
    config: DelegatePermissionsConfig, *, home: Path, orchestra_dirs: Sequence[Path] = ()
) -> DelegateGrant:
    """The grant of ``config``: the vendor and credential paths under ``home`` and
    ``orchestra_dirs`` (Orchestra's configuration and state) are protected."""
    dirs = _unique((*(home / name for name in VENDOR_DIRS), *orchestra_dirs))
    return DelegateGrant(
        level=config.level,
        extra_dirs=config.extra_dirs,
        mcp_tools=config.mcp_tools,
        protected_dirs=dirs,
        protected_files=tuple(home / name for name in VENDOR_FILES),
    )


def member_grant(
    mode: ApprovalMode,
    config: DelegatePermissionsConfig,
    *,
    home: Path,
    cwd: Path,
    uploads_dir: Path,
    history_dir: Path | None = None,
    orchestra_dirs: Sequence[Path] = (),
) -> DelegateGrant:
    """The grant of a console member for ``mode`` (T-158).

    ``manual``: nothing the user's own settings would not already say, but the upload folder
    ``uploads_dir`` and the history folder ``history_dir`` (the conversations' history files,
    T-164) are read without asking (and written never). ``auto``: ``config``'s
    delegate grant (never above ``extended``; ``off`` stays ``off``) plus Orchestra's four
    personal tools. Class 3 stays denied in both. A protected folder that holds ``cwd`` is left
    out of the protected list, so a member can work in a chat folder under Orchestra's own
    state root; the upload folder stays write-protected by its own rule."""
    read_dirs = (uploads_dir,) if history_dir is None else (uploads_dir, history_dir)
    if mode == "manual":
        return DelegateGrant(level="off", read_dirs=read_dirs, orchestra_tools=True)
    base = delegate_grant(config, home=home, orchestra_dirs=orchestra_dirs)
    protected = tuple(d for d in base.protected_dirs if not _inside(cwd, d))
    return base.model_copy(
        update={
            "protected_dirs": protected,
            "mcp_tools": _unique((*base.mcp_tools, *MEMBER_MCP_TOOLS)),
            "read_dirs": read_dirs,
            "orchestra_tools": True,
        }
    )


def _inside(path: Path, folder: Path) -> bool:
    try:
        return PureWindowsPath(path).is_relative_to(PureWindowsPath(folder))
    except ValueError:
        return False


def _unique[T](items: Iterable[T]) -> tuple[T, ...]:
    return tuple(dict.fromkeys(items))


# ---------------------------------------------------------------------------- Claude


def claude_path_rule(path: PurePath, *, directory: bool = True) -> str:
    """A path as Claude's permission rules write an absolute one: ``C:\\Users\\x`` ->
    ``//c/Users/x/**`` (lower-case drive, forward slashes, ``**`` for a directory's contents;
    A0). A file keeps its own name and gets no ``/**``."""
    win = PureWindowsPath(path)
    if win.drive.endswith(":"):
        rest = "/".join(win.parts[1:])
        text = f"//{win.drive[0].lower()}/{rest}".rstrip("/")
    else:
        posix = path.as_posix()
        text = "/" + posix if posix.startswith("/") and not posix.startswith("//") else posix
    return f"{text}/**" if directory else text


def claude_mcp_name(name: str) -> str:
    """A server or tool name as Claude Code writes it in a tool name: every character other
    than a letter, a digit, ``_`` or ``-`` becomes ``_`` (``plugin:p:s`` -> ``plugin_p_s``)."""
    return re.sub(r"[^A-Za-z0-9_-]", "_", name)


def claude_command_deny() -> tuple[str, ...]:
    """The shell rules of the direct limits, for both of Claude's shell tools."""
    rules: list[str] = []
    for shell in CLAUDE_SHELLS:
        rules.extend(f"{shell}({prefix}:*)" for prefix in COMMAND_PREFIXES)
        rules.extend(f"{shell}(*{prefix}*)" for prefix in COMMAND_PREFIXES)
        rules.extend(f"{shell}({pattern})" for pattern in COMMAND_WILDCARDS)
    return _unique(rules)


def claude_settings(grant: DelegateGrant, cwd: Path) -> JsonObject | None:
    """The ``--settings`` content of a delegate session in ``cwd``; ``None`` for ``off``.

    Orchestra's own MCP tools are hidden by ``--disallowedTools`` as before, not here."""
    if not grant.active:
        return None
    allow: list[str] = []
    deny: list[str] = []
    if grant.works:
        for directory in _unique((cwd, *grant.extra_dirs)):
            rule = claude_path_rule(directory)
            allow += [f"Read({rule})", f"Edit({rule})", f"Write({rule})"]
        allow += CLAUDE_CLASS1_TOOLS
    allow += [
        f"mcp__{claude_mcp_name(server)}__{claude_mcp_name(tool)}" for server, tool in grant.tools()
    ]
    if grant.extended:
        allow += CLAUDE_SHELLS
    if grant.works:
        deny += claude_command_deny()
        for directory in grant.protected_dirs:
            rule = claude_path_rule(directory)
            deny += [f"Edit({rule})", f"Write({rule})"]
        for file in grant.protected_files:
            rule = claude_path_rule(file, directory=False)
            deny += [f"Edit({rule})", f"Write({rule})"]
    for directory in grant.read_dirs:
        rule = claude_path_rule(directory)
        allow.append(f"Read({rule})")
        deny += [f"Edit({rule})", f"Write({rule})"]
    permissions: JsonObject = {
        "allow": list(_unique(allow)),
        "deny": list(_unique(deny)),
    }
    directories = _unique((*grant.extra_dirs, *grant.read_dirs))
    if directories:
        permissions["additionalDirectories"] = [str(d) for d in directories]
    return {"permissions": permissions}


# ---------------------------------------------------------------------------- Codex


@dataclass(frozen=True, slots=True)
class CodexUserLimits:
    """The few keys of the user's Codex configuration a delegate thread must not loosen."""

    sandbox_mode: str | None = None
    approval_policy: JsonValue = None
    workspace_write: Mapping[str, JsonValue] = field(default_factory=dict[str, JsonValue])
    """``sandbox_workspace_write`` as the user wrote it (kept in the thread's override)."""
    servers: tuple[str, ...] = ()
    """MCP servers of the user's configuration, as registered."""
    locked_servers: frozenset[str] = frozenset()
    """Servers with an explicit ``default_tools_approval_mode``."""
    locked_tools: frozenset[tuple[str, str]] = frozenset()
    """``(server, tool)`` with an explicit ``tools.<tool>.approval_mode``."""

    @property
    def network_off(self) -> bool:
        """The user set ``sandbox_workspace_write.network_access = false`` explicitly."""
        return self.workspace_write.get("network_access") is False


def _table(value: JsonValue, where: str) -> Mapping[str, JsonValue]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise UnreadableSettingsError(f"'{where}' is not a table")
    return value


def codex_user_limits(config: Mapping[str, JsonValue]) -> CodexUserLimits:
    """Read the limits out of ``config/read``'s ``config``. Raises ``ValueError`` when one of
    the keys has a shape that cannot be judged (the caller then refuses to start the thread
    rather than loosen anything)."""
    sandbox = config.get("sandbox_mode")
    if sandbox is not None and not isinstance(sandbox, str):
        raise ValueError("'sandbox_mode' is not a string")
    workspace = dict(_table(config.get("sandbox_workspace_write"), "sandbox_workspace_write"))
    network = workspace.get("network_access")
    if network is not None and not isinstance(network, bool):
        raise ValueError("'sandbox_workspace_write.network_access' is not true or false")
    roots = workspace.get("writable_roots")
    if roots is not None and not (
        isinstance(roots, list) and all(isinstance(r, str) for r in roots)
    ):
        raise ValueError("'sandbox_workspace_write.writable_roots' is not a list of paths")
    servers = _table(config.get("mcp_servers"), "mcp_servers")
    locked_servers: set[str] = set()
    locked_tools: set[tuple[str, str]] = set()
    for name, entry in servers.items():
        fields = _table(entry, f"mcp_servers.{name}")
        if fields.get("default_tools_approval_mode") is not None:
            locked_servers.add(name)
        for tool, settings in _table(fields.get("tools"), f"mcp_servers.{name}.tools").items():
            tool_fields = _table(settings, f"mcp_servers.{name}.tools.{tool}")
            if tool_fields.get("approval_mode") is not None:
                locked_tools.add((name, tool))
    return CodexUserLimits(
        sandbox_mode=sandbox,
        approval_policy=config.get("approval_policy"),
        workspace_write=workspace,
        servers=tuple(servers),
        locked_servers=frozenset(locked_servers),
        locked_tools=frozenset(locked_tools),
    )


@dataclass(frozen=True, slots=True)
class CodexGrant:
    """What :func:`orchestra.drivers.codex.protocol.thread_params` adds for a grant."""

    config: JsonObject
    """Thread-level ``config``: ``sandbox_workspace_write`` and per-tool MCP approvals."""
    sandbox: str | None = None
    """A sandbox mode replacing the delegate's ``workspace-write`` (the user's ``read-only``)."""
    keep_user_approval: bool = False
    """Send no ``approvalPolicy``: the user's own (``untrusted`` or another strict form) stays."""
    approvals_reviewer: str = CODEX_APPROVALS_REVIEWER
    workspace: bool = False
    """The grant opens work (not just tools): a console member's thread, which otherwise keeps
    the user's native sandbox and policy, then gets the delegate's ``workspace-write`` and
    ``on-request`` (T-161), still under ``sandbox`` and ``keep_user_approval``."""


def _configured_name(server: str, configured: Sequence[str]) -> str | None:
    if server in configured:
        return server
    key = mcp_server_key(server)
    return next((name for name in configured if mcp_server_key(name) == key), None)


def codex_thread_grant(
    grant: DelegateGrant, limits: CodexUserLimits, injected: Sequence[str] = ()
) -> CodexGrant | None:
    """The thread settings of a grant under the user's limits; ``None`` for ``off``.

    - ``read-only`` sandbox stays read-only (no writable roots, no network);
    - ``untrusted`` or any approval policy this cannot rank stays as the user set it;
    - an explicit ``network_access = false`` is kept;
    - a tool whose server or tool approval mode the user set explicitly is left alone, and a
      tool of a server the user has not registered is skipped (no half server entry).

    Writable roots are the grant's extra directories next to the user's own; the thread's
    ``cwd`` is always writable. The user's other ``sandbox_workspace_write`` keys are copied
    so a replacing (not merging) override could not drop them.

    ``injected`` (T-158): servers the thread's own ``config`` defines (a console member's
    ``orchestra`` entry); they count as configured, and the user's explicit approval modes on
    the same name are still kept. Folders read without asking (``read_dirs``) need nothing
    here: Codex reads outside the working directory in its sandbox."""
    if not grant.active or not (grant.works or grant.mcp_tools):
        return None
    config: JsonObject = {}
    sandbox = "read-only" if limits.sandbox_mode == "read-only" else None
    if sandbox is None and grant.works:
        workspace: JsonObject = dict(limits.workspace_write)
        user_roots = cast("list[str]", workspace.get("writable_roots") or [])
        roots = _unique((*user_roots, *(str(d) for d in grant.extra_dirs)))
        if roots:
            workspace["writable_roots"] = list(roots)
        if grant.extended and not limits.network_off:
            workspace["network_access"] = True
        if workspace:
            config["sandbox_workspace_write"] = workspace
    servers: JsonObject = {}
    for server, tool in grant.tools():
        name = _configured_name(server, (*limits.servers, *injected))
        if name is None or name in limits.locked_servers or (name, tool) in limits.locked_tools:
            continue
        entry = cast("JsonObject", servers.setdefault(name, {"tools": {}}))
        tools = cast("JsonObject", entry["tools"])
        tools[tool] = {"approval_mode": "approve"}
    if servers:
        config["mcp_servers"] = servers
    policy = limits.approval_policy
    keep = policy is not None and not (isinstance(policy, str) and policy in CODEX_LOOSE_POLICIES)
    return CodexGrant(
        config=config, sandbox=sandbox, keep_user_approval=keep, workspace=grant.works
    )


# ---------------------------------------------------------------------------- agy


AGY_SETTINGS_FILE_NAME = "settings.json"
AGY_ALLOW_ALL_COMMANDS = r"command(regex:[\s\S]*)"
AGY_LEGACY_ALLOW_ALL_COMMANDS = "command(regex:.*)"


def _agy_path(path: PurePath) -> str:
    """``C:\\Users\\x`` -> ``C:/Users/x`` (A0's form of ``read_file`` and ``write_file``)."""
    return path.as_posix()


def _regex(prefix: str) -> str:
    return r"[\s\S]*" + r"\s+".join(prefix.split()) + r"[\s\S]*"


def agy_command_deny() -> tuple[str, ...]:
    """The shell rules of the direct limits. agy matches a plain command rule against the
    whole command line only (A0), so each limit is also written as a regular expression
    spanning multiple lines."""
    rules = [f"command({prefix})" for prefix in COMMAND_PREFIXES]
    rules += [f"command(regex:{_regex(prefix)})" for prefix in COMMAND_PREFIXES]
    rules += [
        r"command(regex:[\s\S]*git[\s\S]*push[\s\S]*)",
        r"command(regex:[\s\S]*[Rr]emove-[Ii]tem[\s\S]*-[Rr]ecurse[\s\S]*)",
    ]
    return _unique(rules)


def _strings(value: JsonValue, where: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"'{where}' is not a list of rules")
    return cast("list[str]", value)


def agy_settings(
    grant: DelegateGrant, cwd: Path, user_settings: Mapping[str, JsonValue]
) -> JsonObject | None:
    """The ``settings.json`` of a delegate session in ``cwd``; ``None`` for ``off``.

    ``user_settings`` is the user's own ``antigravity-cli/settings.json`` (empty when there is
    none); agy does not read it once ``--app-data-dir`` points elsewhere, so every key of it is
    kept and its ``allow``, ``deny`` and ``ask`` rules come first. A rule of Orchestra's that
    the user denies or asks for is not allowed. Raises ``ValueError`` when the user's
    ``permissions`` cannot be read as lists of rules."""
    if not grant.active:
        return None
    raw = user_settings.get("permissions")
    user = _table(raw, "permissions")
    user_allow = _strings(user.get("allow"), "permissions.allow")
    user_deny = _strings(user.get("deny"), "permissions.deny")
    user_ask = _strings(user.get("ask"), "permissions.ask")
    allow: list[str] = []
    if grant.works:
        for directory in _unique((cwd, *grant.extra_dirs)):
            text = _agy_path(directory)
            allow += [f"read_file({text})", f"write_file({text})"]
    allow += [f"mcp({server}/{tool})" for server, tool in grant.tools()]
    allow += [f"read_file({_agy_path(d)})" for d in grant.read_dirs]
    if grant.extended:
        allow.append(AGY_ALLOW_ALL_COMMANDS)
    deny: list[str] = []
    if grant.works:
        deny += agy_command_deny()
        deny += [
            f"write_file({_agy_path(p)})" for p in (*grant.protected_dirs, *grant.protected_files)
        ]
    deny += [f"write_file({_agy_path(d)})" for d in grant.read_dirs]
    if not grant.orchestra_tools:
        deny.append(f"mcp({ORCHESTRA_MCP_SERVER}/*)")
        deny += [f"mcp({ORCHESTRA_MCP_SERVER}/{tool})" for tool in ORCHESTRA_MCP_TOOLS]
    all_deny = _unique((*user_deny, *deny))
    held = set(all_deny) | set(user_ask)
    if AGY_LEGACY_ALLOW_ALL_COMMANDS in held:
        held.add(AGY_ALLOW_ALL_COMMANDS)
    merged_allow = [rule for rule in _unique((*user_allow, *allow)) if rule not in held]
    settings: JsonObject = dict(user_settings)
    permissions: JsonObject = dict(user)
    permissions["allow"] = list(merged_allow)
    permissions["deny"] = list(all_deny)
    permissions["ask"] = list(user_ask)
    settings["permissions"] = permissions
    return settings


def relative_app_data_dir(target: PurePath, gemini_dir: PurePath) -> str | None:
    """``target`` written relative to ``gemini_dir`` with ``/`` separators (agy refuses an
    absolute ``--app-data-dir``; A0 used ``../app_A``), or ``None`` when that cannot be done:
    a relative path, another drive or root, or a ``..`` part in either path."""
    if not (target.is_absolute() and gemini_dir.is_absolute()):
        return None
    windows = isinstance(target, PureWindowsPath) or isinstance(gemini_dir, PureWindowsPath)

    def same(a: str, b: str) -> bool:
        return a.casefold() == b.casefold() if windows else a == b

    if not same(target.anchor, gemini_dir.anchor):
        return None
    ours, base = target.parts[1:], gemini_dir.parts[1:]
    if ".." in ours or ".." in base:
        return None
    common = 0
    while common < min(len(ours), len(base)) and same(ours[common], base[common]):
        common += 1
    parts = [".."] * (len(base) - common) + list(ours[common:])
    return "/".join(parts) or "."
