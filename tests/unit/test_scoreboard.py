"""T-052: a mission's progress checklist (scoreboard) in the state, the API and the MCP tool."""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from orchestra.client import KernelClient
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.reducers import KernelState, RejectCode, initial_state, reduce, replay
from orchestra.kernel.reducers.state import STATE_VERSION
from orchestra.kernel.store import EventStore, restore, write_snapshot
from orchestra.kernel.views import status_view
from orchestra.mcp.server import McpProxyServer
from orchestra.mcp.tools import TOOL_SPECS, TOOLS_BY_NAME, format_status_compact
from orchestra.schemas.api import (
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    PendingSummary,
    ScoreboardBody,
    SeatGrant,
    StatusView,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, EventType
from orchestra.schemas.payloads import (
    ScoreboardItemAdded,
    ScoreboardItemRemoved,
    ScoreboardItemUpdated,
)

from support import COMMANDER, TOKEN, USER, Run, as_draft, mission_spec

PORT = 51277
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
M = "M-0001"


def run_with_mission() -> Run:
    run = Run()
    run.mission()
    return run


def items(run: Run) -> list[tuple[str, str, bool, str | None]]:
    return [(i.id, i.title, i.done, i.note) for i in run.state.missions[M].scoreboard]


# ---------------------------------------------------------------------------- reducer


def test_add_update_check_and_remove() -> None:
    run = run_with_mission()
    run.do(ScoreboardItemAdded(item="s1", title="M0 skeleton", note="first"), actor=COMMANDER)
    run.do(ScoreboardItemAdded(item="s2", title="M1 kernel"), actor=USER)
    assert items(run) == [("s1", "M0 skeleton", False, "first"), ("s2", "M1 kernel", False, None)]
    run.do(ScoreboardItemUpdated(item="s1", title="M0 repo skeleton"), actor=COMMANDER)
    run.do(ScoreboardItemUpdated(item="s1", done=True), actor=COMMANDER)
    run.do(ScoreboardItemUpdated(item="s1", note=""), actor=COMMANDER)
    assert items(run)[0] == ("s1", "M0 repo skeleton", True, None)
    run.do(ScoreboardItemUpdated(item="s1", done=False), actor=COMMANDER)
    assert items(run)[0][2] is False
    run.do(ScoreboardItemRemoved(item="s1"), actor=COMMANDER)
    assert items(run) == [("s2", "M1 kernel", False, None)]


def test_a_removed_id_is_not_reused() -> None:
    run = run_with_mission()
    run.do(ScoreboardItemAdded(item="s1", title="a"), actor=COMMANDER)
    run.do(ScoreboardItemRemoved(item="s1"), actor=COMMANDER)
    error = run.reject(ScoreboardItemAdded(item="s1", title="b"), actor=COMMANDER)
    assert error.code is RejectCode.DUPLICATE
    run.do(ScoreboardItemAdded(item="s2", title="b"), actor=COMMANDER)
    assert [i[0] for i in items(run)] == ["s2"]


def test_the_limit_is_fifty_items() -> None:
    run = run_with_mission()
    for n in range(1, 51):
        run.do(ScoreboardItemAdded(item=f"s{n}", title=f"part {n}"), actor=COMMANDER)
    error = run.reject(ScoreboardItemAdded(item="s51", title="one too many"), actor=COMMANDER)
    assert "50" in error.reason
    run.do(ScoreboardItemRemoved(item="s7"), actor=COMMANDER)
    run.do(ScoreboardItemAdded(item="s51", title="fits again"), actor=COMMANDER)


def test_unknown_mission_item_and_finished_mission_are_rejected_with_a_hint() -> None:
    run = run_with_mission()
    error = run.reject(ScoreboardItemAdded(item="s1", title="x"), actor=COMMANDER, mission="M-0009")
    assert error.code is RejectCode.UNKNOWN_OBJECT
    error = run.reject(ScoreboardItemUpdated(item="s3", done=True), actor=COMMANDER)
    assert error.code is RejectCode.UNKNOWN_OBJECT and "s3" in error.reason
    error = run.reject(ScoreboardItemRemoved(item="s3"), actor=COMMANDER)
    assert error.code is RejectCode.UNKNOWN_OBJECT


def test_only_the_commander_or_the_user_may_change_it() -> None:
    run = run_with_mission()
    other = BrainActor(vendor=Vendor.AGY, session="conv-b")
    error = run.reject(ScoreboardItemAdded(item="s1", title="x"), actor=other)
    assert error.code is RejectCode.NOT_AUTHORIZED


def test_payload_limits_and_the_one_change_rule() -> None:
    with pytest.raises(ValueError, match="exactly one"):
        ScoreboardItemUpdated(item="s1", title="a", done=True)
    with pytest.raises(ValueError, match="exactly one"):
        ScoreboardItemUpdated(item="s1")
    with pytest.raises(ValueError):
        ScoreboardItemAdded(item="s1", title="")
    with pytest.raises(ValueError):
        ScoreboardItemAdded(item="s1", title="x" * 121)
    with pytest.raises(ValueError):
        ScoreboardItemAdded(item="s1", title="x", note="n" * 201)
    ScoreboardItemAdded(item="s1", title="x" * 120, note="n" * 200)


def test_replaying_the_same_events_twice_gives_the_same_state() -> None:
    run = run_with_mission()
    run.do(ScoreboardItemAdded(item="s1", title="a"), actor=COMMANDER)
    run.do(ScoreboardItemAdded(item="s2", title="b"), actor=COMMANDER)
    run.do(ScoreboardItemUpdated(item="s2", done=True), actor=COMMANDER)
    run.do(ScoreboardItemRemoved(item="s1"), actor=COMMANDER)
    first = replay(run.events)
    second = replay(run.events)
    assert first == second == run.state
    assert first.missions[M].scoreboard_counter == 2


def test_a_log_from_before_the_scoreboard_replays_with_an_empty_checklist() -> None:
    run = run_with_mission()  # only events that existed before T-052
    assert all(not e.type.value.startswith("scoreboard.") for e in run.events)
    state = replay(run.events)
    mission = state.missions[M]
    assert mission.scoreboard == () and mission.scoreboard_counter == 0
    view = status_view(state, None).missions[0]
    assert (
        view.scoreboard.total == 0 and view.scoreboard.done_count == 0 and not view.scoreboard.items
    )
    # the old shape of a mission (no checklist fields) still loads
    data = mission.model_dump(mode="json")
    data.pop("scoreboard")
    data.pop("scoreboard_counter")
    assert type(mission).model_validate(data) == mission


async def test_a_snapshot_of_state_version_19_is_replaced_by_a_replay(
    tmp_path: Path, clock: ManualClock
) -> None:
    run = run_with_mission()
    log = tmp_path / "log" / "events.jsonl"
    store = EventStore.open(log, clock=clock)
    try:
        for event in run.events:
            await store.append(as_draft(event))
        snapshot = tmp_path / "log" / "snapshot.json"
        write_snapshot(snapshot, seq=run.state.seq, state=run.state, state_version=19)
        restored = restore(
            store,
            snapshot,
            model=KernelState,
            state_version=STATE_VERSION,
            initial=initial_state(),
            reduce=reduce,
        )
    finally:
        await store.close()
    assert not restored.from_snapshot
    assert restored.state == run.state


def test_the_view_and_the_compact_status_show_the_checklist() -> None:
    run = run_with_mission()
    run.do(ScoreboardItemAdded(item="s1", title="M0", note="n"), actor=COMMANDER)
    run.do(ScoreboardItemAdded(item="s2", title="M1"), actor=COMMANDER)
    run.do(ScoreboardItemUpdated(item="s1", done=True), actor=COMMANDER)
    view = status_view(run.state, None)
    board = view.missions[0].scoreboard
    assert (board.done_count, board.total) == (1, 2)
    first = board.items[0]
    assert (first.id, first.title, first.done, first.note) == ("s1", "M0", True, "n")
    text = format_status_compact(view)
    assert "Scoreboard 1/2" in text and '[x] s1 "M0" - n' in text and '[ ] s2 "M1"' in text


def test_the_body_checks_each_op() -> None:
    ScoreboardBody(op="add", title="x")
    ScoreboardBody(op="update", item="s1", done=True)
    ScoreboardBody(op="remove", item="s1")
    for bad in (
        {"op": "add"},
        {"op": "add", "title": "x", "item": "s1"},
        {"op": "update", "item": "s1"},
        {"op": "update", "item": "s1", "title": "a", "done": True},
        {"op": "update", "title": "a"},
        {"op": "remove"},
        {"op": "remove", "item": "s1", "title": "a"},
        {"op": "add", "title": "x", "item": "bad"},
    ):
        with pytest.raises(ValueError):
            ScoreboardBody.model_validate(bad)


# ---------------------------------------------------------------------------- API and tool


def brain(vendor: str, session: str, token: str | None = None) -> dict[str, str]:
    headers = {HEADER_ENTRY: "mcp", HEADER_VENDOR: vendor, HEADER_SESSION: session}
    if token is not None:
        headers[HEADER_SEAT_TOKEN] = token
    return headers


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
    body: Any = mission_spec().model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    r = await client.post(f"/missions/{M}/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201
    assert (await client.post(f"/missions/{M}:activate")).status_code == 200
    r = await client.post(f"/missions/{M}/seat:claim", headers=brain("claude", "sess-a"))
    assert r.status_code == 200, r.text
    return SeatGrant.model_validate(r.json()).token


async def test_the_commander_edits_the_checklist_over_http(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    token = await start_mission(client)
    holder = brain("claude", "sess-a", token)
    url = f"/missions/{M}/scoreboard"
    r = await client.post(url, json={"op": "add", "title": "M0"}, headers=holder)
    assert r.status_code == 200 and r.json()["item"] == "s1"
    r = await client.post(url, json={"op": "add", "title": "M1", "note": "n"}, headers=holder)
    assert r.json()["item"] == "s2"
    r = await client.post(url, json={"op": "update", "item": "s1", "done": True}, headers=holder)
    assert r.status_code == 200 and r.json()["type"] == "scoreboard.item_updated"
    status = StatusView.model_validate((await client.get("/status")).json())
    board = status.missions[0].scoreboard
    assert (board.done_count, board.total) == (1, 2)
    r = await client.post(url, json={"op": "remove", "item": "s2"}, headers=holder)
    assert r.status_code == 200
    r = await client.post(url, json={"op": "remove", "item": "s2"}, headers=holder)
    assert r.status_code == 409 and r.json()  # unknown item, with reason and hint
    r = await client.post(url, json={"op": "add", "title": "x"}, headers=brain("agy", "conv-b"))
    assert r.status_code == 409
    r = await client.post(url, json={"op": "update", "item": "s1"}, headers=holder)
    assert r.status_code == 422
    r = await client.post("/missions/M-0099/scoreboard", json={"op": "add", "title": "x"})
    assert r.status_code == 404
    kinds = [e.type for e in kernel.events() if e.type.value.startswith("scoreboard.")]
    assert kinds == [
        EventType.SCOREBOARD_ITEM_ADDED,
        EventType.SCOREBOARD_ITEM_ADDED,
        EventType.SCOREBOARD_ITEM_UPDATED,
        EventType.SCOREBOARD_ITEM_REMOVED,
    ]


async def test_the_user_may_add_an_item_from_the_console(client: httpx.AsyncClient) -> None:
    await start_mission(client)
    r = await client.post(
        f"/missions/{M}/scoreboard",
        json={"op": "add", "title": "mine"},
        headers={HEADER_ENTRY: "console"},
    )
    assert r.status_code == 200 and r.json()["item"] == "s1"


def test_the_mcp_tool_covers_every_op_and_stays_small() -> None:
    spec = TOOLS_BY_NAME["scoreboard"]
    assert spec.input_schema["properties"]["op"]["enum"] == ["add", "update", "remove"]
    assert spec.input_schema["required"] == ["mission_id", "op"]
    total = len(
        json.dumps([s.to_mcp_tool() for s in TOOL_SPECS], ensure_ascii=False, separators=(",", ":"))
    )
    assert total <= 21_600  # T-071 raised the cap by 1 140 (brief item 3)


def test_every_op_of_the_tool_reaches_the_endpoint_with_its_fields() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/pending":
            return httpx.Response(
                200,
                json=PendingSummary(after=0, latest_seq=0, count=0, urgent=False).model_dump(
                    mode="json"
                ),
            )
        calls.append((request.url.path, json.loads(request.content)))
        return httpx.Response(
            200,
            json={"seq": 1, "id": encode_ulid(1), "type": "scoreboard.item_added", "item": "s1"},
        )

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    server = McpProxyServer(
        Vendor.CLAUDE, client=KernelClient(http, token=TOKEN), env={"CLAUDE_CODE_SESSION_ID": "s1"}
    )

    def call(args: dict[str, Any]) -> dict[str, Any]:
        resp = server.handle_message(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "scoreboard", "arguments": args},
            }
        )
        assert resp is not None
        return resp["result"]

    sent = [
        {"mission_id": M, "op": "add", "title": "M0", "note": "n"},
        {"mission_id": M, "op": "update", "item": "s1", "done": True},
        {"mission_id": M, "op": "remove", "item": "s1"},
    ]
    for args in sent:
        assert call(args).get("isError") is not True
    assert [path for path, _ in calls] == [f"/api/v1/missions/{M}/scoreboard"] * 3
    assert [{k: v for k, v in body.items() if v is not None} for _, body in calls] == [
        {"op": "add", "title": "M0", "note": "n"},
        {"op": "update", "item": "s1", "done": True},
        {"op": "remove", "item": "s1"},
    ]
    assert call({"mission_id": M, "op": "update", "item": "s1"}).get("isError") is True
    assert len(calls) == 3
