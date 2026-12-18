"""JSON-RPC 2.0 stdio server for ``orchestra mcp`` (architecture.md 3.16)."""

import json
import logging
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, BinaryIO, cast

from pydantic import BaseModel, ValidationError

from orchestra import __version__
from orchestra.cli.guard import mcp_refusal
from orchestra.client import KernelApiError, KernelClient, KernelNotRunningError
from orchestra.mcp.session import SessionStore, extract_session_id
from orchestra.mcp.tools import (
    PERMISSION_TOOL,
    PERMISSION_TOOL_NAME,
    TOOL_SPECS,
    TOOLS_BY_NAME,
    format_pending_block,
)
from orchestra.schemas.api import CHAT_BRAIN_ENTRY
from orchestra.schemas.common import Vendor

logger = logging.getLogger(__name__)

_DEFAULT_PROTOCOL_VERSION = "2025-06-18"


class McpProxyServer:
    """Stateless-protocol MCP proxy with per-session seat tokens and pending cursors."""

    def __init__(
        self,
        harness: Vendor,
        *,
        config_dir: Path | None = None,
        client: KernelClient | None = None,
        env: Mapping[str, str] | None = None,
        brain_entry: str | None = None,
    ) -> None:
        self._harness = harness
        self._brain_entry = brain_entry
        self._config_dir = config_dir
        self._injected_client = client
        self._cached_client: KernelClient | None = None
        self._env = env if env is not None else os.environ
        self._sessions = SessionStore()

    @property
    def _hosted(self) -> bool:
        """A chat brain the kernel hosts: it also gets the permission-prompt tool (T-079)."""
        return self._brain_entry == CHAT_BRAIN_ENTRY

    def close(self) -> None:
        if self._cached_client is not None:
            self._cached_client.close()
            self._cached_client = None

    def serve_streams(self, inp: BinaryIO, out: BinaryIO) -> None:
        """Read newline-delimited JSON-RPC from ``inp`` and write responses to ``out``."""
        try:
            for raw in inp:
                line = raw.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError as exc:
                    self._write_line(
                        out,
                        _error_response(None, -32700, f"Parse error: {exc}"),
                    )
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
        finally:
            self.close()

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
            result: dict[str, Any] = {
                "protocolVersion": version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "orchestra", "version": __version__},
            }
            return _result_response(rid, result)
        if method == "ping":
            return _result_response(rid, {})
        if method == "tools/list":
            specs = (*TOOL_SPECS, PERMISSION_TOOL) if self._hosted else TOOL_SPECS
            return _result_response(rid, {"tools": [spec.to_mcp_tool() for spec in specs]})
        if method == "tools/call":
            refused = self._refuse_delegated(params)
            return _result_response(rid, refused or self._handle_tool_call(params))
        return _error_response(rid, -32601, f"Method not found: {method}")

    def _refuse_delegated(self, params: dict[str, Any]) -> dict[str, Any] | None:
        """T-088: in a delegate (``ORCHESTRA_DELEGATED=1``) dispatch tools start no new work."""
        name = params.get("name")
        refusal = mcp_refusal(name, self._env) if isinstance(name, str) else None
        return None if refusal is None else _tool_error(refusal)

    def _handle_tool_call(self, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _tool_error("Invalid tool call: 'name' must be a non-empty string.")
        spec = TOOLS_BY_NAME.get(name)
        if spec is None and name == PERMISSION_TOOL_NAME and self._hosted:
            spec = PERMISSION_TOOL
        if spec is None:
            return _tool_error(f"Unknown tool: '{name}'.")

        args_raw = params.get("arguments")
        if args_raw is None:
            args: dict[str, Any] = {}
        elif isinstance(args_raw, dict):
            args = cast("dict[str, Any]", args_raw)
        else:
            return _tool_error("Invalid tool call: 'arguments' must be an object.")

        meta_raw = params.get("_meta")
        meta: Mapping[str, object] | None = (
            cast("Mapping[str, object]", meta_raw) if isinstance(meta_raw, Mapping) else None
        )
        unknown = _unknown_arguments(spec.input_schema, args)
        if unknown:
            allowed = ", ".join(sorted(spec.input_schema.get("properties", {}))) or "none"
            return _tool_error(
                f"Invalid arguments for '{name}': unknown {', '.join(unknown)}. "
                f"It takes: {allowed}. Call it again with those names only."
            )

        session_id = extract_session_id(self._harness, meta=meta, env=self._env)

        try:
            base_client = self._get_client()
        except KernelNotRunningError as exc:
            return _tool_error(f"Kernel not running: {exc.reason}\nHint: {exc.hint}")

        return self._execute_tool(spec, name, args, base_client, session_id)

    def _execute_tool(
        self,
        spec: Any,
        name: str,
        args: dict[str, Any],
        base_client: KernelClient,
        session_id: str | None,
    ) -> dict[str, Any]:
        brain_client = base_client.for_brain(
            vendor=self._harness,
            session_id=session_id,
            seat_token=self._sessions.get_token(session_id),
            brain_entry=self._brain_entry,
        )
        try:
            result = spec.handler(brain_client, args, self._sessions, session_id)
        except KernelNotRunningError as exc:
            self._invalidate_cached_client()
            return _tool_error(f"Kernel not running: {exc.reason}\nHint: {exc.hint}")
        except KernelApiError as exc:
            content = [
                {
                    "type": "text",
                    "text": (
                        f"Error ({exc.error.code}): {exc.error.reason}\nHint: {exc.error.hint}"
                    ),
                }
            ]
            self._append_pending(content, base_client, session_id)
            return {"content": content, "isError": True}
        except (ValidationError, ValueError, TypeError) as exc:
            return _tool_error(f"Invalid arguments for '{name}': {exc}")

        if isinstance(result, str):
            text = result
        elif isinstance(result, BaseModel):
            text = result.model_dump_json(indent=2)
        else:
            text = json.dumps(result, indent=2, ensure_ascii=False)
        content = [{"type": "text", "text": text}]
        if name != PERMISSION_TOOL_NAME:  # Claude Code parses the whole answer as JSON
            self._append_pending(content, base_client, session_id)
        return {"content": content}

    def _append_pending(
        self,
        content: list[dict[str, str]],
        base_client: KernelClient,
        session_id: str | None,
    ) -> None:
        after = self._sessions.get_cursor(session_id)
        pending_client = base_client.for_brain(
            vendor=self._harness,
            session_id=session_id,
            seat_token=self._sessions.get_token(session_id),
            brain_entry=self._brain_entry,
        )
        try:
            pending = pending_client.get_pending(after=after)
        except (KernelNotRunningError, KernelApiError) as exc:
            logger.debug("pending fetch skipped: %s", exc.reason)
            return
        self._sessions.advance_cursor(session_id, pending.latest_seq)
        block = format_pending_block(pending)
        if block is not None:
            content.append({"type": "text", "text": block})

    def _get_client(self) -> KernelClient:
        if self._injected_client is not None:
            return self._injected_client
        if self._cached_client is None:
            self._cached_client = KernelClient.from_config_dir(self._config_dir, entry="mcp")
        return self._cached_client

    def _invalidate_cached_client(self) -> None:
        if self._cached_client is not None:
            self._cached_client.close()
            self._cached_client = None

    @staticmethod
    def _write_line(out: BinaryIO, payload: dict[str, Any]) -> None:
        data = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        out.write(data)
        out.flush()


def _result_response(rid: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _error_response(rid: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


def serve_stdio(
    harness: Vendor, *, config_dir: Path | None = None, brain_entry: str | None = None
) -> None:
    """Run the MCP stdio proxy until EOF, logging only to stderr.

    ``brain_entry="chat"``: the session is a brain the kernel hosts for the group chat."""
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    server = McpProxyServer(harness, config_dir=config_dir, brain_entry=brain_entry)
    server.serve_streams(sys.stdin.buffer, sys.stdout.buffer)


def _unknown_arguments(schema: Mapping[str, Any], args: Mapping[str, Any]) -> list[str]:
    """Argument names a closed schema (``additionalProperties: false``) does not declare.

    Models sometimes guess a parameter name; silently dropping it would run the call without
    what was asked for (a review pinned to one vendor ran on another), so it is refused instead.
    """
    if schema.get("additionalProperties", True) is not False:
        return []
    declared = schema.get("properties", {})
    return sorted(name for name in args if name not in declared)
