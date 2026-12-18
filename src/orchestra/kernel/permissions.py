"""What a hosted brain's CLI may do without asking the user (T-079).

One pure judgement shared by both CLIs: Claude Code asks through its permission-prompt tool,
agy through ``session/request_permission``; both requests are turned into a :class:`ToolRequest`
and judged here by tool type, command and path. The verdict is one of

* ``allow``: the CLI is told yes at once;
* ``ask``: the user decides on a console card (:mod:`orchestra.kernel.tool_permissions`);
* ``deny``: refused, nobody is asked (``.orchestra/`` and the Orchestra state directory).

Nothing here reads the disk, the clock or the environment: the caller hands in the policy and
the checked-out branch. With a shell the deny rules and the ask list are best effort: a command
can always reach a path in a way a pattern does not spot, as with a Claude Code used alone.
"""

import fnmatch
import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import PurePath, PurePosixPath
from typing import cast

from orchestra.schemas.config import (
    DEFAULT_ASK_COMMANDS,
    DEFAULT_MAINLINE_BRANCHES,
    mcp_server_key,
)

ORCHESTRA_SERVER = "orchestra"
"""The kernel's own MCP server: its tools are always allowed."""
WORKTREE_DIR = "wt"
"""Below the state root: the workspaces of the work orders a commander does itself."""


class Verdict(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


class ToolKind(StrEnum):
    EXECUTE = "execute"
    EDIT = "edit"
    READ = "read"
    FETCH = "fetch"
    MCP = "mcp"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class ToolRequest:
    """One tool call a CLI wants to make, in terms both CLIs share."""

    tool: str
    kind: ToolKind
    command: str = ""
    paths: tuple[str, ...] = ()
    server: str | None = None

    def summary(self) -> str:
        """What the card shows: the command, or the paths, or the tool name."""
        text = self.command or ", ".join(self.paths) or self.server or self.tool
        return text if len(text) <= 600 else text[:597] + "..."


@dataclass(frozen=True, slots=True)
class PermissionPolicy:
    """The rules in force: the project, the Orchestra state directory, the user's ask list."""

    project: str
    """The project checkout (the brain's working directory), as a path string."""
    state_dir: str
    """The Orchestra state root (``%LOCALAPPDATA%/Orchestra``): tokens and session files live
    here; only its ``wt`` folder (the work-order workspaces) may be used."""
    ask_commands: tuple[str, ...] = DEFAULT_ASK_COMMANDS
    ask_outside_project: bool = True
    mainline_branches: tuple[str, ...] = DEFAULT_MAINLINE_BRANCHES
    allow_mcp_servers: tuple[str, ...] = ()
    """MCP servers whose tools need no question (compared by :func:`mcp_server_key`)."""


@dataclass(frozen=True, slots=True)
class Judgement:
    verdict: Verdict
    reason: str
    refined: bool = False
    """``allow`` only: the CLI asked because its own coarse rule matched, and the finer rule
    here says the call is fine (a merge that is not onto the mainline). Anything else the CLI
    asked about stays a question for the user."""


ALLOWED = Judgement(Verdict.ALLOW, "allowed")


# ---------------------------------------------------------------------------- requests


_CLAUDE_EXECUTE = {"bash", "powershell"}
_CLAUDE_EDIT = {"edit", "write", "multiedit", "notebookedit"}
_CLAUDE_READ = {"read", "glob", "grep", "ls", "notebookread"}
_CLAUDE_FETCH = {"webfetch", "websearch"}
_PATH_KEYS = (
    "file_path",
    "notebook_path",
    "path",
    "filepath",
    "targetfile",
    "absolutepath",
    "directorypath",
    "searchpath",
    "filename",
)
_COMMAND_KEYS = ("command", "commandline", "cmd", "script")


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _lower_keys(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        return {}
    return {str(k).lower(): v for k, v in raw.items()}  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]


def _paths_of(fields: dict[str, object]) -> tuple[str, ...]:
    found = [_text(fields[key]) for key in _PATH_KEYS if _text(fields.get(key))]
    return tuple(dict.fromkeys(found))


def request_from_claude(tool_name: str, tool_input: object) -> ToolRequest:
    """A Claude Code permission request (``tool_name`` and its input) as a :class:`ToolRequest`."""
    fields = _lower_keys(tool_input)
    key = tool_name.lower()
    if key.startswith("mcp__"):
        server = key.split("__")[1] if key.count("__") >= 2 else None
        return ToolRequest(tool_name, ToolKind.MCP, server=server)
    if key in _CLAUDE_EXECUTE:
        command = next((_text(fields[k]) for k in _COMMAND_KEYS if _text(fields.get(k))), "")
        return ToolRequest(tool_name, ToolKind.EXECUTE, command=command)
    if key in _CLAUDE_EDIT:
        return ToolRequest(tool_name, ToolKind.EDIT, paths=_paths_of(fields))
    if key in _CLAUDE_READ:
        return ToolRequest(tool_name, ToolKind.READ, paths=_paths_of(fields))
    if key in _CLAUDE_FETCH:
        return ToolRequest(tool_name, ToolKind.FETCH, command=_text(fields.get("url")))
    return ToolRequest(tool_name, ToolKind.OTHER, paths=_paths_of(fields))


_ACP_KINDS = {
    "execute": ToolKind.EXECUTE,
    "edit": ToolKind.EDIT,
    "delete": ToolKind.EDIT,
    "move": ToolKind.EDIT,
    "read": ToolKind.READ,
    "search": ToolKind.READ,
    "think": ToolKind.READ,
    "fetch": ToolKind.FETCH,
}
_NAME_HINTS = (
    (("run_command", "shell", "terminal", "bash", "exec", "command"), ToolKind.EXECUTE),
    (("write", "edit", "replace", "delete", "create", "patch", "move", "rename"), ToolKind.EDIT),
    (("search_web", "read_url", "fetch", "browse", "web"), ToolKind.FETCH),
    (("view", "read", "list", "grep", "find", "glob", "search", "outline"), ToolKind.READ),
)


def request_from_acp(params: object) -> ToolRequest:
    """An agy ``session/request_permission`` request as a :class:`ToolRequest`.

    agy names the tool in ``toolCall.name`` (``call_mcp_tool`` for MCP, with ``ServerName`` in
    ``rawInput``) and may carry an ACP ``kind``; both are used, the name last. A request that
    says nothing recognisable is ``other``: the user is asked."""
    fields = _lower_keys(_lower_keys(params).get("toolcall"))
    raw = _lower_keys(fields.get("rawinput"))
    name = _text(fields.get("name")) or _text(fields.get("title")) or "tool"
    lowered = name.lower()
    server = _text(raw.get("servername"))
    if lowered == "call_mcp_tool" or server:
        return ToolRequest(name, ToolKind.MCP, server=server or None)
    paths = list(_paths_of(raw))
    locations = fields.get("locations")
    if isinstance(locations, list):
        for item in cast("list[object]", locations):
            path = _text(_lower_keys(item).get("path"))
            if path and path not in paths:
                paths.append(path)
    command = next((_text(raw[k]) for k in _COMMAND_KEYS if _text(raw.get(k))), "")
    url = _text(raw.get("url")) or _text(raw.get("query"))
    kind = _ACP_KINDS.get(_text(fields.get("kind")).lower())
    if kind is None:
        kind = next(
            (found for hints, found in _NAME_HINTS if any(h in lowered for h in hints)),
            ToolKind.OTHER,
        )
    if kind is ToolKind.FETCH:
        command = command or url
    return ToolRequest(name, kind, command=command, paths=tuple(paths))


_SHELL_EXE = r"(?:[^\s\"']*[\\/])?(?:powershell|pwsh|cmd|bash|sh|zsh)(?:\.exe)?"
_SHELL_WRAPPER = re.compile(
    rf"^\s*(?:\"{_SHELL_EXE}\"|'{_SHELL_EXE}'|{_SHELL_EXE})"
    r"(?:\s+(?:-NoProfile|-NoLogo|-NonInteractive|-NoExit|/d|/s|-ExecutionPolicy\s+\S+"
    r"|-WindowStyle\s+\S+|-l|-i))*"
    r"\s+(?:-Command|-c|/c|-EncodedCommand)\s+(?P<body>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)


def strip_shell(command: str) -> str:
    """The command a Codex shell call runs: Codex gives the whole invocation (on Windows
    ``"C:\\...\\powershell.exe" -Command '<command>'``); the shell and its flags come off and so
    do the quotes around the command."""
    found = _SHELL_WRAPPER.match(command)
    if found is None:
        return command.strip()
    body = found.group("body").strip()
    if len(body) >= 2 and body[0] == body[-1] == "'":
        return body[1:-1].replace("''", "'")
    if len(body) >= 2 and body[0] == body[-1] == '"':
        return body[1:-1].replace('\\"', '"')
    return body


def _codex_actions(params: dict[str, object]) -> tuple[list[str], list[str]]:
    """The original commands and the paths of ``commandActions`` (best-effort by Codex)."""
    commands: list[str] = []
    paths: list[str] = []
    actions = params.get("commandactions")
    if isinstance(actions, list):
        for action in cast("list[object]", actions):
            fields = _lower_keys(action)
            text, path = _text(fields.get("command")), _text(fields.get("path"))
            if text:
                commands.append(text)
            if path:
                paths.append(path)
    return commands, paths


def request_from_codex(method: str, params: object, item: object = None) -> ToolRequest:
    """A Codex approval request as a :class:`ToolRequest`.

    ``item/commandExecution/requestApproval`` is a shell call: the command is the original one
    from ``commandActions`` when Codex parsed it (the shell and quotes around it are removed
    from ``command`` otherwise); when both are there and differ, both are judged, so a call
    cannot hide a part of itself in either. ``item/fileChange/requestApproval`` carries no path:
    ``item`` is the ``fileChange`` item announced earlier (``changes[].path``). A file change
    whose paths are not known is ``other``: the user is asked. Anything else is ``other``."""
    fields = _lower_keys(params)
    if method == "item/commandExecution/requestApproval":
        actions, action_paths = _codex_actions(fields)
        whole = strip_shell(_text(fields.get("command")))
        joined = "\n".join(actions)
        if whole and joined and _squash(whole) != _squash(joined):
            command = f"{whole}\n{joined}"
        else:
            command = whole or joined
        if not command:
            return ToolRequest("shell", ToolKind.OTHER, paths=tuple(action_paths))
        return ToolRequest("shell", ToolKind.EXECUTE, command=command, paths=tuple(action_paths))
    if method == "item/fileChange/requestApproval":
        paths: list[str] = []
        changes = _lower_keys(item).get("changes")
        if isinstance(changes, list):
            paths = [
                p for c in cast("list[object]", changes) if (p := _text(_lower_keys(c).get("path")))
            ]
        root = _text(fields.get("grantroot"))
        if root:
            paths.append(root)
        if not paths:
            return ToolRequest("apply_patch", ToolKind.OTHER)
        return ToolRequest("apply_patch", ToolKind.EDIT, paths=tuple(dict.fromkeys(paths)))
    return ToolRequest(method, ToolKind.OTHER)


def _squash(text: str) -> str:
    return " ".join(text.split())


# ---------------------------------------------------------------------------- paths


def _norm(path: str) -> str:
    """``path`` as compared: forward slashes, lower case, no trailing slash, ``.`` and ``..``
    folded (as far as the text allows: nothing is read from the disk)."""
    text = path.strip().strip("\"'").replace("\\", "/")
    drive = re.match(r"^/([a-zA-Z])/(.*)$", text)  # /c/Users/x (a POSIX-style drive path)
    if drive is not None:
        text = f"{drive.group(1)}:/{drive.group(2)}"
    parts: list[str] = []
    for part in PurePosixPath(text).parts:
        if part == "..":
            if len(parts) > 1:
                parts.pop()
        elif part != ".":
            parts.append(part)
    return "/".join(parts).replace("//", "/").rstrip("/").lower() if parts else ""


def _is_under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def _resolve(path: str, policy: PermissionPolicy) -> str:
    """The normalised absolute form of ``path`` (relative paths are the project's)."""
    text = path.strip().strip("\"'").replace("\\", "/")
    if text.startswith("~"):
        return "~"  # a home-directory path: outside the project, whatever follows
    if re.match(r"^([a-zA-Z]:)?/", text) or re.match(r"^/[a-zA-Z]/", text):
        return _norm(text)
    return _norm(f"{_norm(policy.project)}/{text}")


def _protected_path(norm: str, policy: PermissionPolicy) -> str | None:
    """Why ``norm`` (a normalised absolute path) is off limits, or ``None``."""
    if "/.orchestra/" in f"{norm}/" or norm == ".orchestra":
        return "the project's .orchestra folder holds the event log and sealed answers"
    state = _norm(policy.state_dir)
    if state and _is_under(norm, state) and not _is_under(norm, f"{state}/{WORKTREE_DIR}"):
        return "the Orchestra state folder holds tokens and session files"
    return None


_STATE_MARKERS = (
    "appdata/local/orchestra",
    "localappdata%/orchestra",
    "localappdata/orchestra",
    "localappdata)/orchestra",
)


def _protected_command(command: str, policy: PermissionPolicy) -> str | None:
    """Why a command that names ``.orchestra`` or the state folder is refused, or ``None``."""
    text = command.replace("\\", "/").lower()
    if re.search(r"(^|[^a-z0-9_])\.orchestra(?![a-z0-9_.-])", text):
        return "the project's .orchestra folder holds the event log and sealed answers"
    state = _norm(policy.state_dir)
    markers = (*_STATE_MARKERS, state) if state else _STATE_MARKERS
    for marker in markers:
        start = 0
        while (at := text.find(marker, start)) >= 0:
            after = text[at + len(marker) :]
            if not re.match(rf"/{WORKTREE_DIR}(/|$|[^a-z0-9_.-])", after):
                return "the Orchestra state folder holds tokens and session files"
            start = at + len(marker)
    return None


# ---------------------------------------------------------------------------- commands


_SEPARATORS = re.compile(r"&&|\|\||[;|\n&]")
_GIT_GLOBAL = re.compile(
    r"\bgit((?:\s+(?:-c\s+\S+|-C\s+\S+|--git-dir[= ]\S+|--work-tree[= ]\S+|--no-pager|-p|-P))+)"
)
_PREFIX = re.compile(
    r"^(?:(?:sudo|call|start|command|env|time|nohup)\s+|[A-Za-z_][A-Za-z0-9_]*=\S*\s+|[&.]\s+)+"
)


def segments(command: str) -> tuple[str, ...]:
    """The simple commands of ``command``, in order: split at ``&&``, ``||``, ``;``, ``|`` and
    line ends; a ``bash -c "..."`` or ``powershell -Command "..."`` wrapper is seen through
    because its quotes are simply stripped."""
    out: list[str] = []
    for raw in _SEPARATORS.split(command):
        text = raw.strip().strip("\"'`()").strip()
        text = re.sub(
            r"^(?:(?:cmd(?:\.exe)?\s+/c|(?:ba|z|da)?sh\s+-l?c|(?:pwsh|powershell)(?:\.exe)?"
            r"(?:\s+-\w+)*?\s+-(?:c|command))\s+)",
            "",
            text,
            flags=re.IGNORECASE,
        )
        text = _PREFIX.sub("", text.strip("\"'`()").strip())
        if text:
            out.append(_GIT_GLOBAL.sub("git", text))
    return tuple(out)


def _matches(segment: str, pattern: str) -> bool:
    low, pat = segment.lower(), pattern.lower()
    if fnmatch.fnmatchcase(low, pat):
        return True
    return pat.endswith(" *") and fnmatch.fnmatchcase(low, pat[:-2])


def asked_command(command: str, patterns: tuple[str, ...]) -> str | None:
    """The first ask pattern some simple command of ``command`` matches."""
    for segment in segments(command):
        for pattern in patterns:
            if _matches(segment, pattern):
                return pattern
    return None


def _git_words(segment: str) -> list[str]:
    return [w for w in segment.replace("\t", " ").split(" ") if w]


def merges_into_mainline(command: str, branch: str | None, mainline: tuple[str, ...]) -> bool:
    """Whether ``command`` merges into the mainline: a ``git merge`` while the checked-out
    branch (``branch``, then what ``git checkout``/``git switch`` in the same command change it
    to) is a mainline one. An unknown branch counts as the mainline: the user is asked."""
    names = {m.lower() for m in mainline}
    current = None if branch is None else branch.lower()
    for segment in segments(command):
        words = _git_words(segment)
        if len(words) < 2 or words[0].lower() != "git":
            continue
        sub, rest = words[1].lower(), words[2:]
        if sub in ("checkout", "switch"):
            args = [w for w in rest if not w.startswith("-")]
            creates = any(w in ("-b", "-B", "-c", "-C", "--create") for w in rest)
            if args:
                current = args[0].lower()
            elif creates:
                current = None
        elif (
            sub == "merge"
            and not any(w in ("--abort", "--quit") for w in rest)
            and (current is None or current in names)
        ):
            return True
    return False


# ---------------------------------------------------------------------------- judging


def judge(  # noqa: PLR0911 - one early return per kind of request
    request: ToolRequest, policy: PermissionPolicy, *, branch: str | None = None
) -> Judgement:
    """The verdict on one tool call. ``branch`` is the checked-out branch of the project."""
    if request.kind is ToolKind.MCP:
        if request.server == ORCHESTRA_SERVER:
            return ALLOWED
        if request.server and mcp_server_key(request.server) in {
            mcp_server_key(name) for name in policy.allow_mcp_servers
        }:
            return Judgement(
                Verdict.ALLOW, f"the MCP server {request.server} is on the allow list", refined=True
            )
        return Judgement(Verdict.ASK, f"a tool of the MCP server {request.server or '?'}")
    for path in request.paths:
        why = _protected_path(_resolve(path, policy), policy)
        if why is not None:
            return Judgement(Verdict.DENY, why)
    if request.kind is ToolKind.EXECUTE:
        return _judge_command(request.command, policy, branch)
    if request.kind is ToolKind.EDIT:
        return _judge_edit(request, policy)
    if request.kind in (ToolKind.READ, ToolKind.FETCH):
        return ALLOWED
    return Judgement(Verdict.ASK, f"the tool {request.tool}")


def _judge_command(command: str, policy: PermissionPolicy, branch: str | None) -> Judgement:
    why = _protected_command(command, policy)
    if why is not None:
        return Judgement(Verdict.DENY, why)
    pattern = asked_command(command, policy.ask_commands)
    if pattern is not None:
        return Judgement(Verdict.ASK, f"matches the ask list ({pattern.strip()})")
    if re.search(r"\bgit\b", command, re.IGNORECASE):
        if merges_into_mainline(command, branch, policy.mainline_branches):
            return Judgement(Verdict.ASK, "merges into the mainline branch")
        if re.search(r"\bgit\b.*\bmerge\b", command, re.IGNORECASE):
            return Judgement(Verdict.ALLOW, "a merge that is not onto the mainline", refined=True)
    return ALLOWED


def _judge_edit(request: ToolRequest, policy: PermissionPolicy) -> Judgement:
    if not policy.ask_outside_project:
        return ALLOWED
    project = _norm(policy.project)
    work = f"{_norm(policy.state_dir)}/{WORKTREE_DIR}"
    for path in request.paths:
        full = _resolve(path, policy)
        if not (_is_under(full, project) or _is_under(full, work)):
            return Judgement(Verdict.ASK, f"writes outside the project: {path}")
    return ALLOWED


def is_mainline(branch: str | None, policy: PermissionPolicy) -> bool:
    return branch is not None and branch.lower() in {m.lower() for m in policy.mainline_branches}


def display_path(path: PurePath) -> str:
    """A path as a rule or a card shows it: forward slashes."""
    return path.as_posix()
