"""Batch work-order tools (T-045, part 1): several dispatches or cancels in one call, one event
each, per-item results, and a failing item never stops or undoes the others."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli.main import app as cli_app
from orchestra.client import KernelClient
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.mcp.server import McpProxyServer
from orchestra.mcp.tools import TOOLS_BY_NAME, format_batch_result
from orchestra.schemas.api import (
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    BatchItemResult,
    BatchResult,
    Receipt,
    SeatGrant,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType

from support import TOKEN, mission_spec, task_spec

PORT = 51235
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
M = "M-0001"
SESSION = "sess-batch"


def brain(token: str | None = None) -> dict[str, str]:
    headers = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: SESSION}
    if token is not None:
        headers[HEADER_SEAT_TOKEN] = token
    return headers


def dump(model: Any) -> dict[str, Any]:
    return model.model_dump(mode="json")


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


async def start_mission(client: httpx.AsyncClient) -> str:
    assert (await client.post("/missions", json=dump(mission_spec()))).status_code == 201
    r = await client.post(f"/missions/{M}/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201
    assert (await client.post(f"/missions/{M}:activate")).status_code == 200
    r = await client.post(f"/missions/{M}/seat:claim", headers=brain())
    assert r.status_code == 200, r.text
    return SeatGrant.model_validate(r.json()).token


def types_of(kernel: Kernel) -> list[EventType]:
    return [e.type for e in kernel.events()]


async def test_ten_dispatches_in_one_call_are_ten_events_and_one_bad_item_does_not_stop_the_rest(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    specs = [dump(task_spec(f"T-{i:04d}")) for i in range(1, 11)]
    specs[4]["inputs"] = {"upstream": ["T-9999"]}  # a task that does not exist: refused
    before = kernel.state.seq
    r = await client.post("/tasks:dispatch_batch", json={"tasks": specs}, headers=brain(token))
    assert r.status_code == 200, r.text
    result = BatchResult.model_validate(r.json())
    assert [i.key for i in result.items] == [f"T-{n:04d}" for n in range(1, 11)]
    assert result.succeeded == 9 and result.failed == 1
    bad = result.items[4]
    assert not bad.ok and bad.error is not None and "T-9999" in bad.error.reason
    new = [e for e in kernel.events() if e.seq > before]
    submitted = [e for e in new if e.type is EventType.TASK_SUBMITTED]
    assert [cast("dict[str, Any]", e.payload["spec"])["id"] for e in submitted] == [
        f"T-{n:04d}" for n in range(1, 11) if n != 5
    ]
    assert len({e.seq for e in submitted}) == 9
    for item in result.items:
        if item.ok:
            assert item.receipt is not None and item.receipt.type is EventType.TASK_SUBMITTED
    assert "T-0005" not in kernel.state.tasks and "T-0006" in kernel.state.tasks


async def test_an_invalid_spec_is_reported_with_its_position_and_the_rest_run(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    good = dump(task_spec("T-0001"))
    r = await client.post(
        "/tasks:dispatch_batch",
        json={"tasks": [{"title": "no id, no mission"}, good]},
        headers=brain(token),
    )
    result = BatchResult.model_validate(r.json())
    assert result.items[0].key == "#1" and not result.items[0].ok
    assert result.items[0].error is not None
    assert result.items[0].error.code == "invalid_request"
    assert result.items[1].ok
    assert "T-0001" in kernel.state.tasks


async def test_a_later_item_may_depend_on_an_earlier_one(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    specs = [dump(task_spec("T-0001")), dump(task_spec("T-0002", upstream=("T-0001",)))]
    r = await client.post("/tasks:dispatch_batch", json={"tasks": specs}, headers=brain(token))
    assert BatchResult.model_validate(r.json()).succeeded == 2
    assert {"T-0001", "T-0002"} <= set(kernel.state.tasks)


async def test_without_the_seat_every_item_fails_with_one_logged_refusal(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await start_mission(client)
    specs = [dump(task_spec(f"T-{i:04d}")) for i in range(1, 4)]
    r = await client.post("/tasks:dispatch_batch", json={"tasks": specs}, headers=brain("wrong"))
    result = BatchResult.model_validate(r.json())
    assert result.failed == 3
    assert all(i.error is not None and i.error.code == "not_authorized" for i in result.items)
    rejected = [e for e in kernel.events() if e.type is EventType.COMMAND_REJECTED]
    assert len(rejected) == 1  # the same refusal is not written once per item
    assert not kernel.state.tasks


async def test_ten_cancels_in_one_call_are_ten_events_and_a_missing_task_is_reported(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    specs = [dump(task_spec(f"T-{i:04d}")) for i in range(1, 11)]
    r = await client.post("/tasks:dispatch_batch", json={"tasks": specs}, headers=brain(token))
    assert BatchResult.model_validate(r.json()).succeeded == 10
    before = kernel.state.seq
    ids = [f"T-{i:04d}" for i in range(1, 11)]
    ids.insert(3, "T-4242")
    r = await client.post(
        "/tasks:cancel_batch",
        json={"task_ids": ids, "reason": "plan changed"},
        headers=brain(token),
    )
    result = BatchResult.model_validate(r.json())
    assert result.succeeded == 10 and result.failed == 1
    assert result.items[3].key == "T-4242" and result.items[3].error is not None
    assert result.items[3].error.code == "not_found"
    cancelled = [
        e for e in kernel.events() if e.seq > before and e.type is EventType.TASK_CANCELLED
    ]
    assert len(cancelled) == 10
    assert all(kernel.state.tasks[t].status.value == "cancelled" for t in ids if t != "T-4242")


async def test_cancelling_a_task_already_cancelled_is_a_per_item_failure(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    for n in (1, 2):
        r = await client.post("/tasks", json=dump(task_spec(f"T-000{n}")), headers=brain(token))
        assert r.status_code == 201
    r = await client.post("/tasks/T-0001:cancel", json={"reason": "first"}, headers=brain(token))
    assert r.status_code == 200
    r = await client.post(
        "/tasks:cancel_batch",
        json={"task_ids": ["T-0001", "T-0002"], "reason": "again"},
        headers=brain(token),
    )
    result = BatchResult.model_validate(r.json())
    assert [i.ok for i in result.items] == [False, True]
    assert kernel.state.tasks["T-0002"].status.value == "cancelled"


def test_the_batch_tools_say_to_submit_many_orders_at_once() -> None:
    assert "ONE call" in TOOLS_BY_NAME["task_dispatch_batch"].description
    assert "ALL ids in this one call" in TOOLS_BY_NAME["task_cancel_batch"].description
    assert "task_dispatch_batch" in TOOLS_BY_NAME["task_dispatch"].description
    assert "task_cancel_batch" in TOOLS_BY_NAME["task_cancel"].description


def test_format_batch_result_lists_successes_and_reasons() -> None:
    from orchestra.schemas.api import ApiError  # noqa: PLC0415

    ok = BatchItemResult(
        key="T-0001",
        ok=True,
        receipt=Receipt(seq=7, id="01ARZ3NDEKTSV4RRFFQ69G5FAV", type=EventType.TASK_SUBMITTED),
    )
    bad = BatchItemResult(
        key="T-0002", ok=False, error=ApiError(code="conflict", reason="no branch", hint="add it")
    )
    text = format_batch_result(BatchResult(items=(ok, bad)), "task_dispatch_batch")
    assert text.splitlines()[0] == "task_dispatch_batch: 1 ok, 1 failed"
    assert "T-0001 ok (seq 7, task.submitted)" in text
    assert "T-0002 FAILED (conflict): no branch Hint: add it" in text


def _mock_client(calls: list[httpx.Request]) -> KernelClient:
    receipt = {"seq": 3, "id": "01ARZ3NDEKTSV4RRFFQ69G5FAV", "type": "task.submitted"}

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.method == "GET":  # the pending piggyback
            empty: dict[str, Any] = {
                "after": 0,
                "latest_seq": 0,
                "count": 0,
                "urgent": False,
                "lines": [],
            }
            return httpx.Response(200, json=empty)
        body = json.loads(request.content)
        keys = [t.get("id") for t in body["tasks"]] if "tasks" in body else body["task_ids"]
        items = [{"key": k, "ok": True, "receipt": receipt} for k in keys]
        return httpx.Response(200, json={"items": items})

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    return KernelClient(http, token="test-token")  # noqa: S106


def test_the_mcp_proxy_sends_one_request_for_the_whole_batch() -> None:
    calls: list[httpx.Request] = []
    server = McpProxyServer(Vendor.CLAUDE, client=_mock_client(calls), env={})
    specs = [{"id": f"T-{i:04d}"} for i in range(1, 4)]
    out = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "task_dispatch_batch", "arguments": {"tasks": specs}},
        }
    )
    assert out is not None
    text = out["result"]["content"][0]["text"]
    assert text.startswith("task_dispatch_batch: 3 ok, 0 failed")
    posts = [c for c in calls if c.method == "POST"]
    assert len(posts) == 1 and posts[0].url.path.endswith("/tasks:dispatch_batch")
    out = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "task_cancel_batch",
                "arguments": {"task_ids": ["T-0001", "T-0002"], "reason": "x"},
            },
        }
    )
    assert out is not None and "2 ok, 0 failed" in out["result"]["content"][0]["text"]


def test_the_mcp_proxy_rejects_a_batch_that_is_not_a_list() -> None:
    server = McpProxyServer(Vendor.CLAUDE, client=_mock_client([]), env={})
    cases: list[tuple[str, dict[str, Any]]] = [
        ("task_dispatch_batch", {"tasks": []}),
        ("task_dispatch_batch", {"tasks": ["T-0001"]}),
        ("task_cancel_batch", {"task_ids": [], "reason": "x"}),
    ]
    for name, args in cases:
        out = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": name, "arguments": args},
            }
        )
        assert out is not None and out["result"]["isError"] is True


def test_cli_batch_commands_print_per_item_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[httpx.Request] = []
    mock = _mock_client(calls)

    def fake_open(*_args: object, **_kwargs: object) -> KernelClient:
        return mock

    monkeypatch.setattr("orchestra.cli.common.open_client", fake_open)
    spec_file = tmp_path / "specs.json"
    spec_file.write_text(json.dumps([{"id": "T-0001"}, {"id": "T-0002"}]), encoding="utf-8")
    runner = CliRunner()
    res = runner.invoke(cli_app, ["task", "dispatch-batch", str(spec_file)])
    assert res.exit_code == 0, res.output
    assert "成功 2 张, 失败 0 张" in res.output
    res = runner.invoke(
        cli_app, ["task", "cancel-batch", "T-0001", "T-0002", "--reason", "plan changed"]
    )
    assert res.exit_code == 0, res.output
    assert "取消: 成功 2 张" in res.output
    bad = tmp_path / "bad.json"
    bad.write_text('{"id": "T-1"}', encoding="utf-8")
    res = runner.invoke(cli_app, ["task", "dispatch-batch", str(bad)])
    assert res.exit_code == 1 and "数组" in res.output
