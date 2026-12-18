"""T-185: several steers keep every answer, and a late answer never ends a later turn.

Receipts and results are fed to the driver by hand, in the order the CLI would send them
(see ``test_claude_steer_receipts.py``).
"""

import asyncio
from pathlib import Path

import pytest
from test_claude_steer_receipts import feed, lifecycle, result, text, uuids

from claude_support import FakeClaude, await_until, collect, fixture, make_spec, running
from orchestra.drivers.base import Progress, Session, Turn, TurnCompleted, TurnInput
from orchestra.drivers.claude import ClaudeDriver
from orchestra.drivers.claude.driver import (
    LATE_LABEL,
    UNCERTAIN_LABEL,
    ClaudeSteerUnconfirmedError,
)


def scenario(tmp_path: Path) -> FakeClaude:
    fake = FakeClaude(tmp_path)
    fake.add("user", contains="slow", times=1, emit=[fixture("normal_turn")["init"]])
    return fake


async def steer_n(
    driver: ClaudeDriver, fake: FakeClaude, session: Session, turn: Turn, count: int
) -> list[str]:
    """Steer ``count`` times, acknowledging each as queued; returns the steer uuids."""
    ids: list[str] = []
    for n in range(count):
        task = asyncio.create_task(driver.steer(session, turn, TurnInput(text=f"more {n}")))
        known = await asyncio.to_thread(uuids, fake, n + 2)
        feed(driver, session, lifecycle(known[n + 1], "queued"))
        assert await task is True
        ids.append(known[n + 1])
    return ids


async def completed(driver: ClaudeDriver, session: Session) -> TurnCompleted:
    events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
    done = events[-1]
    assert isinstance(done, TurnCompleted)
    return done


async def test_two_steers_in_a_row_keep_every_answer(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        first = uuids(fake, 1)[0]
        feed(driver, session, lifecycle(first, "started"))
        b, c = await steer_n(driver, fake, session, turn, 2)
        feed(driver, session, text("FIRST"))
        feed(driver, session, lifecycle(first, "completed"))
        feed(driver, session, result("FIRST"))
        feed(driver, session, lifecycle(b, "started"))
        feed(driver, session, text("SECOND"))
        feed(driver, session, result("SECOND"))
        feed(driver, session, lifecycle(b, "completed"))
        feed(driver, session, lifecycle(c, "started"))
        feed(driver, session, text("THIRD"))
        feed(driver, session, result("THIRD"))
        feed(driver, session, lifecycle(c, "completed"))
        assert (await completed(driver, session)).text == "FIRST\n\nSECOND\n\nTHIRD"


async def test_three_steers_in_a_row_keep_every_answer(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        steers = await steer_n(driver, fake, session, turn, 3)
        feed(driver, session, text("A"))
        feed(driver, session, result("A"))
        for steer, words in zip(steers, ("B", "C", "D"), strict=True):
            feed(driver, session, lifecycle(steer, "started"))
            feed(driver, session, text(words))
            feed(driver, session, result(words))
            feed(driver, session, lifecycle(steer, "completed"))
        assert (await completed(driver, session)).text == "A\n\nB\n\nC\n\nD"


async def test_a_late_answer_does_not_end_the_next_turn(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True, steer_start_timeout=0.2) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        (steer,) = await steer_n(driver, fake, session, turn, 1)
        feed(driver, session, text("ONLY"))
        feed(driver, session, result("ONLY"))
        state = driver._state(session)  # pyright: ignore[reportPrivateUsage]
        assert await await_until(lambda: state.active is None)
        assert (await completed(driver, session)).text == "ONLY"

        second = await driver.send(session, TurnInput(text="next question"))
        opening = uuids(fake, 3)[2]
        # The old steer finally runs and answers: not the answer of the new turn.
        feed(driver, session, lifecycle(steer, "started"))
        feed(driver, session, text("LATE BANANA"))
        feed(driver, session, result("LATE BANANA"))
        feed(driver, session, lifecycle(steer, "completed"))
        assert state.active is not None and state.active.id == second.id
        # The new turn's own answer arrives as usual.
        feed(driver, session, lifecycle(opening, "started"))
        feed(driver, session, text("NEW"))
        feed(driver, session, result("NEW"))
        feed(driver, session, lifecycle(opening, "completed"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        done = events[-1]
        assert isinstance(done, TurnCompleted)
        assert done.text.endswith("NEW") or "NEW" in done.text
        assert LATE_LABEL in done.text
        assert "LATE BANANA" in done.text
        # The late answer is labelled before it, not mixed into the new answer.
        assert done.text.index(LATE_LABEL) < done.text.index("LATE BANANA")
        shown = "".join(e.text for e in events if isinstance(e, Progress))
        assert "LATE BANANA" in shown
        assert shown.index(LATE_LABEL) < shown.index("LATE BANANA")


async def test_a_late_answer_while_idle_is_shown_with_the_next_turn(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True, steer_start_timeout=0.2) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        (steer,) = await steer_n(driver, fake, session, turn, 1)
        feed(driver, session, result("ONLY"))
        state = driver._state(session)  # pyright: ignore[reportPrivateUsage]
        assert await await_until(lambda: state.active is None)
        await completed(driver, session)
        feed(driver, session, lifecycle(steer, "started"))
        feed(driver, session, text("IDLE LATE"))
        feed(driver, session, result("IDLE LATE"))
        assert state.active is None

        await driver.send(session, TurnInput(text="next question"))
        opening = uuids(fake, 3)[2]
        feed(driver, session, lifecycle(opening, "started"))
        feed(driver, session, text("NEW"))
        feed(driver, session, result("NEW"))
        done = await completed(driver, session)
        assert LATE_LABEL in done.text
        assert done.text.index("IDLE LATE") < done.text.index("NEW")
        assert done.text.index(LATE_LABEL) < done.text.index("IDLE LATE")


async def test_an_answer_that_cannot_be_attributed_is_labelled_uncertain(tmp_path: Path) -> None:
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True, steer_start_timeout=0.2) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        await steer_n(driver, fake, session, turn, 1)
        feed(driver, session, result("ONLY"))
        state = driver._state(session)  # pyright: ignore[reportPrivateUsage]
        assert await await_until(lambda: state.active is None)
        await completed(driver, session)
        await driver.send(session, TurnInput(text="next question"))
        # A result with no receipt at all, while the old steer is still only queued.
        feed(driver, session, result("MYSTERY"))
        assert state.active is not None
        opening = uuids(fake, 3)[2]
        feed(driver, session, lifecycle(opening, "started"))
        feed(driver, session, text("NEW"))
        feed(driver, session, result("NEW"))
        done = await completed(driver, session)
        assert UNCERTAIN_LABEL in done.text
        assert "MYSTERY" in done.text and "NEW" in done.text


async def test_without_receipts_a_result_still_ends_the_turn(tmp_path: Path) -> None:
    """An older CLI sends no receipts: nothing is known about steers, so nothing is diverted."""
    fake = scenario(tmp_path)
    async with running(fake, tmp_path, member_mode=True, steer_receipt_timeout=0.2) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        with pytest.raises(ClaudeSteerUnconfirmedError):
            await driver.steer(session, turn, TurnInput(text="more"))
        feed(driver, session, result("ONE"))
        assert (await completed(driver, session)).text == "ONE"
        await driver.send(session, TurnInput(text="next question"))
        feed(driver, session, result("TWO"))
        assert (await completed(driver, session)).text == "TWO"
