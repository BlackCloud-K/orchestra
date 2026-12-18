"""Which MCP servers are Orchestra's own, and how each vendor is told to leave them out (T-088).

A delegate (COOP-07) must not reach Orchestra's dispatch tools, whatever name the user
registered the server under; every other MCP server stays. The judgement is by name and by the
registered command line. It returns a yes or no only: arguments of a user's MCP server can hold
secrets, so they are never logged, returned or put in an error message.
"""

import re
from collections.abc import Iterable, Mapping, Sequence
from itertools import pairwise
from pathlib import PureWindowsPath
from typing import cast

from orchestra.schemas.config import mcp_server_key

ORCHESTRA_KEY = "orchestra"
""":func:`mcp_server_key` of the name the kernel, the plugin and the installers register."""

_PLUGIN_NAME = re.compile(r"^plugin:([^:]+):([^:]+)$", re.IGNORECASE)


def is_orchestra_name(name: str) -> bool:
    """``orchestra`` in any case or separator form, or a name whose first word is
    ``orchestra`` (``orchestra-dev``, ``Orchestra_Local``). ``orchestrator`` is not."""
    key = mcp_server_key(name)
    return key == ORCHESTRA_KEY or key.startswith(f"{ORCHESTRA_KEY}_")


def _program(token: str) -> str:
    """``C:\\tools\\orchestra.exe`` -> ``orchestra``; quotes and case dropped."""
    stem = PureWindowsPath(token.strip().strip("'\"")).stem
    return stem.lower()


def runs_orchestra_mcp(command: str | None, args: Sequence[str] = ()) -> bool:
    """Whether the command line contains ``orchestra mcp`` (also inside one shell string such
    as ``cmd /c "orchestra mcp"``, or as ``python -m orchestra mcp``)."""
    words: list[str] = []
    for part in (command or "", *args):
        words.extend(part.split())
    return any(
        _program(first) == ORCHESTRA_KEY and second.strip("'\"").lower() == "mcp"
        for first, second in pairwise(words)
    )


def is_orchestra_server(name: str, command: str | None = None, args: Sequence[str] = ()) -> bool:
    """An MCP server is Orchestra's when its name or its command line says so."""
    return is_orchestra_name(name) or runs_orchestra_mcp(command, args)


def _strings(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list | tuple):
        items = cast("Iterable[object]", value)
        return tuple(item for item in items if isinstance(item, str))
    return ()


def orchestra_servers(servers: Mapping[str, object]) -> tuple[str, ...]:
    """The names, as registered, of the Orchestra servers in a ``name -> entry`` mapping (Codex
    ``config/read`` ``mcp_servers``, Claude ``.mcp.json`` ``mcpServers``)."""
    found: list[str] = []
    for name, entry in servers.items():
        command: str | None = None
        args: tuple[str, ...] = ()
        if isinstance(entry, Mapping):
            fields = cast("Mapping[str, object]", entry)
            raw = fields.get("command")
            command = raw if isinstance(raw, str) else None
            args = _strings(fields.get("args"))
        if is_orchestra_server(name, command, args):
            found.append(name)
    return tuple(found)


def claude_disallowed_tools(blocked: Iterable[str]) -> tuple[str, ...]:
    """``--disallowedTools`` patterns that hide the tools of the ``blocked`` servers from Claude.

    A plain name ``n`` gives ``mcp__<n>__*`` (a server from a settings file or ``--mcp-config``)
    and ``mcp__plugin_<n>_*`` (any server of a plugin called ``n``, such as Orchestra's own
    plugin). ``plugin:<p>:<s>`` (how ``claude mcp list`` names a plugin's server) gives
    ``mcp__plugin_<p>_<s>__*``. Names are compared as Claude writes them in tool names
    (:func:`mcp_server_key`). T-086 C2-C4 confirmed ``mcp__orchestra__*`` and the trailing
    ``mcp__plugin_*`` glob; the narrower plugin forms follow the same naming.
    """
    patterns: list[str] = []
    for name in blocked:
        plugin = _PLUGIN_NAME.match(name.strip())
        if plugin is not None:
            pkey, skey = mcp_server_key(plugin.group(1)), mcp_server_key(plugin.group(2))
            candidates = (f"mcp__plugin_{pkey}_{skey}__*",)
        else:
            key = mcp_server_key(name.strip())
            candidates = (f"mcp__{key}__*", f"mcp__plugin_{key}_*")
        patterns.extend(p for p in candidates if p not in patterns)
    return tuple(patterns)


def same_server_name(names: Iterable[str]) -> tuple[str, str] | None:
    """The first two names that are the same server name once compared as
    :func:`mcp_server_key` does, or ``None``."""
    seen: dict[str, str] = {}
    for name in names:
        key = mcp_server_key(name)
        if key in seen:
            return seen[key], name
        seen[key] = name
    return None
