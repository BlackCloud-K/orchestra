"""T-156: a member steer is confirmed by the CLI's ``command_lifecycle`` receipt.

The fake CLI only logs what it receives; the receipts and results of the recorded timing
(Claude Code 2.1.339) are fed to the driver by hand, in the order the real CLI sent them.
"""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from claude_support import FakeClaude, await_until, collect, fixture, make_spec, running
from orchestra.drivers.base import (
    Progress,
    Session,
    Turn,
    TurnCompleted,
    TurnInput,
)
from orchestra.drivers.claude import ClaudeDriver
from orchestra.drivers.claude.driver import ClaudeSteerUnconfirmedError
from orchestra.drivers.claude.protocol import StreamEvent, user_message

Json = dict[str, Any]


def feed(driver: ClaudeDriver, session: Session, message: Json) -> None:
    """Hand one CLI output line to the driver as if the process had printed it."""
    state = driver._state(session)  # pyright: ignore[reportPrivateUsage]
    assert state.proc is not None
    driver._on_message(state, state.proc, message)  # pyright: ignore[reportPrivateUsage]


def lifecycle(command: str, state: str) -> Json:
    return {"type": "command_lifecycle", "command_uuid": command, "state": state}


def text(words: str) -> Json:
    return {"type": "assistant", "message": {"content": [{"type": "text", "text": words}]}}


def result(words: str) -> Json:
    return {**fixture("normal_turn")["result"], "result": words}


def scenario(tmp_path: Path) -> FakeClaude:
    fake = FakeClaude(tmp_path)
    fake.add("user", contains="slow", times=1, emit=[fixture("normal_turn")["init"]])
    return fake


def uuids(fake: FakeClaude, expect: int) -> list[str]:
    fake.user_texts(expect)
    return [m["uuid"] for m in fake.received() if m.get("type") == "user"]


async def steer_in_background(
    driver: ClaudeDriver, fake: FakeClaude, session: Session, turn: Turn
) -> tuple[asyncio.Task[bool], str]:
    task = asyncio.create_task(driver.steer(session, turn, TurnInput(text="also BANANA")))
    ids = await asyncio.to_thread(uuids, fake, 2)
    return task, ids[1]


async def test_every_message_carries_a_uuid(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="run slow thing"))
        assert len(uuids(fake, 1)[0]) > 8


async def test_steer_is_confirmed_by_the_queued_receipt(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        feed(driver, session, lifecycle(uuids(fake, 1)[0], "queued"))
        task, command = await steer_in_background(driver, fake, session, turn)
        await asyncio.sleep(0)
        assert not task.done()
        feed(driver, session, lifecycle(command, "queued"))
        assert await asyncio.wait_for(task, 5) is True


async def test_steer_without_a_receipt_is_unknown_and_not_resent(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True, steer_receipt_timeout=0.2) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        # An older CLI: no receipt for either message.
        with pytest.raises(ClaudeSteerUnconfirmedError, match="did not acknowledge"):
            await driver.steer(session, turn, TurnInput(text="also BANANA"))
        assert fake.user_texts(2) == ["run slow thing", "also BANANA"]
        # The unacknowledged message must not keep the turn open.
        feed(driver, session, result("ok"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        assert isinstance(events[-1], TurnCompleted)


async def test_result_waits_for_a_queued_steer_and_the_turn_ends_on_the_last_result(
    tmp_path: Path,
) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        first = uuids(fake, 1)[0]
        feed(driver, session, lifecycle(first, "queued"))
        feed(driver, session, lifecycle(first, "started"))
        task, steer_id = await steer_in_background(driver, fake, session, turn)
        feed(driver, session, lifecycle(steer_id, "queued"))
        assert await task is True
        # The answer ends before the CLI looks at the added message: first result.
        feed(driver, session, text("FIRST"))
        feed(driver, session, lifecycle(first, "completed"))
        feed(driver, session, result("FIRST"))
        # The CLI then runs the queued message in the same turn.
        feed(driver, session, lifecycle(steer_id, "started"))
        feed(driver, session, text("SECOND BANANA"))
        feed(driver, session, result("SECOND BANANA"))
        feed(driver, session, lifecycle(steer_id, "completed"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        done = events[-1]
        assert isinstance(done, TurnCompleted)
        # Live probe D (2026-12-15): the second run may answer only the addition, so the
        # turn's answer keeps the first one too.
        assert done.text == "FIRST\n\nSECOND BANANA"
        progress = [e.text for e in events if isinstance(e, Progress)]
        assert progress == ["FIRST", "\n\n", "SECOND BANANA"]
        assert sum(isinstance(e, TurnCompleted) for e in events) == 1


async def test_a_held_result_ends_the_turn_when_the_queued_steer_never_starts(
    tmp_path: Path,
) -> None:
    """The CLI acknowledged the steer but never ran it: the turn must not hang."""
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True, steer_start_timeout=0.2) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        task, steer_id = await steer_in_background(driver, fake, session, turn)
        feed(driver, session, lifecycle(steer_id, "queued"))
        assert await task is True
        feed(driver, session, text("ONLY"))
        feed(driver, session, result("ONLY"))
        state = driver._state(session)  # pyright: ignore[reportPrivateUsage]
        assert state.active is not None
        assert await await_until(lambda: state.active is None)
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        assert isinstance(events[-1], TurnCompleted)
        assert events[-1].text == "ONLY"


async def test_a_merged_steer_ends_with_the_single_result(tmp_path: Path) -> None:
    """Recorded timing: queued, started at a tool boundary, one result, both completed."""
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        first = uuids(fake, 1)[0]
        feed(driver, session, lifecycle(first, "started"))
        task, steer_id = await steer_in_background(driver, fake, session, turn)
        feed(driver, session, lifecycle(steer_id, "queued"))
        feed(driver, session, lifecycle(steer_id, "started"))
        assert await task is True
        feed(driver, session, text("DONE BANANA"))
        feed(driver, session, result("DONE BANANA"))
        feed(driver, session, lifecycle(first, "completed"))
        feed(driver, session, lifecycle(steer_id, "completed"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        assert isinstance(events[-1], TurnCompleted)
        assert events[-1].text == "DONE BANANA"


async def test_a_result_before_the_completed_receipt_is_held_until_it_comes(
    tmp_path: Path,
) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        task, steer_id = await steer_in_background(driver, fake, session, turn)
        feed(driver, session, lifecycle(steer_id, "queued"))
        assert await task is True
        feed(driver, session, result("ALL"))
        state = driver._state(session)  # pyright: ignore[reportPrivateUsage]
        assert state.active is not None  # still open: the steer has not completed
        feed(driver, session, lifecycle(steer_id, "completed"))
        assert state.active is None
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        assert isinstance(events[-1], TurnCompleted)


async def test_interrupt_does_not_wait_for_a_queued_steer(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        task, steer_id = await steer_in_background(driver, fake, session, turn)
        feed(driver, session, lifecycle(steer_id, "queued"))
        assert await task is True
        feed(driver, session, result("FIRST"))  # held behind the queued steer
        state = driver._state(session)  # pyright: ignore[reportPrivateUsage]
        assert state.active is not None
        await asyncio.wait_for(driver.interrupt(session, turn), 5)
        assert state.active is None
        assert await await_until(lambda: not state.queue.empty())


async def test_cli_without_receipts_keeps_the_written_behaviour(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path) as driver:  # not a member session
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        assert await driver.steer(session, turn, TurnInput(text="also BANANA")) is True
        feed(driver, session, result("done"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        assert isinstance(events[-1], TurnCompleted)


def test_user_message_uuid_is_optional() -> None:
    assert "uuid" not in user_message("hi")
    assert user_message("hi", uuid="u-1")["uuid"] == "u-1"


def test_message_delta_without_a_type_is_a_valid_stream_event() -> None:
    event = StreamEvent.model_validate(
        {
            "type": "stream_event",
            "event": {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
        }
    )
    assert event.event.delta is not None
    assert event.event.delta.type is None
