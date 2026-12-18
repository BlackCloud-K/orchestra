"""Minimal stdio MCP server exposing only ``permission_prompt`` for Console V2 Claude members.

Unlike :mod:`orchestra.mcp.server` and :mod:`orchestra.mcp.personal`, this server exposes no
commander tools, no ``ask`` tools, and never appends ``[pending]`` blocks (Claude Code parses the
entire ``permission_prompt`` text payload as JSON). Every error fails closed with ``deny``.
"""

import json
import logging
import sys
from collections.abc import Callable, Mapping
from typing import Any, BinaryIO, cast

import httpx
from pydantic import Field, ValidationError

from orchestra import __version__
from orchestra.schemas.common import FrozenModel
from orchestra.schemas.console import ApprovalKind, ApprovalOption, ApprovalPrompt

logger = logging.getLogger(__name__)

APPROVAL_TOOL_NAME = "permission_prompt"
DEFAULT_DENY_MESSAGE = "Refused by Orchestra Console approval."
_DEFAULT_PROTOCOL_VERSION = "2025-06-18"
_DEFAULT_HTTP_TIMEOUT_SECONDS = 1860.0

_COMMAND_TOOLS = frozenset({"Bash", "PowerShell", "Shell"})
_FILE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit", "Read"})

APPROVAL_TOOL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tool_name": {"type": "string", "description": "Name of the tool requesting permission."},
        "input": {"type": "object", "description": "Tool input arguments."},
        "tool_use_id": {"type": "string", "description": "Optional tool_use id."},
    },
    "required": ["tool_name"],
}

APPROVAL_TOOL_SPEC: dict[str, Any] = {
    "name": APPROVAL_TOOL_NAME,
    "description": "Ask Orchestra Console whether the requested tool call is permitted.",
    "inputSchema": APPROVAL_TOOL_SCHEMA,
}


class PermissionPromptRequest(FrozenModel):
    """Validated arguments of Claude Code's ``permission_prompt`` MCP tool call."""

    tool_name: str = Field(min_length=1)
    input: dict[str, Any] = Field(default_factory=dict)
    tool_use_id: str | None = None


ApprovalCallback = Callable[[PermissionPromptRequest], Mapping[str, object]]


def prompt_for_tool_permission(
    tool_name: str,
    tool_input: Mapping[str, object],
    *,
    tool_use_id: str | None = None,
) -> ApprovalPrompt:
    """Convert a Claude Code tool permission request into a Console :class:`ApprovalPrompt`."""
    if tool_name in _COMMAND_TOOLS:
        kind = ApprovalKind.COMMAND
    elif tool_name in _FILE_TOOLS:
        kind = ApprovalKind.FILE
    elif tool_name.startswith("mcp__"):
        kind = ApprovalKind.MCP
    else:
        kind = ApprovalKind.OTHER

    detail_payload: dict[str, object] = {"tool_name": tool_name, "input": dict(tool_input)}
    if tool_use_id is not None:
        detail_payload["tool_use_id"] = tool_use_id

    return ApprovalPrompt(
        kind=kind,
        title=f"Allow {tool_name}",
        detail=json.dumps(detail_payload, ensure_ascii=False, indent=2),
        options=(
            ApprovalOption(id="allow", label="Allow", allow=True),
            ApprovalOption(id="deny", label="Deny", allow=False),
        ),
    )


def claude_permission_decision(
    prompt: ApprovalPrompt,
    option_id: str,
    tool_input: Mapping[str, object],
    *,
    deny_message: str = DEFAULT_DENY_MESSAGE,
) -> dict[str, object]:
    """Map the chosen ``option_id`` onto Claude Code's ``permission_prompt`` JSON response."""
    option = next((opt for opt in prompt.options if opt.id == option_id), None)
    if option is not None and option.allow:
        return {"behavior": "allow", "updatedInput": dict(tool_input)}
    return {"behavior": "deny", "message": deny_message}


class ApprovalMcpServer:
    """JSON-RPC 2.0 stdio MCP server offering only ``permission_prompt``."""

    def __init__(self, ask: ApprovalCallback) -> None:
        self._ask = ask

    def serve_streams(self, inp: BinaryIO, out: BinaryIO) -> None:
        """Read newline-delimited JSON-RPC from ``inp`` and write responses to ``out``."""
        for raw in inp:
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                self._write_line(out, _error_response(None, -32700, f"Parse error: {exc}"))
                continue
            if not isinstance(msg, dict):
                self._write_line(
                    out,
                    _error_response(None, -32600, "Invalid Request: expected JSON object"),
                )
                continue
            resp = self.handle_message(cast("dict[str, Any]", msg))
            if resp is not None:
                self._write_line(out, resp)

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Dispatch one JSON-RPC 2.0 message; returns ``None`` for notifications."""
        method = msg.get("method")
        rid = msg.get("id")
        params_raw = msg.get("params")
        params: dict[str, Any] = (
            cast("dict[str, Any]", params_raw) if isinstance(params_raw, dict) else {}
        )

        if method == "notifications/initialized" or rid is None:
            return None

        if method == "initialize":
            proto = params.get("protocolVersion")
            version = proto if isinstance(proto, str) and proto else _DEFAULT_PROTOCOL_VERSION
            return _result_response(
                rid,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "orchestra-approval", "version": __version__},
                },
            )
        if method == "ping":
            return _result_response(rid, {})
        if method == "tools/list":
            return _result_response(rid, {"tools": [APPROVAL_TOOL_SPEC]})
        if method == "tools/call":
            return _result_response(rid, self._handle_tool_call(params))
        return _error_response(rid, -32601, f"Method not found: {method}")

    def _handle_tool_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if name != APPROVAL_TOOL_NAME:
            return _tool_error(f"Unknown tool: '{name}'.")

        args_raw = params.get("arguments")
        if not isinstance(args_raw, dict):
            return _tool_error("Invalid tool call: 'arguments' must be an object.")
        try:
            req = PermissionPromptRequest.model_validate(args_raw)
        except ValidationError as exc:
            return _tool_error(f"Invalid arguments for '{APPROVAL_TOOL_NAME}': {exc}")

        try:
            decision = dict(self._ask(req))
        except Exception:
            logger.exception("approval callback failed; denying tool call")
            decision = {"behavior": "deny", "message": DEFAULT_DENY_MESSAGE}

        return {"content": [{"type": "text", "text": json.dumps(decision, ensure_ascii=False)}]}

    @staticmethod
    def _write_line(out: BinaryIO, payload: dict[str, Any]) -> None:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        out.write(data)
        out.flush()


def ask_via_http(
    endpoint_url: str,
    token: str,
    request: PermissionPromptRequest,
    *,
    timeout_seconds: float = _DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> dict[str, object]:
    """Forward a ``permission_prompt`` request to a local host callback endpoint; deny on error."""
    try:
        with httpx.Client(timeout=timeout_seconds) as client:
            resp = client.post(
                endpoint_url,
                json=request.model_dump(mode="json"),
                headers={"Authorization": f"Bearer {token}"},
            )
        resp.raise_for_status()
        payload = resp.json()
        if isinstance(payload, dict):
            typed = cast("dict[str, object]", payload)
            if typed.get("behavior") in ("allow", "deny"):
                return typed
    except Exception:
        logger.warning("approval HTTP bridge failed; denying tool call", exc_info=True)
    return {"behavior": "deny", "message": DEFAULT_DENY_MESSAGE}


def serve_approval_stdio(
    endpoint_url: str,
    token: str,
    *,
    timeout_seconds: float = _DEFAULT_HTTP_TIMEOUT_SECONDS,
) -> None:
    """Run the approval-only MCP stdio server forwarding to ``endpoint_url``."""
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    server = ApprovalMcpServer(
        lambda req: ask_via_http(endpoint_url, token, req, timeout_seconds=timeout_seconds)
    )
    server.serve_streams(sys.stdin.buffer, sys.stdout.buffer)


def _result_response(rid: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _error_response(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}
