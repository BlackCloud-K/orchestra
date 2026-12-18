"""T-079: Claude Code's permission-prompt tool, from the MCP server to the kernel's API."""

import asyncio
import io
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from orchestra.client import KernelClient
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.permissions import PermissionPolicy
from orchestra.kernel.tool_permissions import PermissionBroker
from orchestra.mcp.server import McpProxyServer
from orchestra.mcp.tools import PERMISSION_TOOL, TOOL_SPECS
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SESSION,
    HEADER_VENDOR,
    PermissionAskBody,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import BrainPermissionsConfig
from orchestra.schemas.events import KernelActor
from orchestra.schemas.payloads import BrainSessionStarted, ChatMember, typed_draft

from support import TOKEN

PORT = 51299
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BRAIN = {
    **AUTH,
    HEADER_ENTRY: "mcp",
    HEADER_VENDOR: "claude",
    HEADER_SESSION: "claude-1",
    HEADER_BRAIN_ENTRY: "chat",
}
CONSOLE = {**AUTH, HEADER_ENTRY: "console"}


def rpc(server: McpProxyServer, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = io.BytesIO()
    server.serve_streams(
        io.BytesIO(("\n".join(json.dumps(m) for m in messages) + "\n").encode("utf-8")), out
    )
    return [json.loads(line) for line in out.getvalue().decode("utf-8").splitlines() if line]


def test_only_a_hosted_chat_brain_is_offered_the_permission_tool() -> None:
    listing = [{"jsonrpc": "2.0", "id": 1, "method": "tools/list"}]
    plain = rpc(McpProxyServer(Vendor.CLAUDE), listing)[0]["result"]["tools"]
    hosted = rpc(McpProxyServer(Vendor.CLAUDE, brain_entry="chat"), listing)[0]["result"]["tools"]
    assert PERMISSION_TOOL.name not in {t["name"] for t in plain}
    assert [t["name"] for t in hosted][-1] == "permission_prompt"
    assert len(plain) == len(TOOL_SPECS) and len(hosted) == len(TOOL_SPECS) + 1
    call = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "permission_prompt", "arguments": {"tool_name": "Bash"}},
    }
    refused = rpc(McpProxyServer(Vendor.CLAUDE), [call])[0]["result"]
    assert refused["isError"] and "Unknown tool" in refused["content"][0]["text"]


def test_the_tool_hands_claude_code_exactly_the_json_it_expects() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/permissions/ask":
            seen.append(json.loads(request.content))
            if seen[-1]["tool_name"] == "Bash":
                return httpx.Response(
                    200, json={"behavior": "allow", "updated_input": seen[-1]["input"]}
                )
            return httpx.Response(200, json={"behavior": "deny", "message": "用户拒绝了这一步"})
        return httpx.Response(
            200,
            json={"after": 0, "latest_seq": 9, "count": 1, "urgent": False, "lines": ["x"]},
        )

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    client = KernelClient(http, token="t")  # noqa: S106 - a test token
    server = McpProxyServer(Vendor.CLAUDE, client=client, brain_entry="chat")

    def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "permission_prompt", "arguments": {"tool_name": name, **arguments}},
        }
        return rpc(server, [message])[0]["result"]

    allowed = call("Bash", {"input": {"command": "git push"}, "tool_use_id": "toolu_1"})
    assert "isError" not in allowed
    assert len(allowed["content"]) == 1  # no pending block beside the JSON Claude Code parses
    assert json.loads(allowed["content"][0]["text"]) == {
        "behavior": "allow",
        "updatedInput": {"command": "git push"},
    }
    assert seen[0] == {
        "tool_name": "Bash",
        "input": {"command": "git push"},
        "tool_use_id": "toolu_1",
    }
    denied = call("Edit", {})
    assert json.loads(denied["content"][0]["text"]) == {
        "behavior": "deny",
        "message": "用户拒绝了这一步",
    }


@pytest.fixture
async def api(
    tmp_path: Path, clock: ManualClock
) -> AsyncIterator[tuple[httpx.AsyncClient, Kernel]]:
    async with Kernel.open(tmp_path, clock=clock) as kernel:
        started = BrainSessionStarted(
            member=ChatMember.CLAUDE, session_id="claude-1", model="m", effort="e"
        )
        await kernel.emit(typed_draft(started, actor=KernelActor()))
        policy = PermissionPolicy(project=str(tmp_path), state_dir=str(tmp_path / "state"))
        broker = PermissionBroker(Commands(kernel), BrainPermissionsConfig(), policy)
        kernel.subscribe(broker.on_event)
        app = create_app(kernel, TOKEN, PORT, permissions=broker)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport, base_url=f"http://127.0.0.1:{PORT}/api/v1", headers=AUTH
        ) as client:
            yield client, kernel


async def test_the_endpoint_denies_what_the_rules_forbid_and_a_stranger(
    api: tuple[httpx.AsyncClient, Kernel],
) -> None:
    client, _kernel = api
    body = PermissionAskBody(tool_name="Bash", input={"command": "cat .orchestra/events.jsonl"})
    done = await client.post("/permissions/ask", json=body.model_dump(), headers=BRAIN)
    assert done.status_code == 200 and done.json()["behavior"] == "deny"
    assert "固定规则" in done.json()["message"]
    asked_by_user = await client.post("/permissions/ask", json=body.model_dump(), headers=CONSOLE)
    assert asked_by_user.json()["behavior"] == "deny"  # a user entry is not a brain session


async def test_the_endpoint_returns_when_the_user_answers_on_the_card(
    api: tuple[httpx.AsyncClient, Kernel],
) -> None:
    client, kernel = api
    body = PermissionAskBody(tool_name="Bash", input={"command": "git push origin x"})

    async def ask() -> httpx.Response:
        return await client.post("/permissions/ask", json=body.model_dump(), headers=BRAIN)

    task = asyncio.create_task(ask())
    for _ in range(300):
        if kernel.state.approvals:
            break
        await asyncio.sleep(0.01)
    (approval,) = kernel.state.approvals
    pending = (await client.get("/status", params={"scope": "all"}, headers=CONSOLE)).json()
    card = next(a for a in pending["pending_approvals"] if a["id"] == approval)
    assert card["kind"] == "tool_permission" and card["tool_permission"]["tool"] == "Bash"
    assert card["tool_permission"]["summary"] == "git push origin x"
    resolved = await client.post(
        f"/approvals/{approval}:resolve",
        json={"approved": True, "consent": {"channel": "console"}},
        headers=CONSOLE,
    )
    assert resolved.status_code == 200, resolved.text
    answer = await task
    assert answer.json() == {
        "behavior": "allow",
        "message": "",
        "updated_input": {"command": "git push origin x"},
    }


async def test_the_presence_switch_is_the_users_and_shows_in_the_status(
    api: tuple[httpx.AsyncClient, Kernel],
) -> None:
    client, kernel = api
    brain = await client.put("/project/presence", json={"away": True}, headers=BRAIN)
    assert brain.status_code >= 400 and not kernel.state.away
    done = await client.put("/project/presence", json={"away": True}, headers=CONSOLE)
    assert done.status_code == 200 and done.json()["type"] == "presence.set"
    status = (await client.get("/status", headers=CONSOLE)).json()
    assert status["presence"] == {"present": False, "away_reason": "我先离开", "away_switch": True}
    await client.put("/project/presence", json={"away": False}, headers=CONSOLE)
    status = (await client.get("/status", headers=CONSOLE)).json()
    assert status["presence"]["present"] is True
