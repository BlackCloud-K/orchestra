"""Optimistic concurrency of mission lifecycle commands, and the status view the console's task
and work-order columns read (T-044 parts 3, 4 and 6)."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import MissionStatus
from orchestra.kernel.views import task_summary
from orchestra.schemas.api import StatusView
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Actor, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BranchCreated,
    InterruptReason,
    MissionActivated,
    MissionCreated,
    Payload,
    TaskDispatched,
    TaskInterrupted,
    TaskQueued,
    TaskSubmitted,
    typed_draft,
)

from support import TOKEN, mission_spec, task_spec

PORT = 51242
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = {**AUTH, "X-Orchestra-Entry": "console"}


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=CONSOLE) as c:
        yield c


async def _mission(client: httpx.AsyncClient, mission: str = "M-0001") -> None:
    await client.post("/missions", json=mission_spec(mission).model_dump(mode="json"))
    await client.post(f"/missions/{mission}/branches", json={"id": "B-01", "title": "main"})


async def test_a_matching_expected_status_goes_through(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await _mission(client)
    ok = await client.post("/missions/M-0001:activate", json={"expected_status": "draft"})
    assert ok.status_code == 200, ok.text
    done = await client.post("/missions/M-0001:complete", json={"expected_status": "active"})
    assert done.status_code == 200
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED


async def test_a_stale_expected_status_is_refused_with_who_and_what(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await _mission(client)
    await client.post("/missions/M-0001:activate")
    # the user completes it at the CLI; another entry still thinks it is active
    await client.post("/missions/M-0001:complete", headers={"X-Orchestra-Entry": "cli"})
    seq_before = kernel.state.seq
    stale = await client.post("/missions/M-0001:complete", json={"expected_status": "active"})
    assert stale.status_code == 409
    body = stale.json()
    assert body["code"] == RejectCode.STALE_STATE.value
    assert "M-0001" in body["reason"] and "已完成" in body["reason"] and "进行中" in body["reason"]
    assert "user (cli)" in body["reason"]
    assert "最新状态" in body["hint"]
    # nothing changed except the rejection record
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED
    assert kernel.state.seq == seq_before + 1
    last = list(kernel.events(seq_before))[-1]
    assert last.type is EventType.COMMAND_REJECTED
    # and every lifecycle command checks
    for path in ("activate", "complete"):
        refused = await client.post(f"/missions/M-0001:{path}", json={"expected_status": "active"})
        assert refused.status_code == 409, path
        assert refused.json()["code"] == "stale_state"
    reopened = await client.post("/missions/M-0001:reopen", json={"expected_status": "active"})
    assert reopened.status_code == 409
    assert reopened.json()["code"] == "stale_state"


async def test_without_an_expected_status_nothing_is_checked(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await _mission(client)
    assert (await client.post("/missions/M-0001:activate")).status_code == 200
    assert (await client.post("/missions/M-0001:complete", json={})).status_code == 200
    assert (await client.post("/missions/M-0001:activate", json={})).status_code == 409  # illegal
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED


async def test_two_clicks_race_and_only_the_first_wins(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await _mission(client)
    await client.post("/missions/M-0001:activate")
    first = await client.post("/missions/M-0001:complete", json={"expected_status": "active"})
    second = await client.post("/missions/M-0001:complete", json={"expected_status": "active"})
    assert (first.status_code, second.status_code) == (200, 409)
    assert second.json()["code"] == "stale_state"
    completed = [e for e in kernel.events() if e.type is EventType.MISSION_COMPLETED]
    assert len(completed) == 1


async def test_status_scope_all_lists_every_missions_work_orders_with_their_details(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await _mission(client, "M-0001")
    await _mission(client, "M-0002")
    await client.post("/missions/M-0001:activate")
    await client.post("/missions/M-0002:activate")  # both run at once (T-049)
    for task, mission in (("T-0001", "M-0001"), ("T-0002", "M-0002")):
        spec = task_spec(task, mission=mission).model_dump(mode="json")
        spec["routing"] = {"pin_vendor": "claude", "min_tier": "mid", "max_tier": "high"}
        assert (await client.post("/tasks", json=spec)).status_code == 201, task
    one = StatusView.model_validate((await client.get("/status?mission=M-0001")).json())
    assert [t.id for t in one.tasks] == ["T-0001"]
    everything = StatusView.model_validate((await client.get("/status?scope=all")).json())
    assert [t.id for t in everything.tasks] == ["T-0001", "T-0002"]
    first = everything.tasks[0]
    assert (first.pin_vendor, first.min_tier, first.max_tier) == ("claude", "mid", "high")
    assert first.vendor is None and first.effort is None
    assert {m.id for m in everything.missions} == {"M-0001", "M-0002"}


async def test_dispatch_effort_and_reason_reach_the_summary(kernel: Kernel) -> None:
    user, system = UserActor(entry="cli"), KernelActor()

    async def emit(payload: Payload, actor: Actor, **scope: str) -> None:
        await kernel.emit(typed_draft(payload, actor=actor, **scope))

    scope = {"mission": "M-0001", "branch": "B-01"}
    await emit(MissionCreated(spec=mission_spec()), user, mission="M-0001")
    await emit(BranchCreated(title="b"), user, **scope)
    await emit(MissionActivated(), user, mission="M-0001")
    await emit(TaskSubmitted(spec=task_spec("T-0001")), user, **scope)
    await emit(TaskQueued(task="T-0001"), system, **scope)
    dispatched = TaskDispatched(
        task="T-0001", vendor=Vendor.CLAUDE, model="haiku", effort="medium", reason="cheap"
    )
    await emit(dispatched, system, **scope)
    summary = task_summary(kernel.state.tasks["T-0001"])
    assert (summary.vendor, summary.model, summary.effort) == (Vendor.CLAUDE, "haiku", "medium")
    assert summary.reason is None
    died = TaskInterrupted(task="T-0001", reason=InterruptReason.CRASHED, detail="the CLI died")
    await emit(died, system, **scope)
    assert task_summary(kernel.state.tasks["T-0001"]).reason == "the CLI died"
