"""T-054a: the unattended run (plan, approval, start, end) in the reducer, the API and the tool."""

import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from effects_support import load_policy
from orchestra.client import KernelClient
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.recovery import plan_recovery
from orchestra.kernel.reducers import KernelState, RejectCode, initial_state, reduce, replay
from orchestra.kernel.reducers.state import STATE_VERSION, ApprovalStatus
from orchestra.kernel.store import EventStore, restore, write_snapshot
from orchestra.kernel.timers import unattended_end_timer
from orchestra.kernel.views import status_view
from orchestra.mcp.server import McpProxyServer
from orchestra.mcp.tools import TOOL_SPECS, TOOLS_BY_NAME, format_status_compact
from orchestra.schemas.api import (
    HEADER_ENTRY,
    HEADER_SESSION,
    HEADER_VENDOR,
    PendingSummary,
    StatusView,
    UnattendedBody,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    ConsentChannel,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UnattendedStatus,
    UserConsent,
)
from unattended_support import advance_plan, draft

from support import COMMANDER, OTHER, TOKEN, USER, Run, as_draft, mission_spec, task_spec

PORT = 51278
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = UserConsent(channel=ConsentChannel.CONSOLE)
ENDS = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)


def run_with_tickets() -> Run:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.submit(task_spec("T-0002"))
    return run


def put_plan(run: Run, approval: str = "A-0001", *, tickets: tuple[str, ...] = ("T-0001",)) -> None:
    run.do(
        ApprovalRequested(approval=approval, kind=ApprovalKind.NIGHT_PLAN, question="plan"),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        UnattendedPlanned(approval=approval, tickets=tickets, budget_pct=20, ends_at=ENDS),
        actor=COMMANDER,
        mission=None,
    )


def answer(run: Run, approval: str = "A-0001", *, approved: bool = True) -> None:
    run.do(
        ApprovalResolved(approval=approval, approved=approved, consent=CONSOLE),
        actor=USER,
        mission=None,
    )


def status_of(run: Run) -> UnattendedStatus | None:
    found = run.state.unattended
    return None if found is None else found.status


# ---------------------------------------------------------------------------- reducer


def test_plan_then_approval_then_start_then_end() -> None:
    run = run_with_tickets()
    assert run.state.unattended is None
    put_plan(run, tickets=("T-0001", "T-0002"))
    planned = run.state.unattended
    assert planned is not None and planned.status is UnattendedStatus.PLANNED
    assert (planned.tickets, planned.budget_pct, planned.ends_at) == (
        ("T-0001", "T-0002"),
        20,
        ENDS,
    )
    answer(run)
    assert status_of(run) is UnattendedStatus.PLANNED  # approved, not started
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    assert status_of(run) is UnattendedStatus.ACTIVE
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    assert status_of(run) is UnattendedStatus.ENDED
    # the record of an ended run stays until the next plan replaces it
    assert run.state.unattended is not None and run.state.unattended.tickets == (
        "T-0001",
        "T-0002",
    )


def test_a_rejected_plan_leaves_no_run() -> None:
    run = run_with_tickets()
    put_plan(run)
    answer(run, approved=False)
    assert run.state.unattended is None
    assert run.state.approvals["A-0001"].status is ApprovalStatus.REJECTED
    error = run.reject(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    assert error.code is RejectCode.ILLEGAL_TRANSITION


def test_starting_without_approval_is_refused_with_a_reason_and_a_next_step() -> None:
    run = run_with_tickets()
    put_plan(run)
    error = run.reject(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    assert error.code is RejectCode.NOT_AUTHORIZED
    assert "not approved" in error.reason and "approve" in error.hint
    assert status_of(run) is UnattendedStatus.PLANNED


def test_only_the_user_at_the_console_or_cli_can_answer_the_card() -> None:
    run = run_with_tickets()
    put_plan(run)
    resolve = ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE)
    for actor in (COMMANDER, OTHER, KernelActor(), UserActor(entry="mcp")):
        error = run.reject(resolve, actor=actor, mission=None)
        assert error.code is RejectCode.NOT_AUTHORIZED
    answer(run)
    error = run.reject(resolve, actor=USER, mission=None)
    assert error.code is RejectCode.ILLEGAL_TRANSITION  # answered once


def test_a_new_plan_is_refused_while_a_run_is_active() -> None:
    run = run_with_tickets()
    put_plan(run)
    answer(run)
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    card = ApprovalRequested(approval="A-0002", kind=ApprovalKind.NIGHT_PLAN, question="again")
    error = run.reject(card, actor=COMMANDER, mission=None)
    assert error.code is RejectCode.CONFLICT and "active" in error.reason and error.hint
    planned = UnattendedPlanned(approval="A-0001", tickets=("T-0002",), ends_at=ENDS)
    assert run.reject(planned, actor=COMMANDER, mission=None).code is RejectCode.CONFLICT
    assert run.state.unattended is not None and run.state.unattended.tickets == ("T-0001",)
    # after it ends, the next plan is accepted
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    put_plan(run, "A-0002", tickets=("T-0002",))
    assert status_of(run) is UnattendedStatus.PLANNED


def test_a_newer_plan_withdraws_the_card_of_the_one_not_started() -> None:
    run = run_with_tickets()
    put_plan(run)
    put_plan(run, "A-0002", tickets=("T-0002",))
    old = run.state.approvals["A-0001"]
    assert old.status is ApprovalStatus.REJECTED and old.closed_reason
    assert run.state.unattended is not None and run.state.unattended.approval == "A-0002"
    # the withdrawn card can no longer be answered
    resolve = ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE)
    assert run.reject(resolve, actor=USER, mission=None).code is RejectCode.ILLEGAL_TRANSITION


def test_ending_a_plan_before_it_starts_withdraws_its_card() -> None:
    run = run_with_tickets()
    put_plan(run)
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=COMMANDER, mission=None)
    assert status_of(run) is UnattendedStatus.ENDED
    assert run.state.approvals["A-0001"].status is ApprovalStatus.REJECTED
    error = run.reject(
        UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None
    )
    assert error.code is RejectCode.ILLEGAL_TRANSITION


def test_only_the_kernel_ends_a_run_because_its_time_passed() -> None:
    run = run_with_tickets()
    put_plan(run)
    expired = UnattendedEnded(approval="A-0001", reason="expired")
    assert run.reject(expired, actor=KernelActor(), mission=None).code is RejectCode.NOT_AUTHORIZED
    answer(run)
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    for actor in (USER, COMMANDER):
        assert run.reject(expired, actor=actor, mission=None).code is RejectCode.NOT_AUTHORIZED
    run.do(expired, actor=KernelActor(), mission=None)
    assert status_of(run) is UnattendedStatus.ENDED
    # an early end by a bystander kernel is not a thing either
    run2 = run_with_tickets()
    put_plan(run2)
    early = UnattendedEnded(approval="A-0001", reason="requested")
    assert run2.reject(early, actor=KernelActor(), mission=None).code is RejectCode.NOT_AUTHORIZED


def test_the_plan_checks_its_work_orders_and_scope() -> None:
    run = run_with_tickets()
    card = ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan")
    run.do(card, actor=COMMANDER, mission=None)
    ghost = UnattendedPlanned(approval="A-0001", tickets=("T-0009",), ends_at=ENDS)
    error = run.reject(ghost, actor=COMMANDER, mission=None)
    assert error.code is RejectCode.UNKNOWN_OBJECT and "T-0009" in error.reason
    scoped = UnattendedPlanned(approval="A-0001", tickets=("T-0001",), ends_at=ENDS)
    assert run.reject(scoped, actor=COMMANDER).code is RejectCode.INVALID_PAYLOAD
    assert run.reject(scoped, actor=KernelActor(), mission=None).code is RejectCode.NOT_AUTHORIZED
    other = ApprovalRequested(approval="A-0002", kind=ApprovalKind.NIGHT_PLAN, question="x")
    assert run.reject(other, actor=COMMANDER).code is RejectCode.INVALID_PAYLOAD  # mission scope
    other_kind = UnattendedPlanned(approval="A-0003", tickets=("T-0001",), ends_at=ENDS)
    assert run.reject(other_kind, actor=COMMANDER, mission=None).code is RejectCode.UNKNOWN_OBJECT


def test_payload_limits() -> None:
    with pytest.raises(ValidationError):
        UnattendedPlanned(approval="A-0001", tickets=(), ends_at=ENDS)
    with pytest.raises(ValidationError):
        UnattendedPlanned(approval="A-0001", tickets=("T-0001", "T-0001"), ends_at=ENDS)
    with pytest.raises(ValidationError):
        UnattendedPlanned(approval="A-0001", tickets=("T-0001",), budget_pct=51, ends_at=ENDS)
    with pytest.raises(ValidationError):
        UnattendedPlanned(approval="A-0001", tickets=("T-0001",), budget_pct=-1, ends_at=ENDS)
    with pytest.raises(ValidationError):
        UnattendedPlanned.model_validate(
            {"approval": "A-0001", "tickets": ["T-0001"], "ends_at": "2026-12-11T07:00:00"}
        )
    assert UnattendedPlanned(approval="A-0001", tickets=("T-0001",), ends_at=ENDS).budget_pct == 20
    assert (
        UnattendedPlanned(
            approval="A-0001", tickets=("T-0001",), budget_pct=50, ends_at=ENDS
        ).budget_pct
        == 50
    )


def test_replaying_the_same_events_twice_gives_the_same_state() -> None:
    run = run_with_tickets()
    put_plan(run)
    answer(run)
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    run.do(UnattendedEnded(approval="A-0001", reason="expired"), actor=KernelActor(), mission=None)
    first, second = replay(run.events), replay(run.events)
    assert first == second == run.state
    assert first.unattended is not None and first.unattended.status is UnattendedStatus.ENDED


def test_a_log_from_before_the_unattended_run_replays_with_none() -> None:
    run = run_with_tickets()  # only events that existed before T-054a
    assert all(not e.type.value.startswith("unattended.") for e in run.events)
    state = replay(run.events)
    assert state.unattended is None
    assert status_view(state, None).unattended is None
    data = state.model_dump(mode="json")
    data.pop("unattended")
    assert KernelState.model_validate(data) == state


async def test_a_snapshot_of_state_version_20_is_replaced_by_a_replay(
    tmp_path: Path, clock: ManualClock
) -> None:
    run = run_with_tickets()
    log = tmp_path / "log" / "events.jsonl"
    store = EventStore.open(log, clock=clock)
    try:
        for event in run.events:
            await store.append(as_draft(event))
        snapshot = tmp_path / "log" / "snapshot.json"
        write_snapshot(snapshot, seq=run.state.seq, state=run.state, state_version=20)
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
    assert STATE_VERSION >= 31
    assert not restored.from_snapshot
    assert restored.state == run.state


def test_the_view_and_the_compact_status_show_the_run() -> None:
    run = run_with_tickets()
    put_plan(run, tickets=("T-0001", "T-0002"))
    view = status_view(run.state, None).unattended
    assert view is not None
    assert (view.status, view.ticket_count, view.budget_pct, view.ends_at) == (
        UnattendedStatus.PLANNED,
        2,
        20,
        ENDS,
    )
    assert not view.approved
    answer(run)
    approved = status_view(run.state, None).unattended
    assert approved is not None and approved.approved
    text = format_status_compact(status_view(run.state, None))
    assert "Unattended: planned" in text and "2 tickets" in text and "budget 20%" in text


def test_recovery_rearms_the_end_timer_of_an_active_run() -> None:
    run = run_with_tickets()
    put_plan(run)
    assert plan_recovery(run.state, run.events).timers == ()
    answer(run)
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    plan = plan_recovery(run.state, run.events)
    assert plan.timers == ((unattended_end_timer("A-0001"), ENDS),)
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    assert plan_recovery(run.state, run.events).timers == ()


# ---------------------------------------------------------------------------- body


def test_the_body_checks_each_op() -> None:
    iso = ENDS.isoformat()
    one = [draft("a")]
    UnattendedBody.model_validate({"op": "plan", "tasks": one, "ends_at": iso})
    UnattendedBody.model_validate({"op": "plan", "tasks": one, "ends_in_minutes": 20})
    UnattendedBody.model_validate(
        {"op": "plan", "tasks": one, "ends_in_minutes": 20, "budget_pct": 50}
    )
    UnattendedBody(op="start")
    UnattendedBody(op="end")
    bad_bodies: list[dict[str, Any]] = [
        {"op": "plan"},
        {"op": "plan", "tasks": one},  # no end time
        {"op": "plan", "ends_at": iso},  # no drafts
        {"op": "plan", "tasks": one, "ends_at": iso, "ends_in_minutes": 20},  # two end times
        {"op": "plan", "tasks": [], "ends_at": iso},
        {"op": "plan", "tasks": [{"title": "not a work order"}], "ends_at": iso},
        {"op": "plan", "tasks": [draft("a", id="T-0001")], "ends_at": iso},  # drafts have no id
        {"op": "plan", "tasks": one, "ends_in_minutes": 0},
        {"op": "plan", "tasks": one, "ends_in_minutes": 7 * 24 * 60 + 1},
        {"op": "plan", "tasks": one, "ends_at": "2026-12-11T07:00:00"},  # no UTC offset
        {"op": "plan", "tasks": one, "ends_at": iso, "budget_pct": 51},
        {"op": "plan", "tickets": ["T-0001"], "ends_at": iso},  # work order ids are gone
        {"op": "start", "tasks": one},
        {"op": "end", "budget_pct": 20},
        {"op": "end", "ends_in_minutes": 5},
        {"op": "pause"},
    ]
    for bad in bad_bodies:
        with pytest.raises(ValueError):
            UnattendedBody.model_validate(bad)


# ---------------------------------------------------------------------------- API and tool

CONSOLE_HEADERS = {HEADER_ENTRY: "console"}
COMMANDER_HEADERS = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "sess-a"}
OTHER_HEADERS = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "sess-b"}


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


async def open_mission(client: httpx.AsyncClient) -> None:
    body: Any = mission_spec().model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    r = await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201
    assert (await client.post("/missions/M-0001:activate")).status_code == 200
    r = await client.post("/missions/M-0001/seat:claim", headers=COMMANDER_HEADERS)
    assert r.status_code == 200, r.text


def plan_body(**extra: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "op": "plan",
        "tasks": [draft("first"), draft("second")],
        "ends_in_minutes": 360,
    }
    return {**base, **extra}


async def test_the_whole_flow_over_http(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock, tmp_path: Path
) -> None:
    await open_mission(client)
    url = "/project/unattended"
    # plan: a card, a planned run, one receipt; no work order exists yet (T-060)
    r = await client.post(url, json=plan_body(budget_pct=25), headers=COMMANDER_HEADERS)
    assert r.status_code == 200, r.text
    receipt = r.json()
    assert (receipt["type"], receipt["status"]) == ("unattended.planned", "planned")
    # the kernel worked the end time out from its own clock and says both times
    assert datetime.fromisoformat(receipt["kernel_now"]) == clock.now()
    assert datetime.fromisoformat(receipt["ends_at"]) == clock.now() + timedelta(hours=6)
    approval = receipt["approval"]
    status = StatusView.model_validate((await client.get("/status")).json())
    assert status.kernel_now == clock.now()
    assert status.tasks == () and kernel.state.tasks == {}
    run = status.unattended
    assert run is not None
    assert (run.status, run.ticket_count, len(run.drafts)) == (UnattendedStatus.PLANNED, 0, 2)
    assert [d.title for d in run.drafts] == ["first", "second"]
    assert run.budget_pct == 25 and not run.approved
    card = next(a for a in status.pending_approvals if a.id == approval)
    assert card.kind == ApprovalKind.NIGHT_PLAN.value
    assert "2 张工单" in card.question and "25%" in card.question  # a line of facts, no plan
    assert "first" not in card.question
    # a run with drafts starts when the card is approved: op=start has nothing to do
    r = await client.post(url, json={"op": "start"}, headers=COMMANDER_HEADERS)
    assert r.status_code == 409 and "approve" in json.dumps(r.json())
    # the commander cannot approve its own plan, the user can; a tick list must name a draft
    resolve = {"approved": True, "consent": {"channel": "console"}, "selected": [1]}
    r = await client.post(f"/approvals/{approval}:resolve", json=resolve, headers=COMMANDER_HEADERS)
    assert r.status_code in (403, 409)
    r = await client.post(
        f"/approvals/{approval}:resolve",
        json={**resolve, "selected": [5]},
        headers=CONSOLE_HEADERS,
    )
    assert r.status_code in (409, 422) and "selected" in json.dumps(r.json())
    r = await client.post(f"/approvals/{approval}:resolve", json=resolve, headers=CONSOLE_HEADERS)
    assert r.status_code == 200, r.text
    assert kernel.state.tasks == {}  # approving is one event; the kernel's effect does the rest
    assert await advance_plan(kernel, load_policy(tmp_path / "cfg")) == 2  # start, one submission
    status = StatusView.model_validate((await client.get("/status")).json())
    assert status.unattended is not None and status.unattended.status is UnattendedStatus.ACTIVE
    assert [(d.index, d.state, d.task) for d in status.unattended.drafts] == [
        (0, "skipped", None),
        (1, "submitted", "T-0001"),
    ]
    assert tuple(kernel.state.tasks) == ("T-0001",)
    assert kernel.state.tasks["T-0001"].spec.title == "second"
    # a plan while active is refused, the reason says why
    r = await client.post(url, json=plan_body(), headers=COMMANDER_HEADERS)
    assert r.status_code == 409 and "active" in json.dumps(r.json())
    r = await client.post(url, json={"op": "end"}, headers=CONSOLE_HEADERS)
    assert r.status_code == 200 and r.json()["status"] == "ended"
    r = await client.post(url, json={"op": "end"}, headers=CONSOLE_HEADERS)
    assert r.status_code == 409
    kinds = [e.type for e in kernel.events() if e.type.value.startswith("unattended.")]
    assert kinds == [
        EventType.UNATTENDED_PLANNED,
        EventType.UNATTENDED_STARTED,
        EventType.UNATTENDED_ENDED,
    ]


async def test_the_end_time_comes_from_the_kernel_clock_in_minutes(
    client: httpx.AsyncClient, clock: ManualClock
) -> None:
    """The 12-10 failure: the commander worked "20 minutes from now" out wrongly (T-060)."""
    await open_mission(client)
    r = await client.post(
        "/project/unattended", json=plan_body(ends_in_minutes=20), headers=COMMANDER_HEADERS
    )
    assert r.status_code == 200, r.text
    assert datetime.fromisoformat(r.json()["ends_at"]) == clock.now() + timedelta(minutes=20)
    status = StatusView.model_validate((await client.get("/status")).json())
    assert status.unattended is not None
    assert status.unattended.ends_at == clock.now() + timedelta(minutes=20)
    text = format_status_compact(status)
    assert f"Kernel time now {clock.now().isoformat(timespec='minutes')}" in text
    assert "2 drafts" in text


async def test_a_rejected_plan_and_the_bad_requests_over_http(
    client: httpx.AsyncClient, clock: ManualClock
) -> None:
    await open_mission(client)
    url = "/project/unattended"
    r = await client.post(url, json={"op": "start"}, headers=COMMANDER_HEADERS)
    assert r.status_code == 409  # nothing planned
    r = await client.post(url, json={"op": "plan", "tasks": [draft("a")]})
    assert r.status_code == 422
    past = (clock.now() - timedelta(minutes=1)).isoformat()
    bad = plan_body(ends_at=past)
    del bad["ends_in_minutes"]
    r = await client.post(url, json=bad, headers=COMMANDER_HEADERS)
    assert r.status_code in (409, 422) and "future" in json.dumps(r.json())
    ghost = plan_body(tasks=[draft("a"), draft("b", mission="M-0077")])
    r = await client.post(url, json=ghost, headers=COMMANDER_HEADERS)
    assert r.status_code in (404, 409) and "draft 2" in json.dumps(r.json())
    # a session that does not command the mission cannot plan work orders for it
    r = await client.post(url, json=plan_body(), headers=OTHER_HEADERS)
    assert r.status_code in (403, 409) and "draft 1" in json.dumps(r.json())
    status = StatusView.model_validate((await client.get("/status")).json())
    assert status.unattended is None and status.pending_approvals == ()  # no orphan card
    r = await client.post(url, json=plan_body(), headers=COMMANDER_HEADERS)
    approval = r.json()["approval"]
    no = {"approved": False, "consent": {"channel": "console"}}
    r = await client.post(f"/approvals/{approval}:resolve", json=no, headers=CONSOLE_HEADERS)
    assert r.status_code == 200
    status = StatusView.model_validate((await client.get("/status")).json())
    assert status.unattended is None and status.tasks == ()  # nothing was ever submitted
    r = await client.post(url, json={"op": "start"}, headers=COMMANDER_HEADERS)
    assert r.status_code == 409


async def test_a_plan_written_as_a_duration_counts_from_the_approval(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock, tmp_path: Path
) -> None:
    """T-064 (replaces "a plan approved after its time passed ends without running"): the user
    answered an hour late, and the 30 minutes still begin when they answered."""
    await open_mission(client)
    r = await client.post(
        "/project/unattended", json=plan_body(ends_in_minutes=30), headers=COMMANDER_HEADERS
    )
    approval = r.json()["approval"]
    clock.advance(timedelta(hours=1))
    approved_at = clock.now()
    yes = {"approved": True, "consent": {"channel": "console"}}
    await client.post(f"/approvals/{approval}:resolve", json=yes, headers=CONSOLE_HEADERS)
    await advance_plan(kernel, load_policy(tmp_path / "cfg"))
    run = kernel.state.unattended
    assert run is not None and run.status is UnattendedStatus.ACTIVE
    assert run.ends_at == approved_at + timedelta(minutes=30)
    assert run.duration_minutes is None and len(run.tickets) == 2


async def test_a_plan_with_a_clock_time_cannot_be_approved_after_that_time(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock
) -> None:
    await open_mission(client)
    ends = (clock.now() + timedelta(minutes=30)).isoformat()
    r = await client.post(
        "/project/unattended",
        json={**plan_body(), "ends_in_minutes": None, "ends_at": ends},
        headers=COMMANDER_HEADERS,
    )
    assert r.status_code == 200, r.text
    approval = r.json()["approval"]
    clock.advance(timedelta(hours=1))
    yes = {"approved": True, "consent": {"channel": "console"}}
    r = await client.post(f"/approvals/{approval}:resolve", json=yes, headers=CONSOLE_HEADERS)
    assert r.status_code == 409 and "already passed" in json.dumps(r.json())
    assert kernel.state.approvals[approval].status is ApprovalStatus.PENDING
    # the user can still approve with a new length, counted from now
    again = {**yes, "ends_in_minutes": 20}
    r = await client.post(f"/approvals/{approval}:resolve", json=again, headers=CONSOLE_HEADERS)
    assert r.status_code == 200, r.text
    run = kernel.state.unattended
    assert run is not None and run.ends_at == clock.now() + timedelta(minutes=20)


def test_the_mcp_tool_covers_every_op_and_stays_small() -> None:
    spec = TOOLS_BY_NAME["unattended"]
    assert spec.input_schema["properties"]["op"]["enum"] == ["plan", "end", "budget"]
    assert spec.input_schema["required"] == ["op"]
    assert (spec.http_method, spec.path_template) == ("POST", "/api/v1/project/unattended")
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
            json={
                "seq": 1,
                "id": encode_ulid(1),
                "type": "unattended.planned",
                "approval": "A-0001",
                "status": "planned",
            },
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
                "params": {"name": "unattended", "arguments": args},
            }
        )
        assert resp is not None
        return resp["result"]

    plan = {"op": "plan", "tasks": [draft("a")], "ends_in_minutes": 20, "budget_pct": 30}
    for args in (plan, {"op": "end"}):
        assert call(args).get("isError") is not True
    assert [path for path, _ in calls] == ["/api/v1/project/unattended"] * 2
    sent = [{k: v for k, v in body.items() if v is not None} for _, body in calls]
    assert sent[0]["op"] == "plan" and sent[0]["tasks"][0]["title"] == "a"
    assert (sent[0]["ends_in_minutes"], sent[0]["budget_pct"]) == (20, 30)
    assert sent[1:] == [{"op": "end"}]
    assert call({"op": "plan"}).get("isError") is True
    assert call({"op": "plan", "tickets": ["T-0001"]}).get("isError") is True  # ids are gone
    assert len(calls) == 2
