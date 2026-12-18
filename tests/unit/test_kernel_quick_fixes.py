"""T-047: kernel-assigned numbers, fallback routing, seat on approval, submit result, deferral
wakes, completing a mission, and the completion preview."""

from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from effects_support import load_policy, runnable
from orchestra.kernel.api import create_app
from orchestra.kernel.brain_wake import plan_wake
from orchestra.kernel.chat import ChatCommands, ChatReporter
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.pending import Viewer, describe_event, is_relevant
from orchestra.kernel.reducers import RejectCode, replay
from orchestra.kernel.reducers.missions import CLOSED_APPROVAL, mission_completion_impact
from orchestra.kernel.reducers.state import (
    ApprovalStatus,
    KernelState,
    TaskRecord,
    TaskStatus,
    VendorState,
)
from orchestra.kernel.scheduler import schedule
from orchestra.schemas.api import CompletionPreview, CompletionReceipt, TaskReceipt
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventType, KernelActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    MissionCompleted,
    TaskDeferred,
    TaskDispatched,
    typed_draft,
)
from orchestra.schemas.spec import Tier

from support import COMMANDER, TOKEN, TS, Run, mission_spec, task_spec

PORT = 51237
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
NOW = datetime(2026, 1, 1, tzinfo=TS.tzinfo)


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    kernel.subscribe(ChatReporter(ChatCommands(Commands(kernel))).on_event)
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


def body(**over: Any) -> dict[str, Any]:
    data = task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"})
    data.update(over)
    return data


async def start(client: httpx.AsyncClient) -> None:
    await client.post("/missions", json=mission_spec("M-0001").model_dump(mode="json"))
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001:activate")


# ---------------------------------------------------------------------------- 1, 4: numbers


async def test_the_kernel_assigns_the_next_number_and_the_default_branch(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await start(client)
    first = await client.post("/tasks", json=body())
    assert first.status_code == 201, first.text
    receipt = TaskReceipt.model_validate(first.json())
    assert receipt.task == "T-0001" and receipt.status
    assert kernel.state.tasks["T-0001"].spec.branch == "B-01"
    await client.post("/tasks/T-0001:cancel", json={"reason": "x"})
    # A cancelled task's number is not reused.
    again = TaskReceipt.model_validate((await client.post("/tasks", json=body())).json())
    assert again.task == "T-0002"


async def test_a_batch_of_three_gets_three_consecutive_numbers(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await start(client)
    r = await client.post("/tasks:dispatch_batch", json={"tasks": [body(), body(), body()]})
    items = r.json()["items"]
    assert [i["key"] for i in items] == ["T-0001", "T-0002", "T-0003"]
    assert all(i["outcome"]["task"] == i["key"] and i["outcome"]["status"] for i in items)


async def test_a_number_that_exists_is_refused_with_the_way_out(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await start(client)
    await client.post("/tasks", json=body())
    r = await client.post("/tasks", json=body(id="T-0001"))
    assert r.status_code == 409
    assert r.json()["code"] == RejectCode.DUPLICATE.value
    assert "leave 'id' out" in r.json()["hint"]


async def test_the_receipt_says_where_the_order_stands(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await start(client)
    # Nobody schedules in this kernel: the order is not deferred and not running.
    receipt = TaskReceipt.model_validate((await client.post("/tasks", json=body())).json())
    assert receipt.deferred_reason is None and receipt.vendor is None


# ---------------------------------------------------------------------------- 2: fallback


def _ready(
    tmp_path: Path, vendors: dict[Vendor, VendorState], **routing: Any
) -> tuple[KernelState, Any]:
    run = Run()
    run.mission()
    spec = runnable("T-0001")
    spec = spec.model_copy(update={"routing": spec.routing.model_copy(update=routing)})
    state = run.state.model_copy(
        update={
            "tasks": {spec.id: TaskRecord(spec=spec, status=TaskStatus.READY, submitted_seq=7)},
            "vendors": vendors,
        }
    )
    return state, load_policy(tmp_path)


PAUSED = VendorState(paused_until=NOW, resume_at=NOW)


def test_a_codex_task_goes_to_the_first_fallback_when_codex_has_no_quota(tmp_path: Path) -> None:
    state, configs = _ready(tmp_path, {Vendor.CODEX: PAUSED})
    (draft,) = schedule(state, configs)
    route = TaskDispatched.model_validate(draft.payload)
    assert route.vendor is Vendor.CLAUDE
    assert "primary executor codex" in route.reason and "fallback claude" in route.reason


def test_the_second_fallback_takes_it_when_the_first_has_none_either(tmp_path: Path) -> None:
    state, configs = _ready(tmp_path, {Vendor.CODEX: PAUSED, Vendor.CLAUDE: PAUSED})
    (draft,) = schedule(state, configs)
    assert TaskDispatched.model_validate(draft.payload).vendor is Vendor.AGY


def test_the_order_is_deferred_with_every_reason_when_no_candidate_can_take_it(
    tmp_path: Path,
) -> None:
    paused = {Vendor.CODEX: PAUSED, Vendor.CLAUDE: PAUSED, Vendor.AGY: PAUSED}
    state, configs = _ready(tmp_path, paused)
    (draft,) = schedule(state, configs)
    reason = TaskDeferred.model_validate(draft.payload).reason
    assert all(f"{vendor} hit its usage limit" in reason for vendor in ("codex", "claude", "agy"))


def test_a_pinned_order_never_changes_vendor(tmp_path: Path) -> None:
    state, configs = _ready(tmp_path, {Vendor.CODEX: PAUSED}, pin_vendor=Vendor.CODEX)
    (draft,) = schedule(state, configs)
    assert draft.type is EventType.TASK_DEFERRED
    assert "codex" in TaskDeferred.model_validate(draft.payload).reason


def test_the_tier_bounds_hold_on_the_fallback_vendors_ladder(tmp_path: Path) -> None:
    state, configs = _ready(tmp_path, {Vendor.CODEX: PAUSED}, max_tier=Tier.LOW)
    (draft,) = schedule(state, configs)
    route = TaskDispatched.model_validate(draft.payload)
    assert route.vendor is Vendor.CLAUDE and "haiku" in route.reason


# ---------------------------------------------------------------------------- 5: deferral wake


def _deferred_event(*, repeat: bool, seq: int = 10) -> Event:
    draft = typed_draft(
        TaskDeferred(task="T-0001", reason="codex is paused", repeat=repeat),
        actor=KernelActor(),
        mission="M-0001",
        branch="B-01",
    )
    return Event.commit(draft, seq=seq, id=encode_ulid(seq), ts=TS)


def test_a_deferral_wakes_the_commander_once_and_not_again_for_the_same_reason(
    tmp_path: Path,
) -> None:
    state, configs = _ready(tmp_path, {Vendor.CODEX: PAUSED}, pin_vendor=Vendor.CODEX)
    (first,) = schedule(state, configs)
    assert TaskDeferred.model_validate(first.payload).repeat is False
    reason = TaskDeferred.model_validate(first.payload).reason
    # Made ready again later (a retry): the reason is the same, so the event says so.
    record = state.tasks["T-0001"].model_copy(update={"last_deferred_reason": reason})
    state = state.model_copy(update={"tasks": {"T-0001": record}})
    (again,) = schedule(state, configs)
    assert TaskDeferred.model_validate(again.payload).repeat is True

    viewer = Viewer(brain=(Vendor.CLAUDE, "s"))
    assert is_relevant(_deferred_event(repeat=False), state, viewer, "M-0001")
    assert not is_relevant(_deferred_event(repeat=True), state, viewer, "M-0001")
    assert "codex is paused" in describe_event(_deferred_event(repeat=False))


# ---------------------------------------------------------------------------- 3: seat


async def test_the_proposer_holds_the_seat_of_the_mission_it_proposed(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    mcp = {
        **AUTH,
        "X-Orchestra-Entry": "mcp",
        "X-Orchestra-Vendor": "claude",
        "X-Orchestra-Session": "sess-brain-1",
    }
    proposal = {
        "title": "Build X",
        "mode": "collab",
        "commander": {"brain": "claude", "model": "opus"},
        "goal": "g",
        "success_criteria": ["ok"],
        "budget": {"claude_weekly_pct": 20, "codex_weekly_pct": 10, "agy_weekly_pct": 5},
    }
    # Ask mode: the proposal goes through approval (auto would create it directly, T-048).
    console = {**AUTH, "X-Orchestra-Entry": "console"}
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=console)
    created = (await client.post("/mission-proposals", json=proposal, headers=mcp)).json()
    approval = created["approval"]
    question = kernel.state.approvals[approval].question
    r = await client.post(
        f"/approvals/{approval}:resolve",
        json={"approved": True, "consent": {"channel": "console", "question": question}},
        headers={**AUTH, "X-Orchestra-Entry": "console"},
    )
    assert r.status_code == 200, r.text
    seat = kernel.state.missions["M-0001"].seat
    assert seat is not None and seat.holder.session_key == "sess-brain-1"
    events = list(kernel.events())
    grant = next(e for e in events if e.type is EventType.SEAT_TRANSFERRED)
    assert grant.payload["approval"] == approval
    assert "你的提议已批准" in describe_event(grant) and "M-0001" in describe_event(grant)
    # A hosted brain holding it is woken with that line.
    assert state_has_wake_for_grant(kernel, grant)


def state_has_wake_for_grant(kernel: Kernel, grant: Event) -> bool:
    # The brain is not hosted here, so build the held state the way a hosted one would look.
    state = kernel.state
    mission = state.missions["M-0001"]
    holder = mission.seat.holder.model_copy(update={"entry": "chat"}) if mission.seat else None
    assert holder is not None
    seat = mission.seat.model_copy(update={"holder": holder}) if mission.seat else None
    hosted = state.model_copy(
        update={"missions": {"M-0001": mission.model_copy(update={"seat": seat})}}
    )
    patched = grant.model_copy(
        update={"payload": {**grant.payload, "to": holder.model_dump(mode="json")}}
    )
    batch, _ = plan_wake(
        hosted,
        [patched],
        vendor=Vendor.CLAUDE,
        session_id="sess-brain-1",
        now=patched.ts + timedelta(minutes=5),
        settle=timedelta(seconds=5),
        max_hold=timedelta(seconds=30),
        cursors={},
    )
    return batch is not None and patched in batch.events


# ---------------------------------------------------------------------------- 6: completing


def test_each_class_of_unstarted_order_is_withdrawn_and_never_dispatched() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0099"))  # stays submitted; the one that waits for it needs it to exist
    classes = {
        "T-0099": TaskStatus.SUBMITTED,
        "T-0002": TaskStatus.READY,
        "T-0003": TaskStatus.INTERRUPTED,
        "T-0004": TaskStatus.PAUSED_QUOTA,
        "T-0005": TaskStatus.BLOCKED,
        "T-0006": TaskStatus.WAITING_DEPS,
    }
    for task, target in classes.items():
        if task == "T-0099":
            continue
        upstream = ("T-0099",) if target is TaskStatus.WAITING_DEPS else ()
        run.submit(task_spec(task, upstream=upstream))
        run.drive(task, target, approval=target is TaskStatus.BLOCKED)
    impact = mission_completion_impact(run.state, "M-0001")
    assert set(impact.withdrawn) == set(classes) and not impact.blocking
    assert impact.closed_approvals  # the approval that blocks T-0005
    seq = run.state.seq
    run.do(MissionCompleted())
    assert run.state.seq == seq + 1
    for task in classes:
        assert run.status(task) is TaskStatus.CANCELLED
    approval = next(iter(run.state.approvals.values()))
    assert approval.status is ApprovalStatus.REJECTED
    assert approval.closed_reason == CLOSED_APPROVAL
    assert run.state.active_missions == ()


def test_the_scheduler_plans_nothing_for_a_mission_that_is_not_active(tmp_path: Path) -> None:
    state, configs = _ready(tmp_path, {})
    mission = state.missions["M-0001"].model_copy(
        update={"status": state.missions["M-0001"].status.__class__.PAUSED}
    )
    paused = state.model_copy(update={"missions": {"M-0001": mission}})
    assert schedule(paused, configs) == ()


def test_approvals_about_something_else_stay_open_when_a_mission_completes() -> None:
    run = Run()
    run.mission()
    run.do(
        ApprovalRequested(approval="A-0001", kind=ApprovalKind.OTHER, question="a work question?"),
        actor=COMMANDER,
    )
    assert mission_completion_impact(run.state, "M-0001").closed_approvals == ("A-0001",)
    state = run.state
    proposal = state.approvals["A-0001"].model_copy(update={"kind": ApprovalKind.REPO_INIT})
    state = state.model_copy(update={"approvals": {"A-0001": proposal}})
    assert mission_completion_impact(state, "M-0001").closed_approvals == ()


def test_replaying_a_log_from_before_gives_the_same_state() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.do(MissionCompleted())
    again = replay(run.events)
    assert again.model_dump_json() == run.state.model_dump_json()


# ---------------------------------------------------------------------------- the preview


async def test_the_preview_matches_what_completing_does(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await start(client)
    await client.post("/tasks", json=body())
    await client.post("/tasks", json=body())
    preview = CompletionPreview.model_validate(
        (await client.get("/missions/M-0001/completion-preview")).json()
    )
    assert [t.id for t in preview.withdrawn] == ["T-0001", "T-0002"] and not preview.blocking
    done = await client.post(
        "/missions/M-0001:complete",
        json={
            "expected_impact": {
                "withdrawn_tasks": [t.id for t in preview.withdrawn],
                "closed_approvals": [a.id for a in preview.closed_approvals],
            }
        },
    )
    assert done.status_code == 200, done.text
    receipt = CompletionReceipt.model_validate(done.json())
    assert list(receipt.withdrawn_tasks) == [t.id for t in preview.withdrawn]
    assert all(
        kernel.state.tasks[t].status is TaskStatus.CANCELLED for t in receipt.withdrawn_tasks
    )


async def test_a_stale_preview_is_refused_with_the_fresh_impact(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await start(client)
    await client.post("/tasks", json=body())
    r = await client.post(
        "/missions/M-0001:complete",
        json={"expected_impact": {"withdrawn_tasks": [], "closed_approvals": []}},
    )
    assert r.status_code == 409
    assert r.json()["code"] == RejectCode.STALE_STATE.value and "T-0001" in r.json()["reason"]
    assert kernel.state.missions["M-0001"].status.value == "active"
    assert EventType.MISSION_COMPLETED not in {e.type for e in kernel.events()}
