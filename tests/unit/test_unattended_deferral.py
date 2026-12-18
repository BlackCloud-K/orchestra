"""T-055: an unattended run puts what needs the user off until morning, and reports at its end."""

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from effects_support import load_policy, runnable
from orchestra.kernel.api import create_app
from orchestra.kernel.chat import ChatCommands, ChatReporter, describe_source
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.morning_report import NOTHING, morning_report
from orchestra.kernel.redlines import run_end_reason
from orchestra.kernel.reducers import KernelState, RejectCode, check, replay
from orchestra.kernel.reducers.state import (
    STATE_VERSION,
    Deferral,
    TaskRecord,
    TaskStatus,
    UnattendedRun,
)
from orchestra.kernel.scheduler import schedule
from orchestra.kernel.views import unattended_view
from orchestra.schemas.api import (
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    SeatGrant,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    ChatMessage,
    ConsentChannel,
    UnattendedDeferred,
    UnattendedEnded,
    UnattendedEndReason,
    UnattendedPlanned,
    UnattendedStarted,
    UnattendedStatus,
    UserConsent,
)
from orchestra.schemas.spec import Declares
from unattended_support import advance_plan
from unattended_support import draft as plan_draft

from support import COMMANDER, KERNEL, TOKEN, USER, Run, mission_spec, poll_until, task_spec

PORT = 51280
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = UserConsent(channel=ConsentChannel.CONSOLE)
ENDS = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 11, 1, 30, tzinfo=UTC)


def active_run(*, tickets: tuple[str, ...] = ("T-0001",), budget: float = 20) -> Run:
    """A mission with work orders T-0001 and T-0002 (both queued) and an active unattended run."""
    run = Run()
    run.mission()
    run.submit(runnable("T-0001"))
    run.submit(runnable("T-0002"))
    run.do(
        ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan"),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        UnattendedPlanned(approval="A-0001", tickets=tickets, budget_pct=budget, ends_at=ENDS),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE),
        actor=USER,
        mission=None,
    )
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    return run


def with_task(state: KernelState, task: TaskRecord) -> KernelState:
    return state.model_copy(update={"tasks": {**state.tasks, task.spec.id: task}})


def ready_with_redline(state: KernelState, task: str = "T-0001") -> KernelState:
    spec = runnable(task).model_copy(update={"declares": Declares(deletes_data=True)})
    return with_task(state, TaskRecord(spec=spec, status=TaskStatus.READY, submitted_seq=3))


def deferrals(state: KernelState) -> tuple[Deferral, ...]:
    return () if state.unattended is None else state.unattended.deferred


# ---------------------------------------------------------------------------- the reducer


def test_deferral_is_recorded_in_the_run_and_replays() -> None:
    run = active_run()
    run.do(
        UnattendedDeferred(
            approval="A-0001",
            kind="needs_approval",
            at=NOW,
            task="T-0001",
            subject="delete_data",
            reason="deletes data",
        ),
        actor=KERNEL,
        mission=None,
    )
    (item,) = deferrals(run.state)
    assert (item.kind, item.task, item.subject, item.reason, item.at) == (
        "needs_approval",
        "T-0001",
        "delete_data",
        "deletes data",
        NOW,
    )
    assert run.state.unattended is not None
    assert run.state.unattended.status is UnattendedStatus.ACTIVE  # not a failure
    assert replay(run.events) == run.state


def test_only_the_kernel_defers_and_only_while_the_run_is_active() -> None:
    run = active_run()
    put_off = UnattendedDeferred(
        approval="A-0001", kind="budget", task="T-0001", subject="budget", reason="over"
    )
    assert run.reject(put_off, actor=USER, mission=None).code is RejectCode.NOT_AUTHORIZED
    assert run.reject(put_off, actor=COMMANDER, mission=None).code is RejectCode.NOT_AUTHORIZED
    other = put_off.model_copy(update={"approval": "A-0009"})
    assert run.reject(other, actor=KERNEL, mission=None).code is RejectCode.ILLEGAL_TRANSITION
    ghost = put_off.model_copy(update={"task": "T-0099"})
    assert run.reject(ghost, actor=KERNEL, mission=None).code is RejectCode.UNKNOWN_OBJECT
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    assert run.reject(put_off, actor=KERNEL, mission=None).code is RejectCode.ILLEGAL_TRANSITION


def test_the_state_version_moved_for_the_deferral_list() -> None:
    assert STATE_VERSION >= 31


def test_an_older_ended_event_and_run_record_still_load() -> None:
    old = UnattendedEnded.model_validate({"approval": "A-0001", "reason": "expired"})
    assert (old.spent, old.started) == ({}, True)
    record = UnattendedRun.model_validate(
        {
            "status": "active",
            "approval": "A-0001",
            "tickets": ["T-0001"],
            "budget_pct": 20,
            "ends_at": ENDS.isoformat(),
        }
    )
    assert record.deferred == ()
    with pytest.raises(ValidationError):
        UnattendedEnded.model_validate({"approval": "A-0001", "reason": "tired"})


# ---------------------------------------------------------------------------- the status view


def test_the_view_lists_what_was_put_off_and_has_no_end_reason_yet() -> None:
    run = active_run()
    view = unattended_view(run.state)
    assert view is not None
    assert (view.deferred, view.end_reason) == ((), None)
    run.do(
        UnattendedDeferred(
            approval="A-0001",
            kind="needs_approval",
            at=NOW,
            task="T-0001",
            subject="delete_data",
            reason="deletes data",
        ),
        actor=KERNEL,
        mission=None,
    )
    view = unattended_view(run.state)
    assert view is not None
    (item,) = view.deferred
    assert (item.at, item.kind, item.task, item.subject, item.reason) == (
        NOW,
        "needs_approval",
        "T-0001",
        "delete_data",
        "deletes data",
    )
    assert view.end_reason is None
    dumped = view.model_dump(mode="json")
    assert dumped["deferred"][0]["subject"] == "delete_data"
    assert dumped["end_reason"] is None


@pytest.mark.parametrize("reason", ["expired", "budget_exhausted", "plan_complete"])
def test_the_view_keeps_the_end_reason_and_the_list_after_the_end(
    reason: UnattendedEndReason,
) -> None:
    run = active_run()
    run.do(
        UnattendedDeferred(
            approval="A-0001", kind="budget", task="T-0001", subject="budget", reason="over"
        ),
        actor=KERNEL,
        mission=None,
    )
    run.do(UnattendedEnded(approval="A-0001", reason=reason), actor=KERNEL, mission=None)
    view = unattended_view(run.state)
    assert view is not None
    assert view.end_reason == reason
    assert len(view.deferred) == 1
    assert replay(run.events) == run.state


def test_an_early_end_shows_requested() -> None:
    run = active_run()
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    view = unattended_view(run.state)
    assert view is not None
    assert view.end_reason == "requested"
    assert view.deferred == ()


# ---------------------------------------------------------------------------- the scheduler


def test_a_dispatch_that_needs_the_user_is_deferred_not_asked(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    run = active_run()
    state = ready_with_redline(run.state)
    drafts = schedule(state, config, now=NOW)
    assert [d.type for d in drafts] == [EventType.UNATTENDED_DEFERRED]
    put_off = UnattendedDeferred.model_validate(drafts[0].payload)
    assert (put_off.kind, put_off.task, put_off.subject, put_off.at) == (
        "needs_approval",
        "T-0001",
        ApprovalKind.DELETE_DATA.value,
        NOW,
    )
    assert "deletes data" in put_off.reason
    assert not any(d.type is EventType.APPROVAL_REQUESTED for d in drafts)
    assert state.tasks["T-0001"].status is TaskStatus.READY  # not blocked, not failed


def test_a_deferral_is_written_once_and_the_task_goes_on_waiting(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    run = active_run()
    state = ready_with_redline(run.state)
    first = schedule(state, config, now=NOW)
    for draft in first:
        state = replay_draft(state, draft)
    assert len(deferrals(state)) == 1
    assert schedule(state, config, now=NOW) == ()  # nothing more to write; no card either
    assert len(deferrals(state)) == 1


def replay_draft(state: KernelState, draft: Any) -> KernelState:
    return check(state, draft)


def test_without_an_active_run_the_user_is_asked_as_before(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    run = active_run()
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    drafts = schedule(ready_with_redline(run.state), config, now=NOW)
    assert [d.type for d in drafts] == [EventType.APPROVAL_REQUESTED]
    assert drafts[0].payload["kind"] == ApprovalKind.DELETE_DATA.value


def test_a_second_card_in_a_round_keeps_its_own_number(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    run = active_run()
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    state = ready_with_redline(ready_with_redline(run.state, "T-0001"), "T-0002")
    drafts = schedule(state, config, now=NOW)
    numbers = [d.payload["approval"] for d in drafts if d.type is EventType.APPROVAL_REQUESTED]
    assert numbers == ["A-0002", "A-0003"]


def test_a_budget_stop_is_also_on_the_morning_list(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    run = active_run(budget=0.1)  # a small codex work order is expected to use 0.4%
    ready = TaskRecord(
        spec=runnable("T-0001", pin_vendor=Vendor.CODEX), status=TaskStatus.READY, submitted_seq=3
    )
    state = with_task(run.state, ready)
    drafts = schedule(state, config, now=NOW)
    assert [d.type for d in drafts] == [EventType.UNATTENDED_DEFERRED, EventType.TASK_DEFERRED]
    put_off = UnattendedDeferred.model_validate(drafts[0].payload)
    assert (put_off.kind, put_off.subject) == ("budget", "budget")
    assert "op=budget" in put_off.reason
    for draft in drafts:
        state = replay_draft(state, draft)
    again = schedule(state, config, now=NOW)
    assert not any(d.type is EventType.UNATTENDED_DEFERRED for d in again)


# ---------------------------------------------------------------------------- when the run ends


def test_the_run_is_over_when_its_plan_is_done_or_only_the_budget_holds_it() -> None:
    run = active_run(tickets=("T-0001", "T-0002"))
    assert run_end_reason(run.state) is None  # both still queued, nothing recorded
    run.drive("T-0001", TaskStatus.VERIFIED)
    run.drive("T-0002", TaskStatus.FAILED)
    assert run_end_reason(run.state) == "plan_complete"

    held = active_run(tickets=("T-0001",))
    held.drive("T-0001", TaskStatus.READY)
    assert run_end_reason(held.state) is None
    held.do(
        UnattendedDeferred(
            approval="A-0001", kind="budget", task="T-0001", subject="budget", reason="over"
        ),
        actor=KERNEL,
        mission=None,
    )
    assert run_end_reason(held.state) == "budget_exhausted"
    held.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    assert run_end_reason(held.state) is None  # not active


def test_the_kernel_alone_ends_a_run_for_its_own_reasons() -> None:
    for reason in ("expired", "budget_exhausted", "plan_complete"):
        run = active_run()
        ended = UnattendedEnded(approval="A-0001", reason=reason)
        assert run.reject(ended, actor=USER, mission=None).code is RejectCode.NOT_AUTHORIZED
        run.do(ended, actor=KERNEL, mission=None)
        assert run.state.unattended is not None
        assert run.state.unattended.status is UnattendedStatus.ENDED


# ---------------------------------------------------------------------------- the morning report


def report_of(run: Run) -> str:
    described = describe_source(run.events[-1], run.state)
    assert described is not None
    info, text = described
    assert (info.source_type, info.source_seq, info.status) == (
        "unattended.ended",
        run.events[-1].seq,
        "ended",
    )
    assert info.summary == text
    return text


def test_each_end_reason_gets_a_report() -> None:
    expected: dict[UnattendedEndReason, str] = {
        "expired": "到期",
        "requested": "提前结束",
        "budget_exhausted": "预算用完",
        "plan_complete": "计划完成",
    }
    for reason, words in expected.items():
        run = active_run()
        actor = USER if reason == "requested" else KERNEL
        run.do(UnattendedEnded(approval="A-0001", reason=reason), actor=actor, mission=None)
        text = report_of(run)
        assert f"结束原因: {words}" in text


def test_a_run_with_nothing_to_tell_says_so() -> None:
    run = active_run()
    run.do(UnattendedEnded(approval="A-0001", reason="expired"), actor=KERNEL, mission=None)
    text = report_of(run)
    assert NOTHING in text
    assert "仍待审批: 0 项" in text
    assert "额度消耗: 没有记录到消耗" in text


def test_the_report_has_every_section() -> None:
    run = active_run(tickets=("T-0001", "T-0002"))
    run.drive("T-0001", TaskStatus.VERIFIED)
    run.drive("T-0002", TaskStatus.FAILED)
    run.do(
        UnattendedDeferred(
            approval="A-0001",
            kind="needs_approval",
            at=NOW,
            task="T-0001",
            subject="delete_data",
            reason="deletes data",
        ),
        actor=KERNEL,
        mission=None,
    )
    run.do(
        UnattendedDeferred(
            approval="A-0001",
            kind="unplanned_approval",
            at=NOW,
            subject="external_op",
            reason="reach the outside\nworld?",
        ),
        actor=KERNEL,
        mission=None,
    )
    run.do(
        ApprovalRequested(approval="A-0002", kind=ApprovalKind.EXTERNAL_OP, question="q"),
        actor=COMMANDER,
        mission="M-0001",
    )
    run.do(
        UnattendedEnded(
            approval="A-0001", reason="plan_complete", spent={Vendor.CODEX: 3.25, Vendor.CLAUDE: 1}
        ),
        actor=KERNEL,
        mission=None,
    )
    text = report_of(run)
    assert NOTHING not in text
    lines = text.splitlines()
    assert "完成的工单:" in lines and "- T-0001「work T-0001」" in lines
    assert "失败的工单:" in lines
    assert any(line.startswith("- T-0002「work T-0002」: ") for line in lines)
    assert "搁置事项 (不算失败, 留给你处理):" in lines
    assert any(
        "2026-12-11T01:30" in line and "T-0001「work T-0001」" in line and "delete_data" in line
        for line in lines
    )
    assert any("计划外的审批请求" in line and "reach the outside world?" in line for line in lines)
    assert "额度消耗 (自运行开始以来, 占各池周额度): claude 1.0%; codex 3.2%" in lines
    assert "仍待审批: 1 项" in lines


def test_a_plan_withdrawn_before_it_started_is_reported_as_such() -> None:
    run = Run()
    run.mission()
    run.submit(runnable("T-0001"))
    run.do(
        ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan"),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        UnattendedPlanned(approval="A-0001", tickets=("T-0001",), ends_at=ENDS),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        UnattendedEnded(approval="A-0001", reason="requested", started=False),
        actor=USER,
        mission=None,
    )
    assert "没有运行" in report_of(run)


def test_the_text_depends_only_on_the_record() -> None:
    run = active_run()
    run.do(UnattendedEnded(approval="A-0001", reason="expired"), actor=KERNEL, mission=None)
    assert run.state.unattended is not None
    ended = UnattendedEnded.model_validate(run.events[-1].payload)
    once = morning_report(run.state.unattended, ended, run.state)
    assert once == morning_report(run.state.unattended, ended, run.state)
    assert replay(run.events) == run.state


# ---------------------------------------------------------------------------- over HTTP

CONSOLE_HEADERS = {HEADER_ENTRY: "console"}
COMMANDER_HEADERS = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "sess-a"}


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


@pytest.fixture
def settle(kernel: Kernel, tmp_path: Path) -> Callable[[], Awaitable[int]]:
    """What the effect runner does after an approval: start the run, submit the drafts."""
    configs = load_policy(tmp_path / "cfg")

    async def run() -> int:
        return await advance_plan(kernel, configs)

    return run


async def start_run(
    client: httpx.AsyncClient, clock: ManualClock, settle: Callable[[], Awaitable[int]]
) -> dict[str, str]:
    """Two work orders outside any plan (T-0001, T-0002), a plan of one draft (it becomes
    T-0003), approved by the user and started."""
    body: Any = mission_spec().model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001:activate")
    r = await client.post("/missions/M-0001/seat:claim", headers=COMMANDER_HEADERS)
    holder = {**COMMANDER_HEADERS, HEADER_SEAT_TOKEN: SeatGrant.model_validate(r.json()).token}
    for n in (1, 2):
        order: Any = task_spec(f"T-000{n}").model_dump(mode="json", exclude={"id", "branch"})
        assert (await client.post("/tasks", json=order, headers=holder)).status_code == 201
    plan = {"op": "plan", "tasks": [plan_draft("planned")], "ends_in_minutes": 60 * 24 * 7}
    r = await client.post("/project/unattended", json=plan, headers=COMMANDER_HEADERS)
    assert r.status_code == 200, r.text
    resolve = {"approved": True, "consent": {"channel": "console"}}
    r = await client.post(
        f"/approvals/{r.json()['approval']}:resolve", json=resolve, headers=CONSOLE_HEADERS
    )
    assert r.status_code == 200, r.text
    assert await settle() == 2
    return holder


async def test_an_approval_outside_the_plan_is_deferred_not_asked(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    holder = await start_run(client, clock, settle)
    ask = {"kind": "external_op", "question": "May T-0002 reach the network?", "task": "T-0002"}
    before = set(kernel.state.approvals)
    r = await client.post("/missions/M-0001/approvals", json=ask, headers=holder)
    assert r.status_code == 202, r.text
    assert r.json()["deferred"] is True and "approval" not in r.json()
    assert r.json()["receipt"]["type"] == "unattended.deferred"
    assert set(kernel.state.approvals) == before  # no card
    (item,) = deferrals(kernel.state)
    assert (item.kind, item.task, item.subject, item.reason) == (
        "unplanned_approval",
        "T-0002",
        "external_op",
        "May T-0002 reach the network?",
    )
    assert item.at == clock.now()
    # a request without a work order is outside the plan as well
    r = await client.post(
        "/missions/M-0001/approvals",
        json={"kind": "external_op", "question": "anything"},
        headers=holder,
    )
    assert r.status_code == 202
    assert len(deferrals(kernel.state)) == 2
    # a request for a work order of the plan is asked as usual
    ask_plan = {**ask, "task": "T-0003"}
    r = await client.post("/missions/M-0001/approvals", json=ask_plan, headers=holder)
    assert r.status_code == 201, r.text
    assert r.json()["approval"] in kernel.state.approvals


async def test_the_report_is_sent_once_and_survives_a_replay(
    client: httpx.AsyncClient,
    kernel: Kernel,
    clock: ManualClock,
    settle: Callable[[], Awaitable[int]],
) -> None:
    holder = await start_run(client, clock, settle)
    ask = {"kind": "external_op", "question": "outside the plan", "task": "T-0002"}
    await client.post("/missions/M-0001/approvals", json=ask, headers=holder)
    r = await client.post("/project/unattended", json={"op": "end"}, headers=CONSOLE_HEADERS)
    assert r.status_code == 200, r.text
    await poll_until(lambda: len(morning_reports(kernel)) >= 1)
    (message,) = morning_reports(kernel)
    assert "提前结束" in message.text and "outside the plan" in message.text
    assert "搁置事项" in message.text
    ended = next(e for e in kernel.events() if e.type is EventType.UNATTENDED_ENDED)
    assert message.report is not None and message.report.source_seq == ended.seq
    # the same event again (a restart, a replay) writes nothing more
    reporter = ChatReporter(ChatCommands(Commands(kernel)))
    await reporter.on_event(ended, kernel.state)
    assert await reporter.catch_up(kernel.events()) == 0
    assert len(morning_reports(kernel)) == 1
    assert replay(list(kernel.events())) == kernel.state


def morning_reports(kernel: Kernel) -> list[ChatMessage]:
    found = [
        ChatMessage.model_validate(e.payload)
        for e in kernel.events()
        if e.type is EventType.CHAT_MESSAGE
    ]
    return [m for m in found if m.report is not None and m.report.source_type == "unattended.ended"]
