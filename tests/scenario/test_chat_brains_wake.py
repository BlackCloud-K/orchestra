"""Waking a chat brain that holds a command seat (CHT-10), and attachments (CON-03)."""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest

from brain_support import CLAUDE, GEMINI, BrainRig, ControlledDriver, fake_brain, make_rig
from orchestra.drivers.fake import FakeDriver
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor
from orchestra.schemas.payloads import (
    BranchCreated,
    ChatMember,
    MissionActivated,
    MissionCreated,
    SeatClaimed,
    SessionIdentity,
    TaskSubmitted,
    typed_draft,
)

from support import TOKEN, USER, drive_kernel, mission_spec, poll_until, task_spec

M = "M-0001"


def sends(driver: FakeDriver) -> list[str]:
    return [c.input.text for c in driver.calls if c.method == "send" and c.input is not None]


async def settle() -> None:
    """Let the host look many times (it polls every 10 ms in these tests)."""
    for _ in range(30):
        await poll_until(lambda: True)


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock) -> AsyncIterator[BrainRig]:
    drivers = {
        CLAUDE: fake_brain(Vendor.CLAUDE, default_text="on it"),
        GEMINI: fake_brain(Vendor.AGY, default_text="h"),
    }
    made = await make_rig(tmp_path, clock, drivers)
    yield made
    await made.close()


async def take_seat(rig: BrainRig, *, entry: str = "chat") -> str:
    """Open Claude's session with a first message, start a mission and let that session hold
    its seat as ``entry``. Returns the session id."""
    sent = await rig.chat.send_user_message(ChatMessageBody(text="hello"))
    await poll_until(lambda: CLAUDE in rig.kernel.state.chat.rounds[sent.round].done)
    session = rig.kernel.state.chat.brains[CLAUDE].session_id
    assert session is not None
    kernel = rig.kernel
    await kernel.emit(typed_draft(MissionCreated(spec=mission_spec()), actor=USER, mission=M))
    await kernel.emit(
        typed_draft(BranchCreated(title="main"), actor=USER, mission=M, branch="B-01")
    )
    await kernel.emit(typed_draft(MissionActivated(), actor=USER, mission=M))
    holder = SessionIdentity(entry=entry, harness=Vendor.CLAUDE, session_key=session)
    await kernel.emit(
        typed_draft(
            SeatClaimed(holder=holder, token_sha256=TOKEN),
            actor=BrainActor(vendor=Vendor.CLAUDE, session=session),
            mission=M,
        )
    )
    return session


async def submit(rig: BrainRig, task: str) -> None:
    await rig.kernel.emit(typed_draft(TaskSubmitted(spec=task_spec(task)), actor=USER, mission=M))


async def test_an_urgent_event_wakes_the_seat_holder_once_it_has_settled(rig: BrainRig) -> None:
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver)
    await take_seat(rig)
    await submit(rig, "T-0001")
    before = len(sends(claude))

    await drive_kernel(rig.kernel, "T-0001", TaskStatus.FAILED)
    rig.clock.advance(timedelta(seconds=6))  # the burst has settled
    await poll_until(lambda: len(sends(claude)) == before + 1)

    wake = sends(claude)[-1]
    assert "系统事件" in wake and "T-0001" in wake and M in wake
    assert "不是用户的消息" in wake
    await poll_until(lambda: "on it" in rig.texts("claude", "message")[1:])  # its reply is posted
    assert rig.kernel.state.chat.busy_round(CLAUDE) is None
    # the same events never wake it twice
    await settle()
    assert len(sends(claude)) == before + 1


async def test_a_verified_task_wakes_it_once_it_has_settled(
    rig: BrainRig,
) -> None:
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver)
    await take_seat(rig)
    await submit(rig, "T-0001")
    before = len(sends(claude))

    await drive_kernel(rig.kernel, "T-0001", TaskStatus.VERIFIED)
    rig.clock.advance(timedelta(seconds=6))
    await poll_until(lambda: len(sends(claude)) == before + 1)
    assert "task.verified" in sends(claude)[-1]


async def test_ordinary_events_are_held_for_the_window_while_work_is_still_coming(
    rig: BrainRig, clock: ManualClock
) -> None:
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver)
    await take_seat(rig)
    await submit(rig, "T-0001")
    await submit(rig, "T-0002")
    before = len(sends(claude))

    await drive_kernel(rig.kernel, "T-0002", TaskStatus.RUNNING)  # work still in flight
    await drive_kernel(rig.kernel, "T-0001", TaskStatus.VERIFIED)
    await settle()
    assert len(sends(claude)) == before  # held: the window has not passed

    clock.advance(timedelta(seconds=6))
    await poll_until(lambda: len(sends(claude)) == before + 1)
    assert "task.verified" in sends(claude)[-1]


async def test_a_brain_that_does_not_hold_the_seat_as_a_chat_session_is_not_woken(
    rig: BrainRig,
) -> None:
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver)
    await take_seat(rig, entry="claude-code")  # the same session id, but a native entry
    await submit(rig, "T-0001")
    before = len(sends(claude))
    await drive_kernel(rig.kernel, "T-0001", TaskStatus.FAILED)
    await settle()
    assert len(sends(claude)) == before
    hydrogen = rig.drivers[GEMINI]
    assert isinstance(hydrogen, FakeDriver) and hydrogen.calls == []


async def test_a_wake_waiting_in_the_window_survives_a_restart(
    tmp_path: Path, clock: ManualClock
) -> None:
    """Events held for the batching window when the kernel goes down still wake the brain
    after the restart, once the window has passed (review item 10)."""
    drivers = {
        CLAUDE: fake_brain(Vendor.CLAUDE, default_text="on it"),
        GEMINI: fake_brain(Vendor.AGY, default_text="h"),
    }
    rig = await make_rig(tmp_path, clock, drivers)
    await take_seat(rig)
    await submit(rig, "T-0001")
    await submit(rig, "T-0002")
    await drive_kernel(rig.kernel, "T-0002", TaskStatus.RUNNING)
    await drive_kernel(rig.kernel, "T-0001", TaskStatus.VERIFIED)
    await settle()  # held: the window has not passed
    await poll_until(lambda: bool(rig.kernel.state.chat.brains[CLAUDE].wake_cursors))
    await rig.close()

    claude = fake_brain(Vendor.CLAUDE, default_text="on it")
    again = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        await settle()
        assert sends(claude) == []
        clock.advance(timedelta(seconds=6))
        await poll_until(lambda: len(sends(claude)) == 1)
        assert "task.verified" in sends(claude)[0] and "T-0001" in sends(claude)[0]
        await poll_until(lambda: again.kernel.state.chat.brains[CLAUDE].wake_cursors[M] > 0)
        await settle()
        assert len(sends(claude)) == 1
    finally:
        await again.close()


async def test_a_wake_made_before_a_restart_is_not_made_again(
    tmp_path: Path, clock: ManualClock
) -> None:
    first = fake_brain(Vendor.CLAUDE, default_text="on it")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: first, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    await take_seat(rig)
    await submit(rig, "T-0001")
    before = len(sends(first))
    await drive_kernel(rig.kernel, "T-0001", TaskStatus.FAILED)
    clock.advance(timedelta(seconds=6))
    await poll_until(lambda: len(sends(first)) == before + 1)
    await poll_until(lambda: rig.kernel.state.chat.busy_round(CLAUDE) is None)
    await settle()
    await rig.close()

    claude = fake_brain(Vendor.CLAUDE, default_text="on it")
    again = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        clock.advance(timedelta(seconds=6))
        await settle()
        assert sends(claude) == []
    finally:
        await again.close()


async def test_a_new_session_keeps_the_seat_of_the_one_it_replaces_and_is_woken(
    tmp_path: Path, clock: ManualClock
) -> None:
    """The old session cannot be resumed: the new one takes over its seat, the chat is told,
    and the new session is woken for the mission's events (review item 9)."""
    drivers = {
        CLAUDE: fake_brain(Vendor.CLAUDE, default_text="on it"),
        GEMINI: fake_brain(Vendor.AGY, default_text="h"),
    }
    rig = await make_rig(tmp_path, clock, drivers)
    old = await take_seat(rig)
    await rig.close()

    claude = ControlledDriver(Vendor.CLAUDE, prefix="n", fail_resume=RuntimeError("gone"))
    again = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        sent = await again.chat.send_user_message(ChatMessageBody(text="status?"))
        assert sent.to == (CLAUDE,)  # the commander in the chat
        await poll_until(lambda: claude.active() is not None)
        seat = again.kernel.state.missions[M].seat
        assert seat is not None and seat.holder.session_key == "n-1" != old
        assert seat.holder.entry == "chat"
        assert any("席位" in text and M in text for text in again.texts("system", "report"))
        claude.complete("all fine")
        await poll_until(lambda: CLAUDE in again.kernel.state.chat.rounds[sent.round].done)
        await submit(again, "T-0001")
        await drive_kernel(again.kernel, "T-0001", TaskStatus.FAILED)
        clock.advance(timedelta(seconds=6))
        await poll_until(lambda: claude.active() is not None)
        assert "T-0001" in claude.sent[-1].text and "系统事件" in claude.sent[-1].text
        claude.complete("looking")
    finally:
        await again.close()


async def test_the_commander_in_the_chat_answers_a_message_with_no_mention(
    rig: BrainRig,
) -> None:
    await take_seat(rig)
    sent = await rig.chat.send_user_message(ChatMessageBody(text="status?"))
    assert sent.to == (CLAUDE,)


# ---------------------------------------------------------------------------- attachments


async def test_without_direct_image_support_every_attachment_is_named_by_its_path(
    rig: BrainRig,
) -> None:
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver)
    shot = ".orchestra/uploads/20261209/ab12cd34-shot.png"
    pdf = ".orchestra/uploads/20261209/ab12cd34-report.pdf"
    sent = await rig.chat.send_user_message(
        ChatMessageBody(text="look at these", attachments=(shot, pdf))
    )
    await poll_until(lambda: CLAUDE in rig.kernel.state.chat.rounds[sent.round].done)
    call = next(c for c in claude.calls if c.method == "send")
    assert call.input is not None
    assert call.input.images == ()
    assert shot in call.input.text and pdf in call.input.text
    assert "读文件工具" in call.input.text


async def test_an_image_goes_straight_to_a_harness_that_takes_images(
    rig: BrainRig, tmp_path: Path
) -> None:
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver)
    claude.caps = claude.caps.model_copy(update={"direct_images": True})
    shot = ".orchestra/uploads/20261209/ab12cd34-shot.png"
    sheet = ".orchestra/uploads/20261209/ab12cd34-data.xlsx"
    sent = await rig.chat.send_user_message(ChatMessageBody(text="here", attachments=(shot, sheet)))
    await poll_until(lambda: CLAUDE in rig.kernel.state.chat.rounds[sent.round].done)
    call = next(c for c in claude.calls if c.method == "send")
    assert call.input is not None
    assert call.input.images == (tmp_path / shot,)
    assert sheet in call.input.text and shot not in call.input.text.split("附件(")[-1]


async def test_attachments_of_a_message_are_only_named_for_the_brain_that_gets_it(
    rig: BrainRig,
) -> None:
    hydrogen = rig.drivers[GEMINI]
    assert isinstance(hydrogen, FakeDriver)
    doc = ".orchestra/uploads/20261209/ab12cd34-notes.txt"
    sent = await rig.chat.send_user_message(
        ChatMessageBody(text="read", mentions=(ChatMember.GEMINI,), attachments=(doc,))
    )
    await poll_until(lambda: ChatMember.GEMINI in rig.kernel.state.chat.rounds[sent.round].done)
    assert doc in sends(hydrogen)[0]
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver) and claude.calls == []
