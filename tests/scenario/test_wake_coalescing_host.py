"""The brain host's wake: a burst of events becomes one wake, informational events never wake it,
and a user message takes the pending events along (T-045, part 3)."""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
from test_chat_brains_wake import M, sends, settle, submit, take_seat

from brain_support import CLAUDE, GEMINI, BrainRig, fake_brain, make_rig
from orchestra.drivers.fake import FakeDriver
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import BranchHandedOver, typed_draft

from support import USER, drive_kernel, poll_until


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock) -> AsyncIterator[BrainRig]:
    drivers = {
        CLAUDE: fake_brain(Vendor.CLAUDE, default_text="on it"),
        GEMINI: fake_brain(Vendor.AGY, default_text="h"),
    }
    made = await make_rig(tmp_path, clock, drivers)
    yield made
    await made.close()


def claude_of(rig: BrainRig) -> FakeDriver:
    driver = rig.drivers[CLAUDE]
    assert isinstance(driver, FakeDriver)
    return driver


async def test_five_events_within_ten_seconds_wake_the_commander_once_in_order(
    rig: BrainRig, clock: ManualClock
) -> None:
    claude = claude_of(rig)
    await take_seat(rig)
    ids = [f"T-{n:04d}" for n in range(1, 6)]
    for task in ids:
        await submit(rig, task)
    before = len(sends(claude))
    for index, task in enumerate(ids):
        if index:
            clock.advance(timedelta(seconds=2.5))  # the five happen over ten seconds
        await drive_kernel(rig.kernel, task, TaskStatus.FAILED)
        await settle()
        assert len(sends(claude)) == before  # still inside the coalescing window

    last_failed = rig.kernel.state.seq
    clock.advance(timedelta(seconds=5))
    await poll_until(lambda: len(sends(claude)) == before + 1)
    wake = sends(claude)[-1]
    positions = [wake.index(task) for task in ids]
    assert positions == sorted(positions)  # all five, in the order they happened
    await poll_until(lambda: rig.kernel.state.chat.busy_round(CLAUDE) is None)
    await poll_until(lambda: rig.kernel.state.chat.brains[CLAUDE].wake_cursors[M] >= last_failed)
    await settle()
    assert len(sends(claude)) == before + 1  # told once, never again


async def test_an_informational_event_does_not_wake_the_commander(
    rig: BrainRig, clock: ManualClock
) -> None:
    claude = claude_of(rig)
    await take_seat(rig)
    before = len(sends(claude))
    await rig.kernel.emit(
        typed_draft(
            BranchHandedOver(to=None, user_quote="all done"), actor=USER, mission=M, branch="B-01"
        )
    )
    clock.advance(timedelta(hours=1))
    await settle()
    assert len(sends(claude)) == before


async def test_a_user_message_inside_the_window_takes_the_pending_events_along(
    rig: BrainRig, clock: ManualClock
) -> None:
    claude = claude_of(rig)
    await take_seat(rig)
    await submit(rig, "T-0001")
    before = len(sends(claude))
    await drive_kernel(rig.kernel, "T-0001", TaskStatus.FAILED)
    await settle()
    assert len(sends(claude)) == before  # held: the burst has not settled

    sent = await rig.chat.send_user_message(ChatMessageBody(text="how is it going?"))
    await poll_until(lambda: len(sends(claude)) == before + 1)  # answered now, no waiting
    turn = sends(claude)[-1]
    assert "how is it going?" in turn  # the user's words ...
    assert "T-0001" in turn and "系统事件" in turn  # ... with the events that were waiting
    await poll_until(lambda: CLAUDE in rig.kernel.state.chat.rounds[sent.round].done)
    clock.advance(timedelta(seconds=60))
    await settle()
    assert len(sends(claude)) == before + 1  # those events do not come a second time
    assert rig.kernel.state.chat.brains[CLAUDE].wake_cursors[M] > 0
