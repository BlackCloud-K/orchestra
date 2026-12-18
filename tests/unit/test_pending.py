"""Which events a brain has not seen, and when a long poll returns (MCP-04, MCP-05, CHT-10)."""

import asyncio
from datetime import datetime, timedelta

from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.pending import (
    MAX_LINES,
    Viewer,
    WakeHub,
    decide_wake,
    describe_event,
    is_quiet,
    is_relevant,
    summarize,
)
from orchestra.kernel.reducers import KernelState, initial_state
from orchestra.kernel.reducers.state import IntegrationStatus, TaskRecord, TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Actor, BrainActor, Event, EventType
from orchestra.schemas.payloads import (
    BranchHandedOver,
    InterruptReason,
    MissionActivated,
    Payload,
    RelayForwarded,
    SeatClaimed,
    SessionIdentity,
    TaskBlocked,
    TaskFailed,
    TaskInterrupted,
    TaskProgress,
    TaskVerified,
    typed_draft,
)

from support import COMMANDER, COMMANDER_ID, KERNEL, TOKEN, TS, USER, Run, task_spec

WINDOW = timedelta(minutes=3)
HOLDER = Viewer(brain=(Vendor.CLAUDE, "sess-a"))
ADVISOR = Viewer(brain=(Vendor.AGY, "conv-b"))
USER_VIEW = Viewer()


def event(
    payload: Payload,
    seq: int = 10,
    *,
    actor: Actor = KERNEL,
    at: datetime = TS,
    branch: str = "B-01",
) -> Event:
    draft = typed_draft(payload, actor=actor, mission="M-0001", branch=branch)
    return Event.commit(draft, seq=seq, id=encode_ulid(seq), ts=at)


def held_state() -> Run:
    run = Run()
    run.mission(seat=False)
    run.do(SeatClaimed(holder=COMMANDER_ID, token_sha256=TOKEN), actor=COMMANDER)
    return run


def verified(seq: int = 10, *, at: datetime = TS) -> Event:
    return event(TaskVerified(task="T-0001"), seq, at=at)


def test_only_notable_events_are_relevant() -> None:
    state = held_state().state
    assert is_relevant(verified(), state, HOLDER, None)
    assert not is_relevant(event(TaskProgress(task="T-0001", text="x")), state, HOLDER, None)
    assert not is_relevant(event(MissionActivated()), state, HOLDER, None)


def test_the_mission_filter_applies_except_to_global_events() -> None:
    state = held_state().state
    assert is_relevant(verified(), state, HOLDER, "M-0001")
    assert not is_relevant(verified(), state, HOLDER, "M-0002")


def test_a_session_does_not_see_what_it_did_itself() -> None:
    state = held_state().state
    mine = BrainActor(vendor=Vendor.CLAUDE, session="sess-a")
    assert not is_relevant(event(TaskVerified(task="T-0001"), actor=mine), state, HOLDER, None)
    assert is_relevant(event(TaskVerified(task="T-0001"), actor=mine), state, ADVISOR, None)


def test_a_relay_goes_to_the_owner_of_its_branch_and_to_the_user_entries() -> None:
    run = held_state()
    relay = event(RelayForwarded(text="exactly this", source_entry="console"), actor=USER)
    assert is_relevant(relay, run.state, HOLDER, None)  # the seat holder owns B-01
    assert not is_relevant(relay, run.state, ADVISOR, None)
    assert is_relevant(relay, run.state, USER_VIEW, None)
    elsewhere = event(RelayForwarded(text="x", source_entry="cli"), actor=USER, branch="B-09")
    assert not is_relevant(elsewhere, run.state, HOLDER, None)  # no such branch
    unknown_mission = elsewhere.model_copy(update={"mission": "M-0042"})
    assert not is_relevant(unknown_mission, run.state, HOLDER, None)


def test_a_relay_follows_a_handed_over_branch() -> None:
    run = held_state()
    agy = SessionIdentity(entry="agy", harness=Vendor.AGY, session_key="conv-b")
    run.do(BranchHandedOver(to=agy, user_quote="yours"), actor=COMMANDER, branch="B-01")
    relay = event(RelayForwarded(text="x", source_entry="cli"), actor=USER)
    assert is_relevant(relay, run.state, ADVISOR, None)
    assert not is_relevant(relay, run.state, HOLDER, None)


def test_urgent_events_wake_at_once() -> None:
    urgent = [
        event(TaskFailed(task="T-0001", reason="boom")),
        event(TaskBlocked(task="T-0001", questions=("which file?",))),
    ]
    for e in urgent:
        assert decide_wake([e], TS, WINDOW).ready
    mixed = [verified(10), urgent[0]]
    assert decide_wake(mixed, TS, WINDOW).ready


def test_ordinary_events_wait_for_the_window_and_then_come_together() -> None:
    first = verified(10, at=TS)
    second = verified(11, at=TS + timedelta(seconds=50))
    nothing = decide_wake([], TS, WINDOW)
    assert (nothing.ready, nothing.wait) == (False, None)
    early = decide_wake([first, second], TS + timedelta(seconds=60), WINDOW)
    assert not early.ready
    assert early.wait == timedelta(seconds=120)  # counted from the oldest
    assert decide_wake([first, second], TS + WINDOW, WINDOW).ready  # exactly at the window
    assert decide_wake([first, second], TS + WINDOW + timedelta(hours=1), WINDOW).ready


def test_summary_lines_describe_the_events() -> None:
    relay = event(RelayForwarded(text="  keep\n spaces  ", source_entry="console"), 11)
    lines = {
        describe_event(event(TaskBlocked(task="T-0001", questions=("a?", "b?")), 12)): (
            "#12 T-0001 is blocked and asks: a?; b?"
        ),
        describe_event(event(TaskFailed(task="T-0001", reason="boom"), 13)): (
            "#13 task.failed T-0001: boom"
        ),
        describe_event(event(TaskInterrupted(task="T-0001", reason=InterruptReason.TIMEOUT), 14)): (
            "#14 T-0001 was interrupted (timeout)"
        ),
        describe_event(verified(15)): "#15 task.verified T-0001",
        describe_event(relay): "#11 relay for B-01 from console:   keep\n spaces  ",
    }
    for got, want in lines.items():
        assert got == want


def test_a_long_summary_is_cut_with_a_count() -> None:
    many = [verified(seq) for seq in range(10, 10 + MAX_LINES + 5)]
    summary = summarize(9, 99, many)
    assert (summary.after, summary.latest_seq, summary.count) == (9, 99, MAX_LINES + 5)
    assert len(summary.lines) == MAX_LINES
    assert summary.lines[-1] == "... and 6 more events"
    assert not summary.urgent
    assert summarize(9, 9, []).lines == ()


async def test_the_hub_wakes_a_waiter_when_an_event_is_committed() -> None:
    hub = WakeHub()
    changed = hub.current()
    waiter = asyncio.create_task(changed.wait())
    await asyncio.sleep(0)
    assert not waiter.done()
    await hub.on_event(verified(), held_state().state)
    await asyncio.wait_for(waiter, 1)
    assert hub.current() is not changed  # the next waiter gets a fresh signal
    assert not hub.current().is_set()
    assert EventType.TASK_VERIFIED.value == "task.verified"


def _state_with(*records: tuple[str, TaskStatus, IntegrationStatus | None, str]) -> KernelState:
    tasks = {
        tid: TaskRecord(
            spec=task_spec(tid).model_copy(update={"mission": mission}),
            status=status,
            submitted_seq=1,
            integration=integration,
        )
        for tid, status, integration, mission in records
    }
    return initial_state().model_copy(update={"tasks": tasks})


def test_a_mission_is_quiet_when_no_task_is_on_its_way() -> None:
    done = ("T-0001", TaskStatus.VERIFIED, IntegrationStatus.MERGED, "M-0001")
    assert is_quiet(_state_with(done), "M-0001")
    assert is_quiet(_state_with(), "M-0001")
    running = ("T-0002", TaskStatus.RUNNING, None, "M-0001")
    assert not is_quiet(_state_with(done, running), "M-0001")
    merging = ("T-0002", TaskStatus.VERIFIED, IntegrationStatus.REQUESTED, "M-0001")
    assert not is_quiet(_state_with(done, merging), "M-0001")
    elsewhere = ("T-0003", TaskStatus.QUEUED, None, "M-0002")
    assert is_quiet(_state_with(done, elsewhere), "M-0001")  # other missions do not count
    assert not is_quiet(_state_with(done, elsewhere), None)
    waiting = ("T-0004", TaskStatus.BLOCKED, None, "M-0001")  # needs the commander: quiet
    assert is_quiet(_state_with(done, waiting), "M-0001")


def test_ordinary_events_wake_at_once_when_the_mission_is_quiet() -> None:
    first = verified(10, at=TS)
    assert decide_wake([first], TS + timedelta(seconds=1), WINDOW, quiet=True).ready
    assert not decide_wake([first], TS + timedelta(seconds=1), WINDOW).ready
    assert not decide_wake([], TS, WINDOW, quiet=True).ready  # nothing new: keep waiting
