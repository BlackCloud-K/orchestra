"""Mission proposal approvals (PRJ-02a): they start the mission next to the active ones (T-049)."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.chat import ChatCommands, ChatReporter
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import ApprovalStatus, MissionStatus
from orchestra.schemas.api import ApprovalCreated, StatusView
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor
from orchestra.schemas.mission import Budget, Commander, MissionProposalSpec, Mode
from orchestra.schemas.payloads import QuotaSnapshot, QuotaWindowReading, typed_draft

from support import TOKEN, mission_spec

PORT = 51234
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
MCP_HEADERS = {
    **AUTH,
    "X-Orchestra-Entry": "mcp",
    "X-Orchestra-Vendor": "claude",
    "X-Orchestra-Session": "sess-brain-1",
}
CONSOLE_HEADERS = {**AUTH, "X-Orchestra-Entry": "console"}


def _proposal(
    *,
    title: str = "Build feature X",
    claude_pct: float = 20.0,
) -> dict[str, Any]:
    return MissionProposalSpec(
        title=title,
        mode=Mode.COLLAB,
        commander=Commander(brain=Vendor.CLAUDE, model="opus"),
        goal="Implement feature X end to end",
        success_criteria=("All tests pass",),
        budget=Budget(claude_weekly_pct=claude_pct, codex_weekly_pct=10.0, agy_weekly_pct=5.0),
    ).model_dump(mode="json")


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    commands = Commands(kernel)
    chat = ChatCommands(commands)
    reporter = ChatReporter(chat)
    kernel.subscribe(reporter.on_event)
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


async def test_brain_proposes_and_console_approves_creates_and_activates(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE_HEADERS)
    r = await client.post("/mission-proposals", json=_proposal(), headers=MCP_HEADERS)
    assert r.status_code == 201, r.text
    created = ApprovalCreated.model_validate(r.json())
    assert created.approval == "A-0001"
    assert kernel.state.missions == {}

    status = StatusView.model_validate((await client.get("/status")).json())
    assert len(status.pending_approvals) == 1
    summary = status.pending_approvals[0]
    assert summary.kind == "mission_proposal"
    assert summary.mission is None
    assert summary.proposed_mission is not None
    assert summary.proposed_mission.title == "Build feature X"

    # A brain that did not propose it cannot record the user's answer (T-064: the proposer can)
    r_brain = await client.post(
        f"/approvals/{created.approval}:resolve",
        json={
            "approved": True,
            "consent": {"channel": "native", "question": summary.question, "answer": "yes"},
        },
        headers={**MCP_HEADERS, "X-Orchestra-Session": "sess-someone-else"},
    )
    assert r_brain.status_code == 409
    assert r_brain.json()["code"] == RejectCode.NOT_AUTHORIZED.value
    assert kernel.state.missions == {}

    # Console approval creates and activates M-0001 with B-01
    r_ok = await client.post(
        f"/approvals/{created.approval}:resolve",
        json={"approved": True, "consent": {"channel": "console", "question": summary.question}},
        headers=CONSOLE_HEADERS,
    )
    assert r_ok.status_code == 200, r_ok.text
    assert "M-0001" in kernel.state.missions
    m = kernel.state.missions["M-0001"]
    assert m.status is MissionStatus.ACTIVE
    assert "B-01" in m.branches
    assert kernel.state.approvals[created.approval].status is ApprovalStatus.APPROVED


async def test_rejection_records_system_report_in_chat(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE_HEADERS)
    r = await client.post(
        "/mission-proposals", json=_proposal(title="Risky plan"), headers=MCP_HEADERS
    )
    assert r.status_code == 201
    approval_id = r.json()["approval"]

    r_rej = await client.post(
        f"/approvals/{approval_id}:resolve",
        json={
            "approved": False,
            "consent": {"channel": "console", "answer": "预算太高, 先不做"},
        },
        headers=CONSOLE_HEADERS,
    )
    assert r_rej.status_code == 200
    assert kernel.state.missions == {}
    assert kernel.state.approvals[approval_id].status is ApprovalStatus.REJECTED

    chat_res = await client.get("/chat")
    assert chat_res.status_code == 200
    messages = chat_res.json()["messages"]
    assert any(
        m["kind"] == "report" and "预算太高, 先不做" in m["text"] and "Risky plan" in m["text"]
        for m in messages
    )


async def test_budget_warning_when_exceeding_available_weekly_quota(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await kernel.emit(
        typed_draft(
            QuotaSnapshot(
                vendor=Vendor.CLAUDE,
                windows=(QuotaWindowReading(name="weekly", used_percent=85.0),),
                estimated=False,
            ),
            actor=KernelActor(),
        )
    )
    r = await client.post(
        "/mission-proposals", json=_proposal(claude_pct=30.0), headers=MCP_HEADERS
    )
    assert r.status_code == 201
    status = StatusView.model_validate((await client.get("/status")).json())
    warnings = status.pending_approvals[0].budget_warnings
    assert len(warnings) == 1
    assert "claude" in warnings[0]
    assert "30%" in warnings[0]
    assert "15%" in warnings[0]


async def test_an_approved_proposal_runs_next_to_the_active_mission(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    # M-0001 is active; the second mission starts at once and the first one is not paused
    await client.post("/missions", json=mission_spec("M-0001").model_dump(mode="json"))
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001:activate")
    assert kernel.state.active_missions == ("M-0001",)
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE_HEADERS)

    r1 = await client.post(
        "/mission-proposals", json=_proposal(title="Second"), headers=MCP_HEADERS
    )
    a1 = r1.json()["approval"]
    r_ok = await client.post(
        f"/approvals/{a1}:resolve",
        json={"approved": True, "consent": {"channel": "console"}},  # no resolution_mode needed
        headers=CONSOLE_HEADERS,
    )
    assert r_ok.status_code == 200, r_ok.text
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE
    assert kernel.state.missions["M-0002"].status is MissionStatus.ACTIVE
    assert kernel.state.active_missions == ("M-0001", "M-0002")
    assert not any(e.type is EventType.MISSION_PAUSED for e in kernel.events())
    # created active: there was never a draft (one event creates and starts it)
    created = [e for e in kernel.events() if e.type is EventType.MISSION_CREATED]
    assert created[-1].payload["active"] is True


@pytest.mark.parametrize("mode", ["draft", "pause_and_activate"])
async def test_the_legacy_resolution_modes_are_refused_with_the_reason(
    kernel: Kernel, client: httpx.AsyncClient, mode: str
) -> None:
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE_HEADERS)
    a1 = (await client.post("/mission-proposals", json=_proposal(), headers=MCP_HEADERS)).json()[
        "approval"
    ]
    refused = await client.post(
        f"/approvals/{a1}:resolve",
        json={"approved": True, "consent": {"channel": "console"}, "resolution_mode": mode},
        headers=CONSOLE_HEADERS,
    )
    assert refused.status_code == 409
    body = refused.json()
    assert body["code"] == RejectCode.INVALID_PAYLOAD.value
    assert mode in body["reason"]
    assert "activate" in body["hint"]
    assert kernel.state.missions == {}
    assert kernel.state.approvals[a1].status is ApprovalStatus.PENDING  # still waiting
