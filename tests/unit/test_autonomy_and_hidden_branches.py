"""Autonomy levels (auto/ask), hidden branches, and commander tools/prompts (T-048)."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli.main import app as cli_app
from orchestra.client import KernelClient
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import ApprovalStatus, MissionStatus, TaskStatus
from orchestra.mcp.tools import TOOLS_BY_NAME, format_status_compact
from orchestra.schemas.api import (
    ApprovalCreated,
    CompletionReceipt,
    MissionProposalResponse,
    Receipt,
    StatusView,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.mission import Budget, Commander, MissionProposalSpec, Mode
from orchestra.schemas.payloads import (
    AutonomyLevel,
    ProjectAutonomySet,
    QuotaSnapshot,
    QuotaWindowReading,
    typed_draft,
)

from support import TOKEN, mission_spec, task_spec

PORT = 51299
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE_HEADERS = {**AUTH, "X-Orchestra-Entry": "console"}
BRAIN_1 = {
    **AUTH,
    "X-Orchestra-Entry": "mcp",
    "X-Orchestra-Vendor": "claude",
    "X-Orchestra-Session": "sess-commander-1",
}
BRAIN_2 = {
    **AUTH,
    "X-Orchestra-Entry": "mcp",
    "X-Orchestra-Vendor": "agy",
    "X-Orchestra-Session": "sess-other-2",
}


def _proposal(title: str = "Build feature X", claude_pct: float = 20.0) -> dict[str, Any]:
    return MissionProposalSpec(
        title=title,
        mode=Mode.COLLAB,
        commander=Commander(brain=Vendor.CLAUDE, model="opus"),
        goal="Implement feature X",
        success_criteria=("All tests pass",),
        budget=Budget(claude_weekly_pct=claude_pct, codex_weekly_pct=10.0, agy_weekly_pct=5.0),
    ).model_dump(mode="json")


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


async def test_autonomy_defaults_to_auto_user_only_and_replays(
    kernel: Kernel, client: httpx.AsyncClient, tmp_path: Path, clock: ManualClock
) -> None:
    assert kernel.state.autonomy is AutonomyLevel.AUTO
    r_get = await client.get("/project/autonomy")
    assert r_get.status_code == 200
    assert r_get.json() == {"autonomy": "auto"}

    status = StatusView.model_validate((await client.get("/status")).json())
    assert status.autonomy is AutonomyLevel.AUTO
    assert "autonomy=auto" in format_status_compact(status)

    # A brain session may switch it (T-061: at the user's explicit request; the tool says so)
    r_brain = await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=BRAIN_1)
    assert r_brain.status_code == 200
    assert kernel.state.autonomy is AutonomyLevel.ASK
    assert (
        await client.put("/project/autonomy", json={"autonomy": "auto"}, headers=BRAIN_1)
    ).status_code == 200

    # User can switch to ask and back
    r_user = await client.put(
        "/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE_HEADERS
    )
    assert r_user.status_code == 200
    assert kernel.state.autonomy is AutonomyLevel.ASK
    assert r_user.json()["type"] == EventType.PROJECT_AUTONOMY_SET.value


async def test_autonomy_replay_from_log(tmp_path: Path, clock: ManualClock) -> None:
    log_dir = tmp_path / "proj"
    async with Kernel.open(log_dir, clock=clock) as k1:
        assert k1.state.autonomy is AutonomyLevel.AUTO
        await k1.emit(
            typed_draft(
                ProjectAutonomySet(autonomy=AutonomyLevel.ASK),
                actor=UserActor(entry="console"),
            )
        )
        assert k1.state.autonomy is AutonomyLevel.ASK

    async with Kernel.open(log_dir, clock=clock) as k2:
        assert k2.state.autonomy is AutonomyLevel.ASK


async def test_auto_mode_mission_propose_creates_activates_and_grants_seat(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    r = await client.post("/mission-proposals", json=_proposal(), headers=BRAIN_1)
    assert r.status_code == 201, r.text
    res = MissionProposalResponse.model_validate(r.json())
    assert res.approval is None
    assert res.mission == "M-0001"
    assert res.activated is True
    assert res.seat_held is True
    assert res.seat_token is not None

    m = kernel.state.missions["M-0001"]
    assert m.status is MissionStatus.ACTIVE
    assert "B-01" in m.branches
    assert m.seat is not None
    assert m.seat.holder.session_key == "sess-commander-1"


async def test_auto_mode_propose_falls_back_to_approval_on_a_budget_warning(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    # Budget warning forces approval even in auto mode
    await kernel.emit(
        typed_draft(
            QuotaSnapshot(
                vendor=Vendor.CLAUDE,
                windows=(QuotaWindowReading(name="weekly", used_percent=90.0),),
                estimated=False,
            ),
            actor=KernelActor(),
        )
    )
    r_warn = await client.post(
        "/mission-proposals", json=_proposal(claude_pct=30.0), headers=BRAIN_1
    )
    assert r_warn.status_code == 201
    assert ApprovalCreated.model_validate(r_warn.json()).approval == "A-0001"

    # A mission that is already active no longer forces an approval (T-049): the proposal is
    # created at once, next to it
    await client.post("/missions", json=mission_spec("M-0001").model_dump(mode="json"))
    await client.post("/missions/M-0001:activate", headers=CONSOLE_HEADERS)
    r_active = await client.post(
        "/mission-proposals", json=_proposal(claude_pct=1.0), headers=BRAIN_1
    )
    assert r_active.status_code == 201
    res = MissionProposalResponse.model_validate(r_active.json())
    assert (res.mission, res.activated, res.seat_held) == ("M-0002", True, True)
    assert kernel.state.active_missions == ("M-0001", "M-0002")


async def test_mission_lifecycle_tools_in_auto_and_ask_modes(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    # Create & activate M-0001 with BRAIN_1 as commander
    res = MissionProposalResponse.model_validate(
        (await client.post("/mission-proposals", json=_proposal(), headers=BRAIN_1)).json()
    )
    assert res.seat_token is not None
    cmd_headers = {**BRAIN_1, "X-Orchestra-Seat-Token": res.seat_token}
    nothing: dict[str, Any] = {"expected_impact": {"withdrawn_tasks": [], "closed_approvals": []}}

    # Only the commander activates (and only legacy paused or draft missions)
    r_other = await client.post(
        "/missions/M-0001:activate", json={"expected_status": "active"}, headers=BRAIN_2
    )
    assert r_other.status_code == 409
    assert r_other.json()["code"] == RejectCode.NOT_AUTHORIZED.value

    # A brain has to say what completing does: without expected_impact it is refused, and the
    # refusal lists the impact
    r_blind = await client.post("/missions/M-0001:complete", json={}, headers=cmd_headers)
    assert r_blind.status_code == 409
    assert r_blind.json()["code"] == RejectCode.STALE_STATE.value
    assert "expected_impact" in r_blind.json()["reason"]
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE

    # Stale expected_status is rejected
    r_stale = await client.post(
        "/missions/M-0001:complete",
        json={"expected_status": "completed", **nothing},
        headers=cmd_headers,
    )
    assert r_stale.status_code == 409
    assert r_stale.json()["code"] == RejectCode.STALE_STATE.value

    # In auto mode, the commander completes directly, and reopening makes it active again
    r_done = await client.post(
        "/missions/M-0001:complete",
        json={"expected_status": "active", **nothing},
        headers=cmd_headers,
    )
    assert r_done.status_code == 200, r_done.text
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED
    r_reopen = await client.post(
        "/missions/M-0001:reopen", json={"expected_status": "completed"}, headers=BRAIN_1
    )
    assert r_reopen.status_code == 200, r_reopen.text
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE  # never paused

    # A brain that is not the commander gets an approval card instead of a refusal
    granted = await client.post("/missions/M-0001/seat:claim", headers=BRAIN_1)
    cmd_headers = {**BRAIN_1, "X-Orchestra-Seat-Token": granted.json()["token"]}
    r_other_done = await client.post("/missions/M-0001:complete", json=nothing, headers=BRAIN_2)
    assert r_other_done.status_code == 202, r_other_done.text
    card = ApprovalCreated.model_validate(r_other_done.json()).approval
    assert kernel.state.approvals[card].mission_lifecycle is not None
    await client.post(
        f"/approvals/{card}:resolve",
        json={"approved": False, "consent": {"channel": "console"}},
        headers=CONSOLE_HEADERS,
    )
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE

    # Switch to ask mode: the commander's completion creates an approval too (202)
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE_HEADERS)
    r_comp_ask = await client.post(
        "/missions/M-0001:complete",
        json={"expected_status": "active", **nothing},
        headers=cmd_headers,
    )
    assert r_comp_ask.status_code == 202
    created = ApprovalCreated.model_validate(r_comp_ask.json())
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE

    # User approves in console -> mission completes
    r_resolve = await client.post(
        f"/approvals/{created.approval}:resolve",
        json={"approved": True, "consent": {"channel": "console"}},
        headers=CONSOLE_HEADERS,
    )
    assert r_resolve.status_code == 200, r_resolve.text
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED
    assert kernel.state.approvals[created.approval].status is ApprovalStatus.APPROVED

    # Reopen in ask mode -> approval -> user approves -> active again
    r_reopen_ask = await client.post(
        "/missions/M-0001:reopen",
        json={"expected_status": "completed"},
        headers=cmd_headers,
    )
    assert r_reopen_ask.status_code == 202
    reopen_approval = ApprovalCreated.model_validate(r_reopen_ask.json()).approval
    await client.post(
        f"/approvals/{reopen_approval}:resolve",
        json={"approved": True, "consent": {"channel": "console"}},
        headers=CONSOLE_HEADERS,
    )
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE


def test_hidden_branches_and_commander_tool_descriptions() -> None:
    for removed in ("branch_create", "branch_complete", "branch_reopen", "branch_handover"):
        assert removed not in TOOLS_BY_NAME
    for added in (
        "mission_activate",
        "mission_completion_preview",
        "mission_complete",
        "mission_reopen",
    ):
        assert added in TOOLS_BY_NAME
    assert "mission_pause" not in TOOLS_BY_NAME  # there is no pausing a mission (T-049)

    dispatch_desc = TOOLS_BY_NAME["task_dispatch"].description
    batch_desc = TOOLS_BY_NAME["task_dispatch_batch"].description
    assert "pin_vendor" in dispatch_desc
    assert "max_tier" in dispatch_desc
    assert "pin_vendor" in batch_desc
    assert "max_tier" in batch_desc


def test_console_autonomy_selector_and_no_branch_in_usage_panel() -> None:
    static = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
    html = (static / "index.html").read_text(encoding="utf-8")
    app_js = (static / "js" / "app.js").read_text(encoding="utf-8")
    usage_panel = (static / "js" / "usage_panel.js").read_text(encoding="utf-8")

    assert 'id="autonomy-select"' in html
    assert '<option value="auto">自主</option>' in html
    assert '<option value="ask">询问</option>' in html
    assert "autonomy-select" in app_js
    assert "api.setAutonomy" in app_js
    assert "project.autonomy_set" in app_js
    assert "t.branch" not in usage_panel


def test_client_and_cli_autonomy() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.method == "GET":
            return httpx.Response(200, json={"autonomy": "auto"})
        receipt = Receipt(seq=1, id=encode_ulid(1700000000001), type=EventType.PROJECT_AUTONOMY_SET)
        return httpx.Response(200, content=receipt.model_dump_json())

    http = httpx.Client(base_url=f"http://127.0.0.1:{PORT}", transport=httpx.MockTransport(handler))
    with KernelClient(http, token=TOKEN, owns_client=True) as sync_client:
        assert sync_client.get_autonomy().autonomy is AutonomyLevel.AUTO
        assert sync_client.set_autonomy("ask").type is EventType.PROJECT_AUTONOMY_SET

    assert calls == [("GET", "/api/v1/project/autonomy"), ("PUT", "/api/v1/project/autonomy")]

    runner = CliRunner()
    res = runner.invoke(cli_app, ["autonomy", "--help"])
    assert res.exit_code == 0
    assert "auto" in res.output and "ask" in res.output


async def test_a_commander_completing_through_the_tool_withdraws_open_orders(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    """The T-048 lifecycle path uses the T-047 impact rule: open orders are withdrawn."""
    res = MissionProposalResponse.model_validate(
        (await client.post("/mission-proposals", json=_proposal(), headers=BRAIN_1)).json()
    )
    assert res.seat_token is not None
    cmd_headers = {**BRAIN_1, "X-Orchestra-Seat-Token": res.seat_token}
    order = task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"})
    submitted = await client.post("/tasks", json=order, headers=cmd_headers)
    assert submitted.status_code == 201, submitted.text
    done = await client.post(
        "/missions/M-0001:complete",
        json={
            "expected_status": "active",
            "expected_impact": {"withdrawn_tasks": ["T-0001"], "closed_approvals": []},
        },
        headers=cmd_headers,
    )
    assert done.status_code == 200, done.text
    receipt = CompletionReceipt.model_validate(done.json())
    assert list(receipt.withdrawn_tasks) == ["T-0001"]
    assert kernel.state.tasks["T-0001"].status is TaskStatus.CANCELLED
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED
