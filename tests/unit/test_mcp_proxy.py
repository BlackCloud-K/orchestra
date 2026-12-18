"""Unit tests for the ``orchestra mcp`` stdio proxy (MCP-01/04/07, AUT-01)."""

import io
import json
from typing import Any

import httpx
import pytest

from orchestra.client import KernelClient
from orchestra.mcp.server import McpProxyServer
from orchestra.mcp.tools import TOOL_SPECS
from orchestra.schemas.api import ApiError, PendingSummary, StatusView
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType

_ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
_CRED = "test-api-cred"


def _run_rpc(server: McpProxyServer, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw_in = ("\n".join(json.dumps(m) for m in messages) + "\n").encode("utf-8")
    inp = io.BytesIO(raw_in)
    out = io.BytesIO()
    server.serve_streams(inp, out)
    lines = [line for line in out.getvalue().decode("utf-8").splitlines() if line.strip()]
    return [json.loads(line) for line in lines]


def _ok_receipt(seq: int = 1, etype: EventType = EventType.MISSION_UPDATED) -> dict[str, Any]:
    return {"seq": seq, "id": _ULID, "type": etype.value}


def test_mcp_stdio_flow_session_tokens_pending_and_errors(
    capsys: pytest.CaptureFixture[str],
) -> None:
    recorded_requests: list[tuple[str, str, dict[str, str]]] = []
    pending_calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded_requests.append((request.method, request.url.path, dict(request.headers)))
        path = request.url.path
        if path == "/api/v1/missions/M-0001/seat:claim":
            return httpx.Response(
                200,
                json={
                    "receipt": _ok_receipt(1, EventType.SEAT_CLAIMED),
                    "token": "SECRET-TOKEN-99",
                },
            )
        if path == "/api/v1/tasks/T-0001:cancel":
            if request.headers.get("x-orchestra-seat-token") != "SECRET-TOKEN-99":
                err = ApiError(
                    code="seat_required",
                    reason="session does not hold seat",
                    hint="claim seat first",
                )
                return httpx.Response(409, json=err.model_dump(mode="json"))
            return httpx.Response(200, json=_ok_receipt(2, EventType.TASK_CANCELLED))
        if path == "/api/v1/pending":
            after = int(request.url.params.get("after", "0"))
            pending_calls.append(after)
            if after == 0:
                return httpx.Response(
                    200,
                    json=PendingSummary(
                        after=0,
                        latest_seq=5,
                        count=1,
                        urgent=False,
                        lines=("T-0001 verified",),
                    ).model_dump(mode="json"),
                )
            return httpx.Response(
                200,
                json=PendingSummary(
                    after=after,
                    latest_seq=after,
                    count=0,
                    urgent=False,
                    lines=(),
                ).model_dump(mode="json"),
            )
        return httpx.Response(200, json=StatusView(seq=5).model_dump(mode="json"))

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    client = KernelClient(http, token=_CRED)
    server = McpProxyServer(Vendor.CODEX, client=client)

    responses = _run_rpc(
        server,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "seat_claim",
                    "arguments": {"mission_id": "M-0001"},
                    "_meta": {"x-codex-turn-metadata": {"session_id": "codex-s1"}},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "task_cancel",
                    "arguments": {"task_id": "T-0001", "reason": "obsolete"},
                    "_meta": {"x-codex-turn-metadata": {"session_id": "codex-s1"}},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "task_cancel",
                    "arguments": {"task_id": "T-0001", "reason": "other session"},
                    "_meta": {"x-codex-turn-metadata": {"session_id": "codex-s2"}},
                },
            },
        ],
    )

    # No non-protocol output on stdout.
    captured = capsys.readouterr()
    assert captured.out == ""

    assert [r["id"] for r in responses] == [1, 2, 3, 4, 5, 6]
    assert responses[0]["result"]["capabilities"] == {"tools": {}}
    assert responses[1]["result"] == {}
    tool_names = {t["name"] for t in responses[2]["result"]["tools"]}
    assert "propose" in tool_names
    assert "quota_get" in tool_names

    # seat_claim result must never leak token, and must attach pending block.
    claim_content = responses[3]["result"]["content"]
    assert "SECRET-TOKEN-99" not in json.dumps(claim_content)
    assert len(claim_content) == 2
    assert claim_content[1]["text"].startswith("[orchestra pending]")
    assert "T-0001 verified" in claim_content[1]["text"]

    # codex-s1 task_cancel succeeds with token, no new pending -> 1 content block.
    assert responses[4]["result"].get("isError") is not True
    assert len(responses[4]["result"]["content"]) == 1

    # codex-s2 has no token -> kernel returns 409 -> isError: True without crash.
    assert responses[5]["result"]["isError"] is True
    assert "seat_required" in responses[5]["result"]["content"][0]["text"]

    # Check headers sent to kernel.
    cancel_reqs = [req for req in recorded_requests if req[1] == "/api/v1/tasks/T-0001:cancel"]
    assert cancel_reqs[0][2]["x-orchestra-session"] == "codex-s1"
    assert cancel_reqs[0][2]["x-orchestra-seat-token"] == "SECRET-TOKEN-99"
    assert cancel_reqs[1][2]["x-orchestra-session"] == "codex-s2"
    assert "x-orchestra-seat-token" not in cancel_reqs[1][2]
    assert pending_calls[0] == 0
    assert pending_calls[1] == 5


@pytest.mark.parametrize(
    ("harness", "env", "meta", "expected_session"),
    [
        (Vendor.CLAUDE, {"CLAUDE_CODE_SESSION_ID": "claude-abc"}, None, "claude-abc"),
        (
            Vendor.CODEX,
            {},
            {"x-codex-turn-metadata": {"session_id": "codex-xyz"}},
            "codex-xyz",
        ),
        (
            Vendor.AGY,
            {},
            {"antigravity.google/conversation_id": "agy-conv-42"},
            "agy-conv-42",
        ),
        (Vendor.CLAUDE, {}, None, None),
    ],
)
def test_harness_session_id_extraction(
    harness: Vendor,
    env: dict[str, str],
    meta: dict[str, Any] | None,
    expected_session: str | None,
) -> None:
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        if request.url.path == "/api/v1/pending":
            return httpx.Response(
                200,
                json=PendingSummary(after=0, latest_seq=0, count=0, urgent=False).model_dump(
                    mode="json"
                ),
            )
        return httpx.Response(200, json=StatusView(seq=0).model_dump(mode="json"))

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    server = McpProxyServer(harness, client=KernelClient(http, token=_CRED), env=env)
    params: dict[str, Any] = {"name": "mission_status", "arguments": {}}
    if meta is not None:
        params["_meta"] = meta
    _run_rpc(server, [{"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}])

    assert seen_headers[0]["x-orchestra-vendor"] == harness.value
    if expected_session is None:
        assert "x-orchestra-session" not in seen_headers[0]
    else:
        assert seen_headers[0]["x-orchestra-session"] == expected_session


def _mock_tool_endpoint(path: str) -> httpx.Response:
    task_detail: dict[str, Any] = {
        "summary": {
            "id": "T-0001",
            "mission": "M-0001",
            "branch": "B-01",
            "title": "Test",
            "kind": "explore",
            "status": "verified",
        },
        "spec": {
            "id": "T-0001",
            "mission": "M-0001",
            "branch": "B-01",
            "title": "Test",
            "kind": "explore",
            "size": "S",
            "objective": "Inspect",
        },
    }
    static_map: dict[str, tuple[int, dict[str, Any]]] = {
        "/api/v1/pending": (
            200,
            PendingSummary(after=0, latest_seq=0, count=0, urgent=False).model_dump(mode="json"),
        ),
        "/api/v1/status": (200, StatusView(seq=1).model_dump(mode="json")),
        "/api/v1/quota": (200, {"vendors": []}),
        "/api/v1/missions/M-0001/completion-preview": (200, {"mission": "M-0001"}),
        "/api/v1/missions/M-0001/proposals": (201, _ok_receipt()),
        "/api/v1/missions/M-0001/docs": (200, {"docs": []}),
        "/api/v1/missions/M-0001/seat:claim": (200, {"receipt": _ok_receipt(), "token": "tok"}),
        "/api/v1/tasks/T-0001": (200, task_detail),
        "/api/v1/tasks/T-0001/diff": (200, {"task": "T-0001", "patch": ""}),
        "/api/v1/tasks/T-0001/raw": (200, {"task": "T-0001", "attempt": 1, "lines": []}),
    }
    if path in static_map:
        status, payload = static_map[path]
        return httpx.Response(status, json=payload)
    if path.endswith(("/tasks:dispatch_batch", "/tasks:cancel_batch")):
        item = {"key": "T-0001", "ok": True, "receipt": _ok_receipt()}
        return httpx.Response(200, json={"items": [item]})
    if path.endswith(("/decisions", ":supersede")):
        return httpx.Response(
            201,
            json={"receipt": _ok_receipt(), "decision": {"id": "D-0001", "version": 1}},
        )
    if path.endswith(("/approvals", "/mission-proposals", "/repo-init")):
        return httpx.Response(201, json={"receipt": _ok_receipt(), "approval": "A-0001"})
    if path.endswith("/api/v1/tasks"):
        return httpx.Response(201, json={**_ok_receipt(), "task": "T-0001", "status": "ready"})
    extra = {"item": "s1"} if path.endswith("/scoreboard") else {}
    if path.endswith("/project/unattended"):
        extra = {"approval": "A-0001", "status": "active"}
    return httpx.Response(200, json={**_ok_receipt(), **extra})


def test_every_tool_maps_to_expected_http_endpoint() -> None:
    """Verify every tool in TOOL_SPECS calls its declared HTTP method and path."""
    calls: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, request.url.path, body))
        return _mock_tool_endpoint(request.url.path)

    sample_args: dict[str, dict[str, Any]] = {
        "mission_status": {},
        "mission_activate": {"mission_id": "M-0001"},
        "mission_completion_preview": {"mission_id": "M-0001"},
        "mission_complete": {
            "mission_id": "M-0001",
            "expected_impact": {"withdrawn_tasks": ["T-0002"], "closed_approvals": []},
        },
        "mission_reopen": {"mission_id": "M-0001"},
        "seat_claim": {"mission_id": "M-0001"},
        "seat_release": {"mission_id": "M-0001", "reason": "done"},
        "seat_transfer": {
            "mission_id": "M-0001",
            "to": {"entry": "codex", "harness": "codex", "session_key": "s2"},
            "question": "Transfer?",
            "answer": "Yes",
        },
        "task_dispatch": {
            "id": "T-0001",
            "mission": "M-0001",
            "branch": "B-01",
            "title": "Explore",
            "kind": "explore",
            "size": "S",
            "objective": "Read files",
        },
        "task_cancel": {"task_id": "T-0001", "reason": "stop"},
        "task_dispatch_batch": {
            "tasks": [
                {
                    "id": "T-0001",
                    "mission": "M-0001",
                    "branch": "B-01",
                    "title": "Explore",
                    "kind": "explore",
                    "size": "S",
                    "objective": "Read files",
                }
            ]
        },
        "task_cancel_batch": {"task_ids": ["T-0001"], "reason": "stop"},
        "task_answer": {"task_id": "T-0001", "answer": "yes"},
        "task_steer": {"task_id": "T-0001", "text": "focus on tests"},
        "task_retry": {"task_id": "T-0001", "reason": "retry"},
        "task_get": {"task_id": "T-0001", "detail": "summary"},
        "decision_record": {
            "mission_id": "M-0001",
            "level": "L1",
            "title": "D1",
            "rationale": "R",
            "resolution": "commander",
        },
        "decision_supersede": {
            "decision_id": "D-0001",
            "draft": {
                "level": "L1",
                "title": "D2",
                "rationale": "R2",
                "resolution": "commander",
            },
        },
        "approval_request": {"mission_id": "M-0001", "kind": "external_op", "question": "OK?"},
        "approval_record": {
            "approval_id": "A-0001",
            "approved": True,
            "question": "OK?",
            "answer": "Yes",
        },
        "review_request": {"task_id": "T-0001"},
        "integration_request": {"task_id": "T-0001"},
        "relay_to_holder": {"mission_id": "M-0001", "branch": "B-01", "text": "hi"},
        "plan_update": {"mission_id": "M-0001", "text": "# Plan"},
        "scoreboard": {"mission_id": "M-0001", "op": "add", "title": "M0 done"},
        "unattended": {"op": "end"},
        "knowledge_write": {"mission_id": "M-0001", "title": "Tip", "body": "Details"},
        "mission_doc": {"mission_id": "M-0001"},
        "task_deliver": {"task_id": "T-0001", "summary": "Edited README"},
        "quota_get": {},
        "mission_propose": {
            "title": "New mission",
            "mode": "collab",
            "goal": "Ship it",
            "success_criteria": ["Tests pass"],
            "budget": {"claude_weekly_pct": 10.0, "codex_weekly_pct": 10.0, "agy_weekly_pct": 5.0},
        },
        "repo_init_request": {"mission_id": "M-0001", "commit_message": "chore: init"},
        "propose": {"mission_id": "M-0001", "text": "Suggest splitting T-0001"},
        "project_settings": {"op": "set", "autonomy": "ask"},
    }
    assert set(sample_args) == {spec.name for spec in TOOL_SPECS}

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    server = McpProxyServer(
        Vendor.CLAUDE,
        client=KernelClient(http, token=_CRED),
        env={"CLAUDE_CODE_SESSION_ID": "s1"},
    )

    for spec in TOOL_SPECS:
        calls.clear()
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": spec.name, "arguments": sample_args[spec.name]},
            }
        )
        assert resp is not None
        assert resp["result"].get("isError") is not True, f"{spec.name} failed: {resp}"
        non_pending = [c for c in calls if c[1] != "/api/v1/pending"]
        assert len(non_pending) == 1
        expected_path = spec.path_template.format(
            mission_id="M-0001",
            task_id="T-0001",
            decision_id="D-0001",
            approval_id="A-0001",
            branch_id="B-01",
        )
        assert non_pending[0][0] == spec.http_method
        assert non_pending[0][1] == expected_path

    # Also test task_get drill-down levels: report, diff, log, attempt
    for detail, expected_path in [
        ("report", "/api/v1/tasks/T-0001"),
        ("diff", "/api/v1/tasks/T-0001/diff"),
        ("log", "/api/v1/tasks/T-0001/raw"),
        ("attempt", "/api/v1/tasks/T-0001"),
    ]:
        calls.clear()
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "task_get",
                    "arguments": {"task_id": "T-0001", "detail": detail},
                },
            }
        )
        assert resp is not None and resp["result"].get("isError") is not True
        non_pending = [c for c in calls if c[1] != "/api/v1/pending"]
        assert non_pending[0][:2] == ("GET", expected_path)


def test_mcp_kernel_not_running_returns_is_error() -> None:
    def failing_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    http = httpx.Client(
        base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(failing_handler)
    )
    server = McpProxyServer(
        Vendor.CLAUDE,
        client=KernelClient(http, token=_CRED),
        env={"CLAUDE_CODE_SESSION_ID": "s1"},
    )
    resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "mission_status", "arguments": {}},
        }
    )
    assert resp is not None
    assert resp["result"]["isError"] is True
    assert "orchestra serve" in resp["result"]["content"][0]["text"]
