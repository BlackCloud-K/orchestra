"""``GET /api/v1/usage``: the project's own consumption by range, mission and branch (QTA-09)."""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import KernelActor
from orchestra.schemas.payloads import BrainTurnUsage, ChatMember, TaskCostAttributed, typed_draft
from orchestra.schemas.usage import SegmentKind, UsageView, WindowSource

from support import TOKEN, mission_spec, task_spec

PORT = 51243
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}", "X-Orchestra-Entry": "console"}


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


async def _setup(client: httpx.AsyncClient) -> None:
    await client.post("/missions", json=mission_spec("M-0001").model_dump(mode="json"))
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001:activate")
    await client.post("/tasks", json=task_spec("T-0001").model_dump(mode="json"))


async def _usage(client: httpx.AsyncClient, query: str) -> UsageView:
    resp = await client.get(f"/usage?{query}")
    assert resp.status_code == 200, resp.text
    return UsageView.model_validate(resp.json())


async def test_task_and_chat_tokens_are_split_by_segment_and_range(
    kernel: Kernel, client: httpx.AsyncClient, clock: ManualClock
) -> None:
    await _setup(client)
    system = KernelActor()
    old = clock.now() - timedelta(days=5)
    cost = TaskCostAttributed(
        task="T-0001", vendor=Vendor.CODEX, input_tokens=1000, output_tokens=200, at=old
    )
    await kernel.emit(typed_draft(cost, actor=system, mission="M-0001", branch="B-01"))
    recent = TaskCostAttributed(
        task="T-0001", vendor=Vendor.CODEX, input_tokens=500, output_tokens=100, at=clock.now()
    )
    await kernel.emit(typed_draft(recent, actor=system, mission="M-0001", branch="B-01"))
    turn = BrainTurnUsage(
        member=ChatMember.CLAUDE, input_tokens=300, output_tokens=50, at=clock.now(), missions=()
    )
    await kernel.emit(typed_draft(turn, actor=system))

    everything = await _usage(client, "range=all")
    codex = next(v for v in everything.vendors if v.vendor is Vendor.CODEX)
    assert codex.total_tokens == 1000 + 200 + 500 + 100
    assert codex.window_source is WindowSource.ALL
    assert [s.kind for s in codex.segments] == [SegmentKind.MISSION]

    day = await _usage(client, "range=1d")
    codex = next(v for v in day.vendors if v.vendor is Vendor.CODEX)
    assert codex.total_tokens == 600
    claude = next(v for v in day.vendors if v.vendor is Vendor.CLAUDE)
    assert [s.kind for s in claude.segments] == [SegmentKind.CHAT]
    assert claude.total_tokens == 350
    assert claude.total_quota_pct is None  # no quota readings: "not counted", never invented

    week = await _usage(client, "range=week")
    codex = next(v for v in week.vendors if v.vendor is Vendor.CODEX)
    assert codex.window_source is WindowSource.LAST_7_DAYS
    assert codex.total_tokens == 1800


async def test_a_selected_mission_is_cut_by_branch_with_its_top_work_orders(
    kernel: Kernel, client: httpx.AsyncClient, clock: ManualClock
) -> None:
    await _setup(client)
    cost = TaskCostAttributed(
        task="T-0001", vendor=Vendor.CODEX, input_tokens=40, output_tokens=2, at=clock.now()
    )
    await kernel.emit(typed_draft(cost, actor=KernelActor(), mission="M-0001", branch="B-01"))
    view = await _usage(client, "mission=M-0001&range=all")
    codex = next(v for v in view.vendors if v.vendor is Vendor.CODEX)
    assert [(s.kind, s.key) for s in codex.segments] == [(SegmentKind.TASK, "T-0001")]
    assert [(t.task, t.tokens) for t in codex.top_tasks] == [("T-0001", 42)]


async def test_an_unknown_mission_or_range_is_refused(client: httpx.AsyncClient) -> None:
    assert (await client.get("/usage?mission=M-9999")).status_code == 404
    assert (await client.get("/usage?range=year")).status_code == 422


async def test_naming_calls_are_a_segment_of_their_own_and_old_logs_read_as_chat(
    kernel: Kernel, client: httpx.AsyncClient, clock: ManualClock
) -> None:
    system = KernelActor()
    chat = BrainTurnUsage(
        member=ChatMember.GEMINI, input_tokens=300, output_tokens=50, at=clock.now()
    )
    naming = BrainTurnUsage(
        member=ChatMember.CLAUDE,
        input_tokens=90_000,
        output_tokens=900,
        at=clock.now(),
        purpose="title",
    )
    await kernel.emit(typed_draft(chat, actor=system))
    await kernel.emit(typed_draft(naming, actor=system))
    view = await _usage(client, "range=all")
    by_vendor = {v.vendor: v for v in view.vendors}
    claude, agy = by_vendor[Vendor.CLAUDE], by_vendor[Vendor.AGY]
    assert [(s.kind, s.label, s.tokens) for s in claude.segments] == [
        (SegmentKind.TITLE, "起名", 90_900)
    ]
    assert [(s.kind, s.tokens) for s in agy.segments] == [(SegmentKind.CHAT, 350)]
    # an event written before the field existed has no purpose and counts as chat
    old = BrainTurnUsage.model_validate(
        {"member": "claude", "thread": "thread-1", "round": 1, "input_tokens": 5}
    )
    assert old.purpose == "chat"
