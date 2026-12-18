"""The MCP handshake of the personal proxy, in the standard library only (T-123).

``initialize``, ``server/discover``, ``notifications/initialized`` and ``ping`` are answered
from the request alone, so the console script can reply to them before the heavy modules
(pydantic, httpx, the kernel client) are imported. ``PersonalMcpServer.handle_message`` and the
fast entry in ``orchestra.cli.entry`` both call :func:`handshake_reply`, so the two never differ.

Keep this module free of third-party imports and of the ``orchestra.mcp`` package, whose
``__init__`` imports the kernel proxy.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, cast

MODERN_PROTOCOL = "2026-07-28"
"""The protocol revision served to clients that declare tasks."""

TASKS_EXTENSION = "io.modelcontextprotocol/tasks"
META_PROTOCOL = "io.modelcontextprotocol/protocolVersion"
META_CLIENT_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

CACHE_TTL_MS = 3_600_000
"""Discover and tool-list results only change with an Orchestra upgrade."""

DEFAULT_PROTOCOL_VERSION = "2025-06-18"
"""Answered to ``initialize`` when the client names no protocol version."""

METHOD_NOT_FOUND = -32601


def request_meta(params: Mapping[str, Any]) -> Mapping[str, object] | None:
    """The ``_meta`` object of a request's params, if any."""
    raw = params.get("_meta")
    return cast("Mapping[str, object]", raw) if isinstance(raw, dict) else None


def is_modern(meta: Mapping[str, object] | None) -> bool:
    """Whether the request names the 2026-07-28 revision, so its results carry ``resultType``."""
    return meta is not None and meta.get(META_PROTOCOL) == MODERN_PROTOCOL


def declares_tasks(meta: Mapping[str, object] | None) -> bool:
    """Whether this request's client capabilities list the Tasks extension."""
    if meta is None:
        return False
    caps = meta.get(META_CLIENT_CAPABILITIES)
    if not isinstance(caps, dict):
        return False
    extensions = cast("dict[str, object]", caps).get("extensions")
    return isinstance(extensions, dict) and TASKS_EXTENSION in extensions


def discover_result(server_name: str, server_version: str) -> dict[str, Any]:
    """What ``server/discover`` answers a client that declared tasks (the P3-tested shape)."""
    return {
        "resultType": "complete",
        "supportedVersions": [MODERN_PROTOCOL],
        "capabilities": {"tools": {}, "extensions": {TASKS_EXTENSION: {}}},
        "_meta": {META_SERVER_INFO: {"name": server_name, "version": server_version}},
        "ttlMs": CACHE_TTL_MS,
        "cacheScope": "public",
    }


def result_response(rid: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def error_response(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


@dataclass(frozen=True, slots=True)
class HandshakeReply:
    """A handshake message was recognised; ``response`` is ``None`` for a notification."""

    response: dict[str, Any] | None


def handshake_reply(msg: Mapping[str, Any]) -> HandshakeReply | None:
    """The answer to a handshake message, or ``None`` when ``msg`` is anything else.

    Handled: ``notifications/initialized``, and requests (with an id) for ``initialize``,
    ``server/discover`` and ``ping``. Anything else, including a message without an id, is left
    to the caller.
    """
    method = msg.get("method")
    rid = msg.get("id")
    if method == "notifications/initialized":
        return HandshakeReply(None)
    if rid is None:
        return None
    params_raw = msg.get("params")
    params: dict[str, Any] = (
        cast("dict[str, Any]", params_raw) if isinstance(params_raw, dict) else {}
    )
    if method == "initialize":
        return HandshakeReply(_initialize(rid, params))
    meta = request_meta(params)
    if method == "server/discover":
        return HandshakeReply(_discover(rid, meta))
    if method == "ping":
        return HandshakeReply(
            result_response(rid, {"resultType": "complete"} if is_modern(meta) else {})
        )
    return None


def _initialize(rid: Any, params: Mapping[str, Any]) -> dict[str, Any]:
    from orchestra import __version__  # noqa: PLC0415 - looked up lazily, ~180 ms

    proto = params.get("protocolVersion")
    version = proto if isinstance(proto, str) and proto else DEFAULT_PROTOCOL_VERSION
    return result_response(
        rid,
        {
            "protocolVersion": version,
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "orchestra", "version": __version__},
        },
    )


def _discover(rid: Any, meta: Mapping[str, object] | None) -> dict[str, Any]:
    if not declares_tasks(meta):
        return error_response(rid, METHOD_NOT_FOUND, "Method not found: server/discover")
    from orchestra import __version__  # noqa: PLC0415 - looked up lazily, ~180 ms

    return result_response(rid, discover_result("orchestra", __version__))
