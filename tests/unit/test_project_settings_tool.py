"""The ``project_settings`` tool and ``quota_get refresh`` (T-061): what the console does with the
autonomy level and the quota reserve, a brain can do when the user asks."""

import json
from typing import Any

import httpx

from orchestra.client import KernelClient
from orchestra.mcp.server import McpProxyServer
from orchestra.mcp.tools import TOOLS_BY_NAME
from orchestra.schemas.common import Vendor

_CRED = "test-api-cred"
_RECEIPT = {"seq": 3, "id": "01ARZ3NDEKTSV4RRFFQ69G5FAV", "type": "project.autonomy_set"}


_MODELS = {
    "vendors": [
        {
            "vendor": "codex",
            "models": [{"alias": "luna", "id": "gpt-6-luna", "tier": 1}],
            "ladder": ["luna/low", "sol/high"],
            "tiers": [{"tier": "low", "rung": "luna/low", "model": "gpt-6-luna"}],
        }
    ],
    "start_rungs": {"default": "middle"},
    "roles": {"execute": "codex/sol"},
}


def _server(calls: list[tuple[str, str, Any]]) -> McpProxyServer:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        calls.append((request.method, request.url.path, body))
        path = request.url.path
        if path.endswith("/project/autonomy") and request.method == "GET":
            return httpx.Response(200, json={"autonomy": "ask"})
        if path.endswith("/project/reserve") and request.method == "GET":
            return httpx.Response(200, json={"five_hour": 15.0, "weekly": 5.0, "is_default": False})
        if path.endswith("/project/models"):
            return httpx.Response(200, json=_MODELS)
        if path.endswith("/quota:refresh"):
            return httpx.Response(200, json={"vendors": []})
        if path.endswith("/pending"):
            return httpx.Response(
                200, json={"after": 0, "latest_seq": 0, "count": 0, "urgent": False, "lines": []}
            )
        return httpx.Response(200, json=_RECEIPT)

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    return McpProxyServer(
        Vendor.CLAUDE,
        client=KernelClient(http, token=_CRED, entry="mcp"),
        env={"CLAUDE_CODE_SESSION_ID": "s1"},
    )


def _call(server: McpProxyServer, name: str, args: dict[str, Any]) -> tuple[bool, str]:
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": args},
        }
    )
    assert resp is not None
    result = resp["result"]
    return result.get("isError") is True, result["content"][0]["text"]


def _writes(calls: list[tuple[str, str, Any]]) -> list[tuple[str, str, Any]]:
    return [c for c in calls if c[0] != "GET" and not c[1].endswith("/pending")]


def test_get_reads_the_autonomy_and_the_reserve() -> None:
    calls: list[tuple[str, str, Any]] = []
    failed, text = _call(_server(calls), "project_settings", {"op": "get"})
    assert not failed
    assert "autonomy=ask" in text and "five_hour=15%" in text and "weekly=5%" in text
    assert "set by the user" in text
    # T-069: which models each vendor may run and what a tier names
    assert "codex: luna=gpt-6-luna(tier 1)" in text and "low=luna/low (gpt-6-luna)" in text
    assert "execute=codex/sol" in text
    assert _writes(calls) == []


def test_set_changes_the_autonomy_and_the_reserve() -> None:
    calls: list[tuple[str, str, Any]] = []
    server = _server(calls)
    failed, text = _call(server, "project_settings", {"op": "set", "autonomy": "ask"})
    assert not failed and "autonomy set to ask" in text
    assert _writes(calls) == [("PUT", "/api/v1/project/autonomy", {"autonomy": "ask"})]
    calls.clear()
    failed, text = _call(server, "project_settings", {"op": "set", "five_hour": 20, "weekly": 12.5})
    assert not failed and "later" not in text and "from now on" in text
    assert _writes(calls) == [
        ("PUT", "/api/v1/project/reserve", {"five_hour": 20.0, "weekly": 12.5})
    ]


def test_a_reserve_needs_both_windows_and_set_needs_something() -> None:
    calls: list[tuple[str, str, Any]] = []
    server = _server(calls)
    failed, text = _call(server, "project_settings", {"op": "set", "weekly": 10})
    assert failed and "both" in text
    failed, _ = _call(server, "project_settings", {"op": "set"})
    assert failed
    assert _writes(calls) == []


def test_the_description_says_to_change_only_when_the_user_asks() -> None:
    assert "explicitly" in TOOLS_BY_NAME["project_settings"].description


def test_quota_get_can_refresh_now() -> None:
    calls: list[tuple[str, str, Any]] = []
    failed, _ = _call(_server(calls), "quota_get", {"refresh": True})
    assert not failed
    assert ("POST", "/api/v1/quota:refresh", None) in calls


def test_approval_record_passes_the_ticked_drafts_of_a_night_plan() -> None:
    calls: list[tuple[str, str, Any]] = []
    failed, _ = _call(
        _server(calls),
        "approval_record",
        {
            "approval_id": "A-0001",
            "approved": True,
            "question": "批准计划吗?",
            "answer": "批准, 但去掉第二个",
            "selected": [0, 2],
        },
    )
    assert not failed
    (_, path, body) = _writes(calls)[0]
    assert path.endswith("/approvals/A-0001:resolve") and body["selected"] == [0, 2]
    assert body["consent"]["channel"] == "native"
