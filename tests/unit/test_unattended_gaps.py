"""T-059: during an active unattended run every source of an approval is put off until morning,
and a budget change is recorded in the morning report instead of asking the user."""

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from effects_support import load_policy, runnable
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.identity import session_identity
from orchestra.kernel.morning_report import morning_report
from orchestra.kernel.reducers import replay
from orchestra.kernel.reducers.state import Deferral
from orchestra.schemas.api import (
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    MissionProposalResponse,
    SeatGrant,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, EventType
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    ConsentChannel,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UserConsent,
)
from unattended_support import advance_plan, draft

from support import COMMANDER, KERNEL, TOKEN, USER, Run, mission_spec

PORT = 51281
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE_HEADERS = {HEADER_ENTRY: "console"}
COMMANDER_HEADERS = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "sess-a"}
OTHER_HEADERS = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "agy", HEADER_SESSION: "sess-b"}
URL = "/project/unattended"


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


@pytest.fixture
def settle(kernel: Kernel, tmp_path: Path) -> Callable[[], Awaitable[int]]:
    """What the effect runner does after an approval: start the run, submit the drafts."""
    configs = load_policy(tmp_path / "cfg")

    async def run() -> int:
        return await advance_plan(kernel, configs)

    return run


async def run_started(
    client: httpx.AsyncClient, clock: ManualClock, settle: Callable[[], Awaitable[int]]
) -> dict[str, str]:
    """M-0001 (with a metric, a plan whose one draft becomes T-0001) and an empty M-0002; the
    run is active. The returned headers are those of the commander of M-0001."""
    body: Any = mission_spec(metrics=("acc",)).model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001:activate")
    body = mission_spec("M-0002").model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    await client.post("/missions/M-0002:activate")
    r = await client.post("/missions/M-0001/seat:claim", headers=COMMANDER_HEADERS)
    holder = {**COMMANDER_HEADERS, HEADER_SEAT_TOKEN: SeatGrant.model_validate(r.json()).token}
    plan = {"op": "plan", "tasks": [draft("planned")], "ends_in_minutes": 360}
    r = await client.post(URL, json=plan, headers=COMMANDER_HEADERS)
    assert r.status_code == 200, r.text
    yes = {"approved": True, "consent": {"channel": "console"}}
    r = await client.post(
        f"/approvals/{r.json()['approval']}:resolve", json=yes, headers=CONSOLE_HEADERS
    )
    assert r.status_code == 200, r.text
    assert await settle() == 2
    return holder


def put_off(kernel: Kernel) -> tuple[Deferral, ...]:
    run = kernel.state.unattended
    assert run is not None
    return run.deferred


def assert_deferred(
    r: httpx.Response, kernel: Kernel, before: set[str], subject: str, count: int
) -> None:
    assert r.status_code == 202, r.text
    assert r.json()["deferred"] is True and "approval" not in r.json()
    assert r.json()["receipt"]["type"] == "unattended.deferred"
    assert set(kernel.state.approvals) == before  # no card
    items = put_off(kernel)
    assert len(items) == count
    assert (items[-1].kind, items[-1].subject) == ("unplanned_approval", subject)


async def test_a_mission_update_that_touches_the_metrics_is_put_off(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    holder = await run_started(client, clock, settle)
    before = set(kernel.state.approvals)
    spec: Any = mission_spec(metrics=()).model_dump(mode="json")
    r = await client.patch("/missions/M-0001", json=spec, headers=holder)
    assert_deferred(r, kernel, before, ApprovalKind.METRIC_CHANGE.value, 1)
    assert kernel.state.missions["M-0001"].spec.metrics == ("acc",)  # not applied


async def test_a_request_the_user_makes_still_gets_its_card(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    await run_started(client, clock, settle)
    before = set(kernel.state.approvals)
    spec: Any = mission_spec(metrics=()).model_dump(mode="json")
    r = await client.patch("/missions/M-0001", json=spec, headers=CONSOLE_HEADERS)
    assert r.status_code == 202, r.text
    assert len(set(kernel.state.approvals) - before) == 1  # a card, not a deferral
    assert not put_off(kernel)


async def test_a_mission_lifecycle_request_is_put_off(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    await run_started(client, clock, settle)
    before = set(kernel.state.approvals)
    # a session that does not command M-0002 completes it: that is a card (T-049)
    preview = (
        await client.get("/missions/M-0002/completion-preview", headers=OTHER_HEADERS)
    ).json()
    impact = {
        "withdrawn_tasks": [],
        "closed_approvals": [t["id"] for t in preview["closed_approvals"]],
    }
    r = await client.post(
        "/missions/M-0002:complete", json={"expected_impact": impact}, headers=OTHER_HEADERS
    )
    assert_deferred(r, kernel, before, ApprovalKind.MISSION_LIFECYCLE.value, 1)
    assert kernel.state.missions["M-0002"].status.value == "active"  # not completed


async def test_a_mission_proposal_is_put_off(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    await run_started(client, clock, settle)
    r = await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE_HEADERS)
    assert r.status_code == 200, r.text
    before = set(kernel.state.approvals)
    proposal = {
        "title": "Another mission",
        "mode": "collab",
        "commander": {"brain": "claude", "model": "opus"},
        "goal": "Do more",
        "success_criteria": ["it works"],
        "budget": {"claude_weekly_pct": 5, "codex_weekly_pct": 5, "agy_weekly_pct": 5},
    }
    r = await client.post("/mission-proposals", json=proposal, headers=COMMANDER_HEADERS)
    res = MissionProposalResponse.model_validate(r.json())
    assert r.status_code == 201 and res.deferred and res.approval is None and res.mission is None
    assert res.note and res.receipt.type is EventType.UNATTENDED_DEFERRED
    assert set(kernel.state.approvals) == before and "M-0003" not in kernel.state.missions
    (item,) = put_off(kernel)
    assert (item.kind, item.subject) == ("unplanned_approval", "mission_proposal")


async def test_a_repo_init_request_is_put_off(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    holder = await run_started(client, clock, settle)
    before = set(kernel.state.approvals)
    r = await client.post("/missions/M-0001/repo-init", json={}, headers=holder)
    assert_deferred(r, kernel, before, ApprovalKind.REPO_INIT.value, 1)


async def test_an_integration_request_is_put_off(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    holder = await run_started(client, clock, settle)
    before = set(kernel.state.approvals)
    ask = {
        "kind": "merge_main",
        "question": "Merge B-01 into main?",
        "merge_mission": "M-0001",
    }
    r = await client.post("/missions/M-0001/approvals", json=ask, headers=holder)
    assert_deferred(r, kernel, before, ApprovalKind.MERGE_MAIN.value, 1)


async def test_a_seat_transfer_request_is_put_off(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    await run_started(client, clock, settle)
    before = set(kernel.state.approvals)
    commands = Commands(kernel)
    # the command a claim of a held seat between two chat threads ends in
    issued = await commands._request_seat_transfer_approval(  # pyright: ignore[reportPrivateUsage]
        kernel.state,
        "M-0002",
        actor=BrainActor(vendor=Vendor.CLAUDE, session="sess-a"),
        from_holder=session_identity(Vendor.AGY, "sess-b"),
        to_holder=session_identity(Vendor.CLAUDE, "sess-a"),
        from_thread="thread-1",
        to_thread="thread-2",
    )
    assert issued.deferred and issued.pending_approval is None and issued.token == ""
    assert issued.event.type is EventType.UNATTENDED_DEFERRED
    assert set(kernel.state.approvals) == before
    (item,) = put_off(kernel)
    assert (item.kind, item.subject) == ("unplanned_approval", "seat_transfer")


async def test_a_request_for_a_work_order_of_the_plan_is_still_asked(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    holder = await run_started(client, clock, settle)
    ask = {"kind": "external_op", "question": "Reach the network?", "task": "T-0001"}
    r = await client.post("/missions/M-0001/approvals", json=ask, headers=holder)
    assert r.status_code == 201, r.text
    assert not put_off(kernel)


async def test_the_night_plan_is_never_put_off(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    await run_started(client, clock, settle)
    plan = {"op": "plan", "tasks": [draft("again")], "ends_in_minutes": 180}
    r = await client.post(URL, json=plan, headers=COMMANDER_HEADERS)
    assert r.status_code == 409  # refused for the running run, not turned into a deferral
    assert not put_off(kernel)


async def test_without_a_run_every_source_asks_the_user_as_before(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    body: Any = mission_spec().model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001:activate")
    r = await client.post("/missions/M-0001/seat:claim", headers=COMMANDER_HEADERS)
    holder = {**COMMANDER_HEADERS, HEADER_SEAT_TOKEN: SeatGrant.model_validate(r.json()).token}
    r = await client.post("/missions/M-0001/repo-init", json={}, headers=holder)
    assert r.status_code == 201, r.text
    ask = {
        "kind": "merge_main",
        "question": "Merge B-01 into main?",
        "merge_mission": "M-0001",
    }
    assert (
        await client.post("/missions/M-0001/approvals", json=ask, headers=holder)
    ).status_code == 201
    assert len(kernel.state.approvals) == 2


async def test_budget_changes_appear_in_the_morning_report(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    await run_started(client, clock, settle)
    clock.advance(timedelta(minutes=45))
    body = {"op": "budget", "budget_pct": 35, "reason": "plenty of quota left"}
    assert (await client.post(URL, json=body, headers=COMMANDER_HEADERS)).status_code == 200
    r = await client.post(URL, json={"op": "end"}, headers=CONSOLE_HEADERS)
    assert r.status_code == 200, r.text
    run = kernel.state.unattended
    assert run is not None
    ended = next(e for e in kernel.events() if e.type is EventType.UNATTENDED_ENDED)
    text = morning_report(run, UnattendedEnded.model_validate(ended.payload), kernel.state)
    assert "预算 20% 改为 35%: plenty of quota left" in text
    assert clock.now().isoformat(timespec="minutes") in text
    assert replay(list(kernel.events())) == kernel.state


def test_a_run_without_budget_changes_has_no_such_section() -> None:
    ends = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)
    run = Run()
    run.mission()
    run.submit(runnable("T-0001"))
    run.do(
        ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan"),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        UnattendedPlanned(approval="A-0001", tickets=("T-0001",), budget_pct=20, ends_at=ends),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        ApprovalResolved(
            approval="A-0001", approved=True, consent=UserConsent(channel=ConsentChannel.CONSOLE)
        ),
        actor=USER,
        mission=None,
    )
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    run.do(UnattendedEnded(approval="A-0001", reason="expired"), actor=KERNEL, mission=None)
    assert run.state.unattended is not None
    ended = UnattendedEnded.model_validate(run.events[-1].payload)
    assert "预算修改" not in morning_report(run.state.unattended, ended, run.state)
