"""Replays of sanitized ACP fixtures through the agy driver (EXE-01, EXE-04, EXE-09)."""

import json
from datetime import UTC, datetime
from pathlib import Path

from agy_support import SESSION_ID, FakeAgy, collect, fixture, make_spec, running
from orchestra.drivers.base import (
    ErrorEvent,
    ExecutionError,
    Progress,
    QuotaWindow,
    RateLimitError,
    Session,
    SessionStarted,
    TokenUsage,
    ToolStep,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)


async def test_multi_turn_conversation_produces_the_expected_event_sequence(
    tmp_path: Path,
) -> None:
    fake = FakeAgy(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        first = await driver.send(session, TurnInput(text="one"))
        events1 = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        second = await driver.send(session, TurnInput(text="two"))
        events2 = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

    expected_session = Session(id=SESSION_ID)
    assert session == expected_session
    assert [e.kind for e in events1] == [
        "session.started",
        "turn.started",
        "progress",
        "turn.completed",
    ]
    assert events1[0] == SessionStarted(session=expected_session)
    assert events1[1] == TurnStarted(turn=first)
    assert events1[2] == Progress(turn=first, text="one")
    done1 = events1[3]
    assert isinstance(done1, TurnCompleted)
    assert (done1.turn, done1.text) == (first, "one\n")
    assert done1.usage == TokenUsage(input_tokens=11860, cached_input_tokens=0, output_tokens=2)

    assert [e.kind for e in events2] == ["turn.started", "progress", "turn.completed"]
    done2 = events2[2]
    assert isinstance(done2, TurnCompleted)
    assert done2.turn == second
    assert done2.usage == TokenUsage(
        input_tokens=2127 + 9811, cached_input_tokens=9811, output_tokens=2
    )


async def test_tool_turn_emits_tool_steps_and_per_turn_usage(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="use tool"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

    assert [e.kind for e in events] == [
        "session.started",
        "turn.started",
        "progress",
        "tool_step",
        "tool_step",
        "progress",
        "turn.completed",
    ]
    assert events[2] == Progress(turn=turn, text="First I run the command.")
    assert events[3] == ToolStep(turn=turn, name="run_command", summary="ping -n 2 127.0.0.1")
    assert events[4] == ToolStep(turn=turn, name="call_mcp_tool", summary="orchestra.whoami")
    assert events[5] == Progress(turn=turn, text="DONE")
    done = events[6]
    assert isinstance(done, TurnCompleted)
    assert done.text == "First I run the command.\nDONE\n"
    assert done.usage == TokenUsage(
        input_tokens=2400 + 21800, cached_input_tokens=21800, output_tokens=15
    )


async def test_cancel_and_continue_keeps_session_usable(tmp_path: Path) -> None:
    cc = fixture("cancel_continue")
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        contains="essay",
        updates=cc["cancelled_turn"]["updates"],
        wait_cancel=True,
        cancel_result=cc["cancelled_turn"]["cancel_result"],
    )
    fake.add_prompt(contains="ALIVE", **cc["next_turn"])
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        pid_before = driver.process_pid(session)
        t1 = await driver.send(session, TurnInput(text="Write an essay"))
        await collect(driver, session, lambda e: isinstance(e, Progress))
        await driver.interrupt(session, t1)
        assert driver.process_pid(session) == pid_before

        t2 = await driver.send(session, TurnInput(text="Reply ALIVE"))
        events2 = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

    assert [e.kind for e in events2] == ["turn.started", "progress", "turn.completed"]
    done2 = events2[-1]
    assert isinstance(done2, TurnCompleted)
    assert done2.turn == t2
    assert done2.text == "ALIVE\n"


async def test_resume_loads_session_across_process_restart(tmp_path: Path) -> None:
    res = fixture("resume")
    fake = FakeAgy(tmp_path)
    fake.add_rpc(method="session/load", result=res["session_load"])
    fake.add_prompt(contains="codeword", **res["recalled_turn"])
    async with running(fake, tmp_path) as driver:
        session = await driver.resume(SESSION_ID, make_spec(tmp_path))
        assert session == Session(id=SESSION_ID)
        await driver.send(session, TurnInput(text="What was the codeword?"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

    assert events[0] == SessionStarted(session=Session(id=SESSION_ID))
    done = events[-1]
    assert isinstance(done, TurnCompleted)
    assert done.text == "MANGO\n"
    assert len(fake.methods("session/load", expect=1)) == 1


async def test_errors_and_quota_are_decoded_from_fixtures(tmp_path: Path) -> None:
    errs = fixture("errors")
    fake = FakeAgy(tmp_path)
    fake.add_prompt(contains="rl", error=errs["rate_limit_dated"])
    fake.add_prompt(contains="tr", error=errs["transient"])
    fake.add_prompt(contains="fa", error=errs["fatal"])
    fake.usage = {"stdout": json_dumps(fixture("usage"))}
    async with running(fake, tmp_path) as driver:
        reading = await driver.read_quota()
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="rl"))
        ev_rl = await collect(driver, session, lambda e: isinstance(e, ErrorEvent))
        await driver.send(session, TurnInput(text="tr"))
        ev_tr = await collect(driver, session, lambda e: isinstance(e, ErrorEvent))
        await driver.send(session, TurnInput(text="fa"))
        ev_fa = await collect(driver, session, lambda e: isinstance(e, ErrorEvent))

    assert isinstance(ev_rl[-1], ErrorEvent)
    assert isinstance(ev_rl[-1].error, RateLimitError)
    assert isinstance(ev_tr[-1], ErrorEvent)
    assert isinstance(ev_tr[-1].error, ExecutionError) and ev_tr[-1].error.category == "transient"
    assert isinstance(ev_fa[-1], ErrorEvent)
    assert isinstance(ev_fa[-1].error, ExecutionError) and ev_fa[-1].error.category == "fatal"

    assert reading.windows == (
        QuotaWindow(
            name="weekly",
            used_percent=3.1,
            resets_at=datetime(2026, 12, 14, 4, 40, 13, tzinfo=UTC),
        ),
        QuotaWindow(
            name="five_hour",
            used_percent=7.8,
            resets_at=datetime(2026, 12, 8, 7, 15, 9, tzinfo=UTC),
        ),
    )


def json_dumps(obj: object) -> str:
    return json.dumps(obj)
