"""The M4 review's findings on the brain host and the group chat (notes/m4-review.md, T-038):
each test reproduced its finding before the fix. No real CLI is started."""

from pathlib import Path

from brain_support import CLAUDE, GEMINI, BrainRig, ControlledDriver, fake_brain, make_rig
from orchestra.drivers.base import ErrorEvent, ExecutionError
from orchestra.kernel.clock import ManualClock
from orchestra.schemas.brains import BrainStatus
from orchestra.schemas.chat import ChatMessageBody, ChatSent
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.payloads import BothMode, ChatMember

from support import poll_until


def answered(rig: BrainRig, round_: int, member: ChatMember) -> bool:
    current = rig.kernel.state.chat.rounds.get(round_)
    return current is not None and member in current.done


# ---------------------------------------------------------------------------- item 2


async def test_an_interjection_written_while_the_answer_is_handed_back_is_answered(
    tmp_path: Path, clock: ManualClock
) -> None:
    """The user writes to Claude between the host's last look for interjections and the
    answer's commit: the message joins the round, and the round must not close without it."""
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    sent_late: dict[str, ChatSent] = {}

    async def user_types_now(event: Event, _state: object) -> None:
        # the first progress event of the hand-back (progress is written before the answer)
        if event.type is EventType.CHAT_PROGRESS and not sent_late:
            sent_late["s"] = await rig.chat.send_user_message(ChatMessageBody(text="and also X?"))

    rig.kernel.subscribe(user_types_now)
    try:
        r = await rig.chat.send_user_message(ChatMessageBody(text="start"))
        await poll_until(lambda: claude.active() is not None)
        claude.complete("<progress>wrapping up</progress>final answer")
        await poll_until(lambda: len(claude.sent) == 2)
        assert sent_late["s"].interjection  # it joined the round being handed back
        assert "and also X?" in claude.sent[1].text
        assert not answered(rig, r.round, CLAUDE)  # the round waits for the follow-up turn
        claude.complete("X is fine")
        await poll_until(lambda: answered(rig, r.round, CLAUDE))
        assert rig.texts("claude", "message") == ["X is fine"]
        assert "final answer" in " ".join(rig.texts("claude", "notes"))
        assert rig.texts("claude", "notes").count("final answer") == 1
    finally:
        await rig.close()


async def test_an_interjection_left_by_a_failed_turn_goes_with_the_next_package(
    tmp_path: Path, clock: ManualClock
) -> None:
    """The turn fails while a message the user added waits to be sent: the round is closed
    by the kernel, the report says the message was not sent, and it goes with the next one."""
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    claude.caps = claude.caps.model_copy(update={"steer": False})
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        r = await rig.chat.send_user_message(ChatMessageBody(text="start"))
        await poll_until(lambda: rig.kernel.state.chat.busy_round(CLAUDE) is not None)
        late = await rig.chat.send_user_message(ChatMessageBody(text="PS: Y too"))
        assert late.interjection
        claude.fail("boom")
        await poll_until(lambda: answered(rig, r.round, CLAUDE))
        report = rig.texts("system", "report")[-1]
        assert "boom" in report and "追加" in report
        nxt = await rig.chat.send_user_message(ChatMessageBody(text="again"))
        await poll_until(lambda: len(claude.sent) == 2)
        assert "PS: Y too" in claude.sent[1].text and "again" in claude.sent[1].text
        claude.complete("both handled")
        await poll_until(lambda: answered(rig, nxt.round, CLAUDE))
    finally:
        await rig.close()


# ---------------------------------------------------------------------------- item 3


async def test_a_turn_cut_by_a_restart_resends_the_round_when_the_session_cannot_be_resumed(
    tmp_path: Path, clock: ManualClock
) -> None:
    """Crash after chat.delivered; on restart the resume fails and a new session opens. It
    must get the round's words again, marked as possibly sent before."""
    first = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: first, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    r = await rig.chat.send_user_message(ChatMessageBody(text="please summarise PLAN-42"))
    await poll_until(lambda: rig.kernel.state.chat.busy_round(CLAUDE) is not None)
    await rig.close()  # the kernel goes down mid-turn

    second = ControlledDriver(Vendor.CLAUDE, prefix="n", fail_resume=RuntimeError("gone"))
    again = await make_rig(
        tmp_path, clock, {CLAUDE: second, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        await poll_until(lambda: len(second.sent) == 1)
        assert "open" in second.methods()  # a brand-new session without the old context
        text = second.sent[0].text
        assert "PLAN-42" in text, text
        assert text.split("\n", 1)[1].startswith("[注意: 这一包可能已经送达过"), text
        second.complete("x")
        await poll_until(lambda: answered(again, r.round, CLAUDE))
    finally:
        await again.close()


# ---------------------------------------------------------------------------- item 4


async def test_a_stale_driver_event_from_before_the_turn_does_not_fail_the_next_turn(
    tmp_path: Path, clock: ManualClock
) -> None:
    """The real drivers put an ErrorEvent(turn=None) on the session's queue when the CLI exits
    while idle; the next send() respawns the process. It is not the new turn's outcome."""
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        r1 = await rig.chat.send_user_message(ChatMessageBody(text="one"))
        await poll_until(lambda: claude.active() is not None)
        claude.complete("first")
        await poll_until(lambda: answered(rig, r1.round, CLAUDE))
        claude.leave_stale(
            "c-1", ErrorEvent(turn=None, error=ExecutionError(category="transient", raw="exited"))
        )
        r2 = await rig.chat.send_user_message(ChatMessageBody(text="two"))
        await poll_until(lambda: len(claude.sent) == 2)
        await poll_until(
            lambda: (
                rig.kernel.state.chat.busy_round(CLAUDE) is not None
                or rig.host.view_of(CLAUDE).status is BrainStatus.ERROR
            )
        )
        assert rig.host.view_of(CLAUDE).status is not BrainStatus.ERROR, rig.texts("system")
        claude.complete("second")
        await poll_until(lambda: answered(rig, r2.round, CLAUDE))
        assert rig.texts("claude", "message") == ["first", "second"]
    finally:
        await rig.close()


async def test_a_turn_that_fails_before_it_starts_marks_the_next_package_uncertain(
    tmp_path: Path, clock: ManualClock
) -> None:
    """send() returned, so the CLI may have the message, but the turn failed before the driver
    confirmed it started: the next package says it may have arrived before."""
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c", announce=False)
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        await rig.chat.send_user_message(ChatMessageBody(text="hello"))
        await poll_until(lambda: claude.active() is not None)
        claude.fail("died before it began")
        await poll_until(lambda: len(rig.texts("system", "report")) == 1)
        claude.announce = True
        await rig.chat.send_user_message(ChatMessageBody(text="again"))
        await poll_until(lambda: len(claude.sent) == 2)
        assert claude.sent[1].text.split("\n", 1)[1].startswith("[注意: 这一包可能已经送达过")
        assert "hello" in claude.sent[1].text
    finally:
        await rig.close()


# ---------------------------------------------------------------------------- item 6


async def test_a_blind_round_is_revealed_when_one_brain_cannot_start(
    tmp_path: Path, clock: ManualClock
) -> None:
    """Hydrogen's CLI is missing: the kernel closes its part of the blind round with a stub and
    the round is revealed as usual; the system report says why."""
    hydrogen = ControlledDriver(Vendor.AGY, prefix="h", fail_open=RuntimeError("agy not found"))
    rig = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: fake_brain(Vendor.CLAUDE, default_text="claude says"), GEMINI: hydrogen},
    )
    try:
        r = await rig.chat.send_user_message(ChatMessageBody(text="q", both=BothMode.BLIND))
        await poll_until(lambda: answered(rig, r.round, CLAUDE))
        await poll_until(lambda: rig.host.view_of(GEMINI).status is BrainStatus.ERROR)
        await poll_until(lambda: rig.kernel.state.chat.rounds[r.round].revealed, limit=3)
        assert answered(rig, r.round, GEMINI)
        assert any("agy not found" in text for text in rig.texts("system", "report"))
        assert len(rig.texts("gemini", "message")) == 1  # the kernel's stub
        assert hydrogen.methods().count("open") == 1  # and no retry of its own
    finally:
        await rig.close()


async def test_a_sequential_round_moves_on_when_the_first_brain_cannot_start(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c", fail_open=RuntimeError("no claude"))
    rig = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="hydrogen says")},
    )
    try:
        r = await rig.chat.send_user_message(ChatMessageBody(text="q", both=BothMode.SEQUENTIAL))
        await poll_until(lambda: answered(rig, r.round, GEMINI), limit=3)
        assert answered(rig, r.round, CLAUDE)
        assert rig.texts("gemini", "message") == ["hydrogen says"]
    finally:
        await rig.close()


# ---------------------------------------------------------------------------- item 7


async def test_a_failed_follow_up_turn_keeps_the_answer_already_given(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    claude.caps = claude.caps.model_copy(update={"steer": False})
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        r = await rig.chat.send_user_message(ChatMessageBody(text="start"))
        await poll_until(lambda: rig.kernel.state.chat.busy_round(CLAUDE) is not None)
        late = await rig.chat.send_user_message(ChatMessageBody(text="one more thing"))
        assert late.interjection
        claude.complete("the real, long answer")
        await poll_until(lambda: len(claude.sent) == 2)
        claude.fail("boom")
        await poll_until(lambda: answered(rig, r.round, CLAUDE))
        assert rig.texts("claude", "message") == ["the real, long answer"]
        assert any("boom" in text for text in rig.texts("system", "report"))
    finally:
        await rig.close()


# ---------------------------------------------------------------------------- item 17


async def test_a_held_failure_is_not_released_by_a_round_for_the_other_brain(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c", fail_open=RuntimeError("no claude"))
    rig = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="hydrogen says")},
    )
    try:
        await rig.chat.send_user_message(ChatMessageBody(text="hi"))
        await poll_until(lambda: len(rig.texts("system", "report")) == 1)
        for text in ("one", "two"):
            sent = await rig.chat.send_user_message(ChatMessageBody(text=text, mentions=(GEMINI,)))
            await poll_until(lambda sent=sent: answered(rig, sent.round, GEMINI))
        for _ in range(20):
            await poll_until(lambda: True)
        assert claude.methods().count("open") == 1
        assert len(rig.texts("system", "report")) == 1
    finally:
        await rig.close()


# ---------------------------------------------------------------------------- T-040


async def _first_run(tmp_path: Path, clock: ManualClock) -> None:
    """An earlier kernel run (``--fake-drivers``) leaves a session id the real CLI never knew."""
    first = fake_brain(Vendor.CLAUDE, default_text="one")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: first, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    one = await rig.chat.send_user_message(ChatMessageBody(text="hello"))
    await poll_until(lambda: answered(rig, one.round, CLAUDE))
    await rig.close()


async def test_a_resumed_turn_that_fails_before_it_begins_opens_a_new_session_and_resends(
    tmp_path: Path, clock: ManualClock
) -> None:
    """The live bug: the CLI accepts --resume at start-up, then fails the first turn with no
    output. The host must drop the session, say so, and send the words to a new session."""
    await _first_run(tmp_path, clock)
    claude = ControlledDriver(Vendor.CLAUDE, prefix="n", resume_error_on="resumed")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        r = await rig.chat.send_user_message(ChatMessageBody(text="please summarise PLAN-42"))
        await poll_until(lambda: len(claude.sent) == 2)
        assert claude.methods().index("resume") < claude.methods().index("open")
        assert "PLAN-42" in claude.sent[1].text
        assert claude.sent[1].text.split("\n", 1)[1].startswith("[注意: 这一包可能已经送达过")
        claude.complete("here it is")
        await poll_until(lambda: answered(rig, r.round, CLAUDE))
        assert rig.texts("claude", "message")[-1] == "here it is"
        reports = rig.texts("system", "report")
        assert any("接不上" in text for text in reports)
        assert not any("没有回答" in text for text in reports), reports
        assert rig.kernel.state.chat.brains[CLAUDE].session_id == "n-1"
        assert rig.host.view_of(CLAUDE).status is not BrainStatus.ERROR
    finally:
        await rig.close()


async def test_a_new_session_that_also_fails_is_reported_once_and_held(
    tmp_path: Path, clock: ManualClock
) -> None:
    """No loop: when the replacement session fails the same way, the normal failure handling
    applies (a report, the placeholder answer, the brain held)."""
    await _first_run(tmp_path, clock)
    claude = ControlledDriver(Vendor.CLAUDE, prefix="n", resume_error_on="all")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        r = await rig.chat.send_user_message(ChatMessageBody(text="hi"))
        await poll_until(lambda: answered(rig, r.round, CLAUDE))
        assert len(claude.sent) == 2
        assert claude.methods().count("open") == 1
        assert any("没有回答" in text for text in rig.texts("system", "report"))
        assert rig.host.view_of(CLAUDE).status is BrainStatus.ERROR
    finally:
        await rig.close()
