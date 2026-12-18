"""T-054b: the unattended run's budget takes effect at dispatch, and changing it has rules."""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from effects_support import load_policy, runnable
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.core import Kernel
from orchestra.kernel.redlines import pool_spent_weekly_pct, run_spent_weekly_pct
from orchestra.kernel.reducers import RejectCode, replay
from orchestra.kernel.reducers.state import (
    ApprovalStatus,
    KernelState,
    TaskCost,
    TaskRecord,
    TaskStatus,
    UnattendedRun,
    VendorState,
)
from orchestra.kernel.scheduler import schedule
from orchestra.mcp.tools import TOOL_SPECS, TOOLS_BY_NAME
from orchestra.schemas.api import (
    HEADER_ENTRY,
    HEADER_SESSION,
    HEADER_VENDOR,
    StatusView,
    UnattendedBody,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    ConsentChannel,
    NightBudgetProposal,
    QuotaWindowReading,
    TaskDeferred,
    UnattendedBudgetChanged,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UnattendedStatus,
    UserConsent,
)
from unattended_support import advance_plan, draft

from support import COMMANDER, TOKEN, USER, Run, mission_spec, task_spec

PORT = 51279
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = UserConsent(channel=ConsentChannel.CONSOLE)
ENDS = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)


# ---------------------------------------------------------------------------- dispatch


def _state(
    status: UnattendedStatus | None,
    *,
    budget: float,
    spent: float = 0.0,
    baseline: float = 0.0,
    ready: int = 1,
) -> KernelState:
    """A mission with one dispatched codex work order that used ``spent`` percent of the weekly
    quota, ``ready`` more codex work orders waiting, and an unattended run in ``status``."""
    run = Run()
    run.mission()
    state = run.state
    done = TaskRecord(
        spec=runnable("T-0100", pin_vendor=Vendor.CODEX),
        status=TaskStatus.VERIFIED,
        submitted_seq=3,
        vendor=Vendor.CODEX,
        attempts=1,
        ran_on=(Vendor.CODEX,),
        # Spending is booked per vendor since T-096; no attribution means an unknown amount.
        cost=TaskCost(quota_pct=spent, quota_by_vendor={Vendor.CODEX: spent} if spent else {}),
    )
    tasks = {"T-0100": done}
    for n in range(1, ready + 1):
        spec = runnable(f"T-000{n}", pin_vendor=Vendor.CODEX)
        tasks[spec.id] = TaskRecord(spec=spec, status=TaskStatus.READY, submitted_seq=3 + n)
    unattended = (
        None
        if status is None
        else UnattendedRun(
            status=status,
            approval="A-0001",
            tickets=("T-0001",),
            budget_pct=budget,
            ends_at=ENDS,
            baseline={Vendor.CODEX: baseline},
        )
    )
    return state.model_copy(update={"tasks": tasks, "unattended": unattended})


def _outcomes(state: KernelState, config: LoadedConfigs) -> dict[str, EventType]:
    return {str(d.payload["task"]): d.type for d in schedule(state, config)}


def test_a_work_order_within_the_budget_is_dispatched(tmp_path: Path) -> None:
    config = load_policy(tmp_path)  # a small codex work order is expected to use 0.4%
    state = _state(UnattendedStatus.ACTIVE, budget=2.0, spent=0.8)
    assert _outcomes(state, config) == {"T-0001": EventType.TASK_DISPATCHED}


def test_over_the_budget_the_pool_stops_and_the_work_order_stays_queued(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    state = _state(UnattendedStatus.ACTIVE, budget=1.0, spent=0.8)  # 0.8 + 0.4 > 1.0
    put_off, draft = schedule(state, config)
    assert put_off.type is EventType.UNATTENDED_DEFERRED  # also on the morning list (T-055)
    assert draft.type is EventType.TASK_DEFERRED
    reason = TaskDeferred.model_validate(draft.payload).reason
    assert "budget of 1% of the weekly codex quota" in reason
    assert "op=budget" in reason and "stays queued" in reason  # cause and next step
    assert state.tasks["T-0001"].status is TaskStatus.READY  # nothing failed or was cancelled
    # exactly at the budget is still within it
    exact = _state(UnattendedStatus.ACTIVE, budget=1.2, spent=0.8)
    assert _outcomes(exact, config) == {"T-0001": EventType.TASK_DISPATCHED}


def test_only_what_was_spent_since_the_run_began_counts(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    state = _state(UnattendedStatus.ACTIVE, budget=1.0, spent=0.8, baseline=0.8)
    assert run_spent_weekly_pct(state, Vendor.CODEX, config) == 0.0
    assert _outcomes(state, config) == {"T-0001": EventType.TASK_DISPATCHED}
    assert pool_spent_weekly_pct(state, Vendor.CODEX, config) == 0.8
    assert pool_spent_weekly_pct(state, Vendor.CLAUDE, config) == 0.0


def test_work_orders_placed_in_one_round_count_against_the_budget(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    state = _state(UnattendedStatus.ACTIVE, budget=0.5, spent=0.05, ready=2)  # room for one 0.4%
    assert _outcomes(state, config) == {
        "T-0001": EventType.TASK_DISPATCHED,
        "T-0002": EventType.TASK_DEFERRED,
    }


@pytest.mark.parametrize("status", [None, UnattendedStatus.PLANNED, UnattendedStatus.ENDED])
def test_outside_an_active_run_there_is_no_budget(
    tmp_path: Path, status: UnattendedStatus | None
) -> None:
    config = load_policy(tmp_path)
    state = _state(status, budget=0.0, spent=10.0)
    assert _outcomes(state, config) == {"T-0001": EventType.TASK_DISPATCHED}
    assert run_spent_weekly_pct(state, Vendor.CODEX, config) == 0.0


def test_the_budget_never_opens_the_reserve(tmp_path: Path) -> None:
    config = load_policy(tmp_path)  # the reserve is 10% of the weekly window by default
    state = _state(UnattendedStatus.ACTIVE, budget=50.0)
    assert _outcomes(state, config) == {"T-0001": EventType.TASK_DISPATCHED}
    reading = QuotaWindowReading(name="weekly", used_percent=92)  # 8% left, 10% held back
    low = state.model_copy(update={"vendors": {Vendor.CODEX: VendorState(windows=(reading,))}})
    (draft,) = schedule(low, config)
    assert draft.type is EventType.TASK_DEFERRED
    reason = TaskDeferred.model_validate(draft.payload).reason
    assert "reserve" in reason and "budget" not in reason


# ---------------------------------------------------------------------------- reducer


def _active_run(*, budget: float = 20.0) -> Run:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.do(
        ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan"),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        UnattendedPlanned(approval="A-0001", tickets=("T-0001",), budget_pct=budget, ends_at=ENDS),
        actor=COMMANDER,
        mission=None,
    )
    return run


def _start(run: Run, baseline: dict[Vendor, float] | None = None) -> None:
    run.do(
        ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE),
        actor=USER,
        mission=None,
    )
    run.do(
        UnattendedStarted(approval="A-0001", baseline=baseline or {}),
        actor=COMMANDER,
        mission=None,
    )


def _budget_card(run: Run, approval: str = "A-0002", pct: float = 35.0) -> None:
    run.do(
        ApprovalRequested(
            approval=approval,
            kind=ApprovalKind.NIGHT_BUDGET,
            question="raise?",
            night_budget=NightBudgetProposal(plan="A-0001", budget_pct=pct),
        ),
        actor=COMMANDER,
        mission=None,
    )


def _answer(run: Run, approval: str, *, approved: bool) -> None:
    run.do(
        ApprovalResolved(approval=approval, approved=approved, consent=CONSOLE),
        actor=USER,
        mission=None,
    )


def _change(
    pct: float, *, previous: float = 20.0, by: str = "user", card: str | None = None
) -> UnattendedBudgetChanged:
    return UnattendedBudgetChanged.model_validate(
        {
            "approval": "A-0001",
            "previous_pct": previous,
            "budget_pct": pct,
            "requested_by": by,
            "card": card,
        }
    )


def test_the_run_starts_with_its_baseline() -> None:
    run = _active_run()
    run.do(
        ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE),
        actor=USER,
        mission=None,
    )
    run.do(
        UnattendedStarted(approval="A-0001", baseline={Vendor.CODEX: 1.5}),
        actor=COMMANDER,
        mission=None,
    )
    found = run.state.unattended
    assert found is not None and found.baseline == {Vendor.CODEX: 1.5}


def test_the_user_changes_the_budget_of_a_planned_or_active_run_at_once() -> None:
    run = _active_run()
    run.do(_change(30), actor=USER, mission=None)  # planned
    assert run.state.unattended is not None and run.state.unattended.budget_pct == 30
    _start(run)
    run.do(_change(5, previous=30), actor=COMMANDER, mission=None)  # active, said by the user
    assert run.state.unattended is not None and run.state.unattended.budget_pct == 5
    assert run.state.unattended.status is UnattendedStatus.ACTIVE
    last = run.events[-1]
    assert last.type is EventType.UNATTENDED_BUDGET_CHANGED  # who, from what, to what
    assert last.payload["previous_pct"] == 30 and last.payload["requested_by"] == "user"
    assert last.payload["budget_pct"] == 5 and last.ts


def test_a_stale_or_unauthorised_budget_change_is_refused() -> None:
    run = _active_run()
    stale = run.reject(_change(30, previous=25), actor=USER, mission=None)
    assert stale.code is RejectCode.STALE_STATE
    scoped = run.reject(_change(30), actor=USER)
    assert scoped.code is RejectCode.INVALID_PAYLOAD
    kernel = run.reject_draft(run.draft(_change(30), mission=None, actor=KernelActor()))
    assert kernel.code is RejectCode.NOT_AUTHORIZED
    carded = run.reject(_change(30, card="A-0002"), actor=USER, mission=None)
    assert carded.code is RejectCode.INVALID_PAYLOAD
    assert run.state.unattended is not None and run.state.unattended.budget_pct == 20


def test_a_commander_change_needs_the_approved_card_for_exactly_that_budget() -> None:
    run = _active_run()
    _start(run)
    bare = run.reject(_change(35, by="commander"), actor=COMMANDER, mission=None)
    assert bare.code is RejectCode.NOT_AUTHORIZED
    _budget_card(run)
    pending = run.reject(_change(35, by="commander", card="A-0002"), actor=USER, mission=None)
    assert pending.code is RejectCode.NOT_AUTHORIZED  # the user has not answered
    _answer(run, "A-0002", approved=True)
    other = run.reject(_change(40, by="commander", card="A-0002"), actor=USER, mission=None)
    assert other.code is RejectCode.NOT_AUTHORIZED  # approved 35, not 40
    wrong = run.reject(_change(35, by="commander", card="A-0001"), actor=USER, mission=None)
    assert wrong.code is RejectCode.NOT_AUTHORIZED  # a plan card is no budget card
    run.do(_change(35, by="commander", card="A-0002"), actor=USER, mission=None)
    assert run.state.unattended is not None and run.state.unattended.budget_pct == 35


def test_a_rejected_budget_card_changes_nothing() -> None:
    run = _active_run()
    _start(run)
    _budget_card(run)
    _answer(run, "A-0002", approved=False)
    assert run.state.approvals["A-0002"].status is ApprovalStatus.REJECTED
    assert run.state.unattended is not None and run.state.unattended.budget_pct == 20
    assert run.state.unattended.status is UnattendedStatus.ACTIVE  # the run goes on
    refused = run.reject(_change(35, by="commander", card="A-0002"), actor=USER, mission=None)
    assert refused.code is RejectCode.NOT_AUTHORIZED


def test_only_the_user_at_the_console_or_cli_answers_a_budget_card() -> None:
    run = _active_run()
    _budget_card(run)
    resolve = ApprovalResolved(approval="A-0002", approved=True, consent=CONSOLE)
    assert run.reject(resolve, actor=COMMANDER, mission=None).code is RejectCode.NOT_AUTHORIZED
    assert run.reject(resolve, actor=USER).code is RejectCode.MISSING_SCOPE  # no mission
    only_brain = ApprovalRequested(
        approval="A-0003",
        kind=ApprovalKind.NIGHT_BUDGET,
        question="x",
        night_budget=NightBudgetProposal(plan="A-0001", budget_pct=5),
    )
    assert run.reject(only_brain, actor=USER, mission=None).code is RejectCode.NOT_AUTHORIZED
    no_details = ApprovalRequested(approval="A-0003", kind=ApprovalKind.NIGHT_BUDGET, question="x")
    assert run.reject(no_details, actor=COMMANDER, mission=None).code is RejectCode.INVALID_PAYLOAD


def test_a_newer_budget_card_replaces_the_pending_one_and_ending_closes_it() -> None:
    run = _active_run()
    _start(run)
    _budget_card(run, "A-0002", 35)
    _budget_card(run, "A-0003", 10)
    older = run.state.approvals["A-0002"]
    assert older.status is ApprovalStatus.REJECTED and older.closed_reason
    assert run.state.approvals["A-0003"].status is ApprovalStatus.PENDING
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    closed = run.state.approvals["A-0003"]
    assert closed.status is ApprovalStatus.REJECTED and closed.closed_reason


def test_an_ended_run_takes_no_budget_change() -> None:
    run = _active_run()
    _start(run)
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    error = run.reject(_change(30), actor=USER, mission=None)
    assert error.code is RejectCode.ILLEGAL_TRANSITION and "one run" in error.hint
    card = ApprovalRequested(
        approval="A-0002",
        kind=ApprovalKind.NIGHT_BUDGET,
        question="x",
        night_budget=NightBudgetProposal(plan="A-0001", budget_pct=30),
    )
    assert run.reject(card, actor=COMMANDER, mission=None).code is RejectCode.ILLEGAL_TRANSITION


def test_replaying_a_budget_history_gives_the_same_state() -> None:
    run = _active_run()
    _start(run, {Vendor.CODEX: 2.5})
    _budget_card(run)
    _answer(run, "A-0002", approved=True)
    run.do(_change(35, by="commander", card="A-0002"), actor=USER, mission=None)
    run.do(_change(10, previous=35), actor=USER, mission=None)
    assert replay(run.events) == run.state
    found = run.state.unattended
    assert found is not None and (found.budget_pct, found.baseline) == (10, {Vendor.CODEX: 2.5})


def test_a_run_started_before_the_baseline_existed_replays_with_none() -> None:
    run = _active_run()
    _start(run)  # an old unattended.started carries no baseline at all
    old = run.events[-1].model_copy(update={"payload": {"approval": "A-0001"}})
    again = replay([*run.events[:-1], old])
    assert again.unattended is not None and again.unattended.baseline == {}
    assert again == run.state


def test_payload_limits() -> None:
    for bad in (-1, 51):
        with pytest.raises(ValidationError):
            _change(bad)
        with pytest.raises(ValidationError):
            NightBudgetProposal(plan="A-0001", budget_pct=bad)
    with pytest.raises(ValidationError):
        UnattendedBudgetChanged.model_validate(
            {"approval": "A-0001", "previous_pct": 1, "budget_pct": 2, "requested_by": "model"}
        )


def test_the_body_checks_the_budget_op() -> None:
    UnattendedBody(op="budget", budget_pct=30, reason="the night is quiet")
    UnattendedBody(op="budget", budget_pct=0, reason="stop spending")
    iso = ENDS.isoformat()
    bad_bodies: list[dict[str, Any]] = [
        {"op": "budget"},
        {"op": "budget", "budget_pct": 30},
        {"op": "budget", "budget_pct": 30, "reason": "  "},
        {"op": "budget", "reason": "why"},
        {"op": "budget", "budget_pct": 51, "reason": "why"},
        {"op": "budget", "budget_pct": 30, "requested_by": "user", "reason": "why"},
        {"op": "budget", "budget_pct": 30, "reason": "why", "ends_at": iso},
        {"op": "budget", "budget_pct": 30, "reason": "why", "tickets": ["T-0001"]},
        {"op": "start", "reason": "why"},
        {"op": "plan", "tickets": ["T-0001"], "ends_at": iso, "reason": "why"},
    ]
    for bad in bad_bodies:
        with pytest.raises(ValueError):
            UnattendedBody.model_validate(bad)


def test_the_tool_offers_the_budget_op_within_the_size_limit() -> None:
    spec = TOOLS_BY_NAME["unattended"]
    properties = spec.input_schema["properties"]
    assert properties["op"]["enum"] == ["plan", "end", "budget"]
    assert "requested_by" not in properties and properties["reason"]["type"] == "string"
    total = len(
        json.dumps([s.to_mcp_tool() for s in TOOL_SPECS], ensure_ascii=False, separators=(",", ":"))
    )
    assert total <= 21_600  # T-071 raised the cap by 1 140 (brief item 3)


# ---------------------------------------------------------------------------- API

CONSOLE_HEADERS = {HEADER_ENTRY: "console"}
COMMANDER_HEADERS = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "sess-a"}
URL = "/project/unattended"


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT, configs=load_policy(tmp_path / "cfg"))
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


async def _plan(
    client: httpx.AsyncClient,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
    *,
    start: bool,
) -> str:
    body: Any = mission_spec().model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    r = await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201
    assert (await client.post("/missions/M-0001:activate")).status_code == 200
    await client.post("/missions/M-0001/seat:claim", headers=COMMANDER_HEADERS)
    plan = {"op": "plan", "tasks": [draft("only")], "ends_in_minutes": 360}
    r = await client.post(URL, json=plan, headers=COMMANDER_HEADERS)
    approval = str(r.json()["approval"])
    if start:
        yes = {"approved": True, "consent": {"channel": "console"}}
        await client.post(f"/approvals/{approval}:resolve", json=yes, headers=CONSOLE_HEADERS)
        assert await settle() == 2  # the start and the one submission
    return approval


def _budget(pct: float, reason: str = "the user asked") -> dict[str, Any]:
    return {"op": "budget", "budget_pct": pct, "reason": reason}


async def _status(client: httpx.AsyncClient) -> StatusView:
    return StatusView.model_validate((await client.get("/status")).json())


async def test_a_budget_change_takes_effect_at_once_without_a_card(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    await _plan(client, clock, settle, start=True)
    r = await client.post(URL, json=_budget(35), headers=COMMANDER_HEADERS)
    assert r.status_code == 200, r.text
    assert (r.json()["type"], r.json()["status"]) == ("unattended.budget_changed", "active")
    assert "card" not in r.json()
    view = (await _status(client)).unattended
    assert view is not None and view.budget_pct == 35
    assert not (await _status(client)).pending_approvals  # no card was needed
    assert kernel.state.unattended is not None and kernel.state.unattended.baseline
    r = await client.post(URL, json=_budget(35), headers=COMMANDER_HEADERS)
    assert r.status_code in {422, 409}  # already 35: nothing to change
    assert "already" in json.dumps(r.json())


async def test_the_started_run_records_each_pools_starting_point(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    await _plan(client, clock, settle, start=True)
    started = [e for e in kernel.events() if e.type is EventType.UNATTENDED_STARTED]
    assert set(UnattendedStarted.model_validate(started[0].payload).baseline) == set(Vendor)
    assert kernel.state.unattended is not None
    assert set(kernel.state.unattended.baseline) == set(Vendor)


async def test_every_change_is_recorded_with_time_old_and_new_value_and_reason(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    await _plan(client, clock, settle, start=True)
    clock.advance(timedelta(minutes=30))
    r = await client.post(URL, json=_budget(40, "work is going well"), headers=COMMANDER_HEADERS)
    assert r.status_code == 200, r.text
    clock.advance(timedelta(minutes=10))
    r = await client.post(URL, json=_budget(25, "back off"), headers=COMMANDER_HEADERS)
    assert r.status_code == 200, r.text
    changes = [e for e in kernel.events() if e.type is EventType.UNATTENDED_BUDGET_CHANGED]
    first = UnattendedBudgetChanged.model_validate(changes[0].payload)
    assert (first.previous_pct, first.budget_pct, first.reason) == (20, 40, "work is going well")
    assert first.requested_by is None and first.card is None and first.at is not None
    assert not (await _status(client)).pending_approvals  # no card, ever
    run = kernel.state.unattended
    assert run is not None
    assert [(c.previous_pct, c.budget_pct, c.reason) for c in run.budget_changes] == [
        (20, 40, "work is going well"),
        (40, 25, "back off"),
    ]
    assert run.budget_changes[1].at == first.at + timedelta(minutes=10)
    assert replay(list(kernel.events())) == kernel.state


async def test_a_planned_run_can_change_its_budget_too(
    client: httpx.AsyncClient, clock: ManualClock, settle: Callable[[], Awaitable[int]]
) -> None:
    await _plan(client, clock, settle, start=False)
    r = await client.post(URL, json=_budget(10), headers=COMMANDER_HEADERS)
    assert r.status_code == 200 and r.json()["status"] == "planned"
    view = (await _status(client)).unattended
    assert view is not None and view.budget_pct == 10
    # Before the run starts the change is part of the plan, not a change during the run.
    assert view.approval and not [
        e for e in (await _status(client)).pending_approvals if e.kind == "night_budget"
    ]


async def test_the_budget_of_an_ended_or_missing_run_cannot_change(
    client: httpx.AsyncClient, clock: ManualClock, settle: Callable[[], Awaitable[int]]
) -> None:
    r = await client.post(URL, json=_budget(10), headers=COMMANDER_HEADERS)
    assert r.status_code == 409 and "no unattended plan" in json.dumps(r.json())
    await _plan(client, clock, settle, start=True)
    assert (await client.post(URL, json={"op": "end"}, headers=CONSOLE_HEADERS)).status_code == 200
    r = await client.post(URL, json=_budget(10), headers=COMMANDER_HEADERS)
    assert r.status_code == 409
    text = json.dumps(r.json())
    assert "has ended" in text and "Plan a new run" in text  # the reason and the next step
    assert not (await _status(client)).pending_approvals
