"""T-137 (W7): unit tests for mcp/approval.py."""

import io
import json
from typing import Any

import httpx
import pytest

from orchestra.mcp.approval import (
    APPROVAL_TOOL_NAME,
    DEFAULT_DENY_MESSAGE,
    ApprovalMcpServer,
    PermissionPromptRequest,
    ask_via_http,
    claude_permission_decision,
    prompt_for_tool_permission,
)
from orchestra.schemas.console import ApprovalKind


def test_prompt_for_tool_permission_and_decision() -> None:
    cmd_prompt = prompt_for_tool_permission("Bash", {"command": "ls"}, tool_use_id="tu-1")
    assert cmd_prompt.kind is ApprovalKind.COMMAND
    assert claude_permission_decision(cmd_prompt, "allow", {"command": "ls"}) == {
        "behavior": "allow",
        "updatedInput": {"command": "ls"},
    }
    assert claude_permission_decision(cmd_prompt, "deny", {"command": "ls"}) == {
        "behavior": "deny",
        "message": DEFAULT_DENY_MESSAGE,
    }
    assert claude_permission_decision(cmd_prompt, "unknown", {"command": "ls"}) == {
        "behavior": "deny",
        "message": DEFAULT_DENY_MESSAGE,
    }

    assert prompt_for_tool_permission("Write", {"file_path": "a.txt"}).kind is ApprovalKind.FILE
    assert prompt_for_tool_permission("mcp__srv__tool", {}).kind is ApprovalKind.MCP
    assert prompt_for_tool_permission("WebSearch", {}).kind is ApprovalKind.OTHER


def test_approval_mcp_server_protocol_and_fail_closed() -> None:
    calls: list[PermissionPromptRequest] = []

    def ask(req: PermissionPromptRequest) -> dict[str, object]:
        calls.append(req)
        if req.tool_name == "Bash":
            return {"behavior": "allow", "updatedInput": req.input}
        if req.tool_name == "Crash":
            raise RuntimeError("boom")
        return {"behavior": "deny", "message": "no"}

    server = ApprovalMcpServer(ask)

    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    init = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        }
    )
    assert init is not None
    assert init["result"]["serverInfo"]["name"] == "orchestra-approval"

    listed = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed is not None
    tools = listed["result"]["tools"]
    assert [t["name"] for t in tools] == [APPROVAL_TOOL_NAME]

    allowed = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {
                "name": APPROVAL_TOOL_NAME,
                "arguments": {"tool_name": "Bash", "input": {"command": "pwd"}},
            },
        }
    )
    assert allowed is not None
    content = allowed["result"]["content"]
    assert len(content) == 1
    assert "[pending]" not in content[0]["text"]
    assert json.loads(content[0]["text"]) == {
        "behavior": "allow",
        "updatedInput": {"command": "pwd"},
    }

    crashed = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": APPROVAL_TOOL_NAME, "arguments": {"tool_name": "Crash"}},
        }
    )
    assert crashed is not None
    assert json.loads(crashed["result"]["content"][0]["text"]) == {
        "behavior": "deny",
        "message": DEFAULT_DENY_MESSAGE,
    }

    unknown = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "ask", "arguments": {}},
        }
    )
    assert unknown is not None
    assert unknown["result"]["isError"] is True


def test_approval_mcp_server_serve_streams() -> None:
    server = ApprovalMcpServer(lambda req: {"behavior": "deny", "message": "denied"})
    inp = io.BytesIO(
        b"not json\n"
        b"[1, 2]\n"
        + json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode("utf-8")
        + b"\n"
    )
    out = io.BytesIO()
    server.serve_streams(inp, out)
    lines = [json.loads(line) for line in out.getvalue().decode("utf-8").splitlines()]
    assert [line.get("error", {}).get("code") for line in lines[:2]] == [-32700, -32600]
    assert lines[2] == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_ask_via_http_allow_and_fail_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        return httpx.Response(200, json={"behavior": "allow", "updatedInput": {"x": 1}})

    real_client = httpx.Client

    def fake_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", fake_client)
    req = PermissionPromptRequest(tool_name="Bash", input={"command": "ls"})
    resp = ask_via_http("http://127.0.0.1:9999/approval", "secret-tok", req)
    assert resp == {"behavior": "allow", "updatedInput": {"x": 1}}
    assert seen_headers.get("authorization") == "Bearer secret-tok"

    def broken_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    def broken_client(*args: Any, **kwargs: Any) -> httpx.Client:
        kwargs["transport"] = httpx.MockTransport(broken_handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", broken_client)
    denied = ask_via_http("http://127.0.0.1:9999/approval", "secret-tok", req)
    assert denied == {"behavior": "deny", "message": DEFAULT_DENY_MESSAGE}
