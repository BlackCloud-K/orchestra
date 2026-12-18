"""The brain host on a live kernel with scripted drivers: turns, progress, rounds, steering,
restart, failures, attachments. No real CLI is started."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from brain_support import (
    CLAUDE,
    GEMINI,
    BrainRig,
    ControlledDriver,
    fake_brain,
    make_rig,
)
from orchestra.drivers.base import ExecutionError, RateLimitError, SessionSpec
from orchestra.drivers.fake import FakeDriver, Hang, Reply, ToolAction
from orchestra.kernel.brain_version import UPDATED_NOTICE
from orchestra.kernel.clock import ManualClock
from orchestra.schemas.brains import BrainStatus
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import (
    BothMode,
    BrainSessionStarted,
    ChatKind,
    ChatMember,
    ChatProgress,
    ChatRevealed,
)

from support import poll_until


async def say(rig: BrainRig, text: str, *mentions: ChatMember, both: BothMode | None = None) -> int:
    sent = await rig.chat.send_user_message(
        ChatMessageBody(text=text, mentions=mentions, both=both)
    )
    return sent.round


def answered(rig: BrainRig, round_: int, member: ChatMember) -> bool:
    current = rig.kernel.state.chat.rounds.get(round_)
    return current is not None and member in current.done


async def working(rig: BrainRig, member: ChatMember) -> None:
    """Wait until ``member`` was sent its round and has not answered it."""
    await poll_until(lambda: rig.kernel.state.chat.busy_round(member) is not None)


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock) -> AsyncIterator[BrainRig]:
    claude = fake_brain(
        Vendor.CLAUDE,
        Reply(
            "All done.",
            steps=(
                "<progress>Reading the plan</progress> thinking about it",
                ToolAction("Read", "plan.md"),
                "<progress>Plan is clear</progress>\nAll done.",
            ),
        ),
        default_text="ok",
    )
    hydrogen = fake_brain(Vendor.AGY, default_text="Hydrogen here.")
    made = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    yield made
    await made.close()


# ---------------------------------------------------------------------------- one question


async def test_a_message_reaches_the_default_member_and_the_answer_comes_back(
    rig: BrainRig,
) -> None:
    round_ = await say(rig, "what is the plan?")
    await poll_until(lambda: answered(rig, round_, CLAUDE))

    assert rig.texts("claude", "message") == ["All done."]
    progress = [
        ChatProgress.model_validate(e.payload).text
        for e in rig.kernel.events()
        if e.type is EventType.CHAT_PROGRESS
    ]
    assert progress == ["Reading the plan", "Plan is clear"]  # each once, in order
    notes = rig.texts("claude", "notes")
    assert len(notes) == 1
    assert "thinking about it" in notes[0] and "[Read] plan.md" in notes[0]
    assert "<progress>" not in notes[0]
    # delivered once the turn started, then the answer
    types = rig.types()
    assert types.index(EventType.CHAT_DELIVERED) < types.index(EventType.CHAT_PROGRESS)
    assert rig.kernel.state.chat.cursor(CLAUDE) >= 1


async def test_the_session_is_opened_on_demand_and_its_id_logged(
    rig: BrainRig, tmp_path: Path
) -> None:
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver)
    assert claude.calls == []  # an idle brain costs nothing
    assert rig.kernel.state.chat.brains == {}

    round_ = await say(rig, "hi")
    await poll_until(lambda: answered(rig, round_, CLAUDE))

    assert [c.method for c in claude.calls if c.method in ("open", "resume")] == ["open"]
    record = rig.kernel.state.chat.brains[CLAUDE]
    assert record.session_id == "fake-1"
    assert (record.session_model, record.session_effort) == ("opus", "high")
    started = [e for e in rig.kernel.events() if e.type is EventType.BRAIN_SESSION_STARTED]
    assert len(started) == 1
    assert BrainSessionStarted.model_validate(started[0].payload).session_id == "fake-1"
    spec = next(c.spec for c in claude.calls if c.method == "open")
    assert isinstance(spec, SessionSpec)
    assert spec.model == "claude-opus-5-5" and spec.effort == "high"
    assert spec.worktree == tmp_path and "progress" in spec.instructions
    hydrogen = rig.drivers[GEMINI]
    assert isinstance(hydrogen, FakeDriver) and hydrogen.calls == []


async def test_a_second_turn_reuses_the_session(rig: BrainRig) -> None:
    first = await say(rig, "one")
    await poll_until(lambda: answered(rig, first, CLAUDE))
    second = await say(rig, "two")
    await poll_until(lambda: answered(rig, second, CLAUDE))
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver)
    assert [c.method for c in claude.calls].count("open") == 1
    assert [c.method for c in claude.calls].count("send") == 2
    last = [c.input for c in claude.calls if c.method == "send" and c.input is not None][-1]
    assert "two" in last.text and "one" not in last.text


# ---------------------------------------------------------------------------- both answer


async def test_both_answer_one_after_the_other_and_the_second_sees_the_first(
    rig: BrainRig,
) -> None:
    round_ = await say(rig, "compare", both=BothMode.SEQUENTIAL)
    await poll_until(lambda: answered(rig, round_, GEMINI))

    hydrogen = rig.drivers[GEMINI]
    assert isinstance(hydrogen, FakeDriver)
    sent = [c.input for c in hydrogen.calls if c.method == "send" and c.input is not None]
    assert len(sent) == 1 and "All done." in sent[0].text  # Claude's answer is in the package
    assert rig.texts("claude", "message") == ["All done."]
    assert rig.texts("gemini", "message") == ["Hydrogen here."]


async def test_both_answer_blind_and_the_answers_are_revealed_together(
    rig: BrainRig,
) -> None:
    round_ = await say(rig, "compare", both=BothMode.BLIND)
    await poll_until(lambda: rig.kernel.state.chat.rounds[round_].revealed)

    claude, hydrogen = rig.drivers[CLAUDE], rig.drivers[GEMINI]
    assert isinstance(claude, FakeDriver) and isinstance(hydrogen, FakeDriver)
    for driver in (claude, hydrogen):
        sent = [c.input for c in driver.calls if c.method == "send" and c.input is not None]
        assert len(sent) == 1
        assert "All done." not in sent[0].text and "Hydrogen here." not in sent[0].text
    sealed = [m.sealed for _, m in rig.messages() if m.kind is ChatKind.MESSAGE and m.round]
    assert sealed.count(True) == 2
    assert EventType.CHAT_REVEALED in rig.types()
    revealed = next(e for e in rig.kernel.events() if e.type is EventType.CHAT_REVEALED)
    assert ChatRevealed.model_validate(revealed.payload).round == round_


async def test_a_message_sent_while_a_brain_answers_waits_for_its_next_round(
    tmp_path: Path, clock: ManualClock
) -> None:
    hydrogen = ControlledDriver(Vendor.AGY, prefix="h")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: fake_brain(Vendor.CLAUDE, default_text="ok"), GEMINI: hydrogen}
    )
    try:
        first = await say(rig, "first", GEMINI)
        await working(rig, GEMINI)
        sent = await rig.chat.send_user_message(ChatMessageBody(text="second", mentions=(GEMINI,)))
        assert sent.queued_for == (GEMINI,) and sent.round == first + 1
        assert hydrogen.steered == []  # Hydrogen cannot be steered: the message queues

        hydrogen.complete("answer one")
        await poll_until(lambda: hydrogen.active() is not None)  # the next round started
        assert "second" in hydrogen.sent[-1].text and "first" not in hydrogen.sent[-1].text
        hydrogen.complete("answer two")
        await poll_until(lambda: answered(rig, sent.round, GEMINI))
        assert rig.texts("gemini", "message") == ["answer one", "answer two"]
    finally:
        await rig.close()


# ---------------------------------------------------------------------------- interjections


async def test_a_message_sent_while_claude_answers_is_steered_into_the_turn(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        round_ = await say(rig, "start")
        await working(rig, CLAUDE)
        sent = await rig.chat.send_user_message(ChatMessageBody(text="also check the tests"))
        assert sent.interjection and sent.round == round_

        await poll_until(lambda: len(claude.steered) == 1)
        assert "also check the tests" in claude.steered[0]
        assert [c.method for c in claude.calls].count("send") == 1  # no second turn
        interjection_seq = sent.seq
        await poll_until(lambda: rig.kernel.state.chat.cursor(CLAUDE) >= interjection_seq)

        claude.complete("done, tests included")
        await poll_until(lambda: answered(rig, round_, CLAUDE))
        assert rig.texts("claude", "message") == ["done, tests included"]
        # nothing was sent again afterwards
        assert [c.method for c in claude.calls].count("send") == 1
        assert rig.kernel.state.chat.busy_round(CLAUDE) is None
    finally:
        await rig.close()


async def test_progress_streams_while_the_turn_is_still_running(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        round_ = await say(rig, "go")
        await poll_until(lambda: claude.active() is not None)
        claude.say("<progress>step one</progress>")
        await poll_until(lambda: EventType.CHAT_PROGRESS in rig.types())
        assert not answered(rig, round_, CLAUDE)  # shown before the answer exists
        claude.say("<progress>step two</progress> and <progress>unfinished")
        claude.tool("Bash", "ls")
        claude.complete("<progress>step two</progress> final")
        await poll_until(lambda: answered(rig, round_, CLAUDE))
        progress = [
            ChatProgress.model_validate(e.payload).text
            for e in rig.kernel.events()
            if e.type is EventType.CHAT_PROGRESS
        ]
        assert progress == ["step one", "step two"]  # step two is written once, not twice
        assert rig.texts("claude", "message") == ["final"]
    finally:
        await rig.close()


async def test_an_interjection_that_could_not_be_steered_is_sent_as_a_turn_of_its_own(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    claude.caps = claude.caps.model_copy(update={"steer": False})  # this session takes no steering
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        round_ = await say(rig, "start")
        await working(rig, CLAUDE)
        sent = await rig.chat.send_user_message(ChatMessageBody(text="one more thing"))
        assert sent.interjection
        claude.complete("first answer")  # the turn ends without having heard the interjection
        await poll_until(lambda: len(claude.sent) == 2)
        assert "one more thing" in claude.sent[1].text and claude.steered == []
        claude.complete("second answer")
        await poll_until(lambda: answered(rig, round_, CLAUDE))
        assert rig.texts("claude", "message") == ["second answer"]  # one answer for the round
        assert "first answer" in " ".join(rig.texts("claude", "notes"))
        assert rig.kernel.state.chat.busy_round(CLAUDE) is None
        assert rig.kernel.state.chat.cursor(CLAUDE) >= sent.seq
    finally:
        await rig.close()


# ---------------------------------------------------------------------------- restart


async def test_after_a_restart_the_session_is_resumed_and_nothing_is_sent_twice(
    tmp_path: Path, clock: ManualClock
) -> None:
    first_claude = fake_brain(Vendor.CLAUDE, default_text="before")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: first_claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    one = await say(rig, "one")
    await poll_until(lambda: answered(rig, one, CLAUDE))
    session = rig.kernel.state.chat.brains[CLAUDE].session_id
    await rig.close()

    second_claude = fake_brain(Vendor.CLAUDE, default_text="after")
    again = await make_rig(
        tmp_path, clock, {CLAUDE: second_claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        await poll_until(lambda: True)
        assert second_claude.calls == []  # nothing to deliver: no session is started
        two = await say(again, "two")
        await poll_until(lambda: answered(again, two, CLAUDE))
        methods = [c.method for c in second_claude.calls]
        assert "open" not in methods and methods.count("resume") == 1
        resumed = next(c for c in second_claude.calls if c.method == "resume")
        assert resumed.session == session
        sent = [c.input.text for c in second_claude.calls if c.method == "send" and c.input]
        assert len(sent) == 1 and "two" in sent[0] and "one" not in sent[0]
        assert again.texts("claude", "message") == ["before", "after"]
        started = [e for e in again.kernel.events() if e.type is EventType.BRAIN_SESSION_STARTED]
        assert len(started) == 1  # resuming the same session under the same model writes nothing
    finally:
        await again.close()


async def test_a_turn_cut_off_by_a_restart_is_answered_after_the_session_is_resumed(
    tmp_path: Path, clock: ManualClock
) -> None:
    hanging = fake_brain(Vendor.CLAUDE, Hang())
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: hanging, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    round_ = await say(rig, "long job")
    await poll_until(lambda: rig.kernel.state.chat.busy_round(CLAUDE) is not None)
    session = rig.kernel.state.chat.brains[CLAUDE].session_id
    await rig.close()  # the kernel goes down in the middle of the turn

    revived = fake_brain(Vendor.CLAUDE, default_text="finished it")
    again = await make_rig(
        tmp_path, clock, {CLAUDE: revived, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        await poll_until(lambda: answered(again, round_, CLAUDE))
        resumed = [c for c in revived.calls if c.method == "resume"]
        assert [c.session for c in resumed] == [session]
        sent = [c.input.text for c in revived.calls if c.method == "send" and c.input]
        # the round goes again, marked as possibly sent before (CHT-02)
        assert len(sent) == 1 and "重启" in sent[0] and "long job" in sent[0]
        assert (
            sent[0].split("\n", 1)[1].startswith("[注意: 这一包可能已经送达过")
        )  # after the commander line
        assert again.texts("claude", "message") == ["finished it"]
        assert again.kernel.state.chat.busy_round(CLAUDE) is None
    finally:
        await again.close()


# ---------------------------------------------------------------------------- failures


async def test_a_driver_error_is_reported_in_the_chat_and_the_brain_goes_idle(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = fake_brain(
        Vendor.CLAUDE,
        ExecutionError(category="fatal", raw="the CLI crashed"),
        Reply("recovered"),
    )
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        round_ = await say(rig, "first")
        await poll_until(lambda: answered(rig, round_, CLAUDE))
        reports = rig.texts("system", "report")
        assert len(reports) == 1 and "Claude" in reports[0] and "the CLI crashed" in reports[0]
        assert "再发一条消息" in reports[0]  # the next step
        view = rig.host.view_of(CLAUDE)
        assert view.status is BrainStatus.ERROR and "the CLI crashed" in (view.error or "")
        assert rig.kernel.state.chat.busy_round(CLAUDE) is None  # free for the next message

        again = await say(rig, "second")
        await poll_until(lambda: answered(rig, again, CLAUDE))
        assert rig.texts("claude", "message")[-1] == "recovered"
        assert rig.host.view_of(CLAUDE).status is BrainStatus.IDLE
    finally:
        await rig.close()


async def test_a_rate_limit_is_reported_with_the_reset_time(
    tmp_path: Path, clock: ManualClock
) -> None:
    from datetime import UTC, datetime  # noqa: PLC0415

    limit = RateLimitError(resets_at=datetime(2026, 12, 9, 15, 30, tzinfo=UTC), raw="429")
    claude = fake_brain(Vendor.CLAUDE, limit)
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        round_ = await say(rig, "hi")
        await poll_until(lambda: answered(rig, round_, CLAUDE))
        report = rig.texts("system", "report")[0]
        assert "额度" in report and "2026-12-09" in report and "换个模型" in report
    finally:
        await rig.close()


async def test_a_session_that_cannot_start_is_reported_once_and_not_retried(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c", fail_open=RuntimeError("claude not found"))
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        await say(rig, "hi")
        await poll_until(lambda: len(rig.texts("system", "report")) == 1)
        assert "claude not found" in rig.texts("system", "report")[0]
        for _ in range(20):  # many polls later it still has not tried again
            await poll_until(lambda: True)
        assert claude.methods().count("open") == 1
        assert rig.host.view_of(CLAUDE).status is BrainStatus.ERROR

        # a new message releases the hold; this time the CLI works
        claude.fail_open = None
        second = await say(rig, "again")
        await poll_until(lambda: claude.active() is not None)  # the held round goes first
        claude.complete("here now")
        await poll_until(lambda: answered(rig, second - 1, CLAUDE))
        await poll_until(lambda: claude.active() is not None)
        claude.complete("and this one")
        await poll_until(lambda: answered(rig, second, CLAUDE))
        assert claude.methods().count("open") == 2
        assert rig.host.view_of(CLAUDE).status is BrainStatus.IDLE
    finally:
        await rig.close()


async def test_a_turn_that_goes_quiet_is_interrupted_and_reported(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")},
        stall=0.2,
    )
    try:
        round_ = await say(rig, "go")
        await poll_until(lambda: answered(rig, round_, CLAUDE))  # closed by the host
        assert "interrupt" in claude.methods()
        report = rig.texts("system", "report")[0]
        assert "没有任何输出" in report
        assert rig.kernel.state.chat.busy_round(CLAUDE) is None
        assert len(rig.texts("claude", "message")) == 1  # the stub that closes the round
    finally:
        await rig.close()


async def test_a_lost_session_is_replaced_and_the_chat_is_told(
    tmp_path: Path, clock: ManualClock
) -> None:
    first = fake_brain(Vendor.CLAUDE, default_text="one")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: first, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    one = await say(rig, "hello")
    await poll_until(lambda: answered(rig, one, CLAUDE))
    await rig.close()

    broken = ControlledDriver(Vendor.CLAUDE, prefix="n", fail_resume=RuntimeError("gone"))
    again = await make_rig(
        tmp_path, clock, {CLAUDE: broken, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        two = await say(again, "hello again")
        await poll_until(lambda: broken.active() is not None)
        broken.complete("new session answer")
        await poll_until(lambda: answered(again, two, CLAUDE))
        assert broken.methods()[:2] == ["resume", "open"]
        assert any("接不上" in text for text in again.texts("system", "report"))
        assert again.kernel.state.chat.brains[CLAUDE].session_id == "n-1"
    finally:
        await again.close()


# ---------------------------------------------------------------------------- raw output


def raw_files(rig: BrainRig, member: ChatMember) -> list[Path]:
    return sorted((rig.project / ".orchestra" / "brains" / member.value).glob("*.jsonl"))


async def test_each_brain_turn_keeps_its_raw_driver_output_per_member_and_turn(
    rig: BrainRig,
) -> None:
    first = await say(rig, "what is the plan?", CLAUDE)
    await poll_until(lambda: answered(rig, first, CLAUDE))
    second = await say(rig, "and now?", CLAUDE)
    await poll_until(lambda: answered(rig, second, CLAUDE))
    third = await say(rig, "hello", GEMINI)
    await poll_until(lambda: answered(rig, third, GEMINI))

    claude = raw_files(rig, CLAUDE)
    assert [p.name for p in claude] == [f"0001-r{first}.jsonl", f"0002-r{second}.jsonl"]
    assert [p.name for p in raw_files(rig, GEMINI)] == [f"0001-r{third}.jsonl"]
    rows = [json.loads(x) for x in claude[0].read_text(encoding="utf-8").splitlines()]
    assert rows and {"ts", "stream", "line"} <= set(rows[0])
    assert any("Reading the plan" in row["line"] for row in rows)
    later = [json.loads(x) for x in claude[1].read_text(encoding="utf-8").splitlines()]
    assert all("Reading the plan" not in row["line"] for row in later)


# ---------------------------------------------------------------------------- T-050: new version


async def _answer_once(
    tmp_path: Path, clock: ManualClock, monkeypatch: pytest.MonkeyPatch, version: str, text: str
) -> tuple[FakeDriver, BrainRig]:
    def fixed(_text: str) -> str:
        return version

    monkeypatch.setattr("orchestra.kernel.brains.instructions_version", fixed)
    driver = fake_brain(Vendor.CLAUDE, default_text="ok")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: driver, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    number = await say(rig, text)
    await poll_until(lambda: answered(rig, number, CLAUDE))
    return driver, rig


async def test_a_changed_instruction_version_opens_a_new_session_that_says_so(
    tmp_path: Path, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, rig = await _answer_once(tmp_path, clock, monkeypatch, "v1", "one")
    assert rig.kernel.state.chat.brains[CLAUDE].session_for().session_instructions == "v1"
    await rig.close()

    driver, again = await _answer_once(tmp_path, clock, monkeypatch, "v2", "two")
    try:
        methods = [c.method for c in driver.calls]
        assert "resume" not in methods and methods.count("open") == 1
        sent = [c.input.text for c in driver.calls if c.method == "send" and c.input]
        assert sent[0].startswith(UPDATED_NOTICE) and "two" in sent[0]
        record = again.kernel.state.chat.brains[CLAUDE].session_for()
        assert record.session_instructions == "v2"
        assert any("系统说明" in text for text in again.texts("system"))
    finally:
        await again.close()

    same, third = await _answer_once(tmp_path, clock, monkeypatch, "v2", "three")
    try:
        assert [c.method for c in same.calls].count("resume") == 1
        sent = [c.input.text for c in same.calls if c.method == "send" and c.input]
        assert UPDATED_NOTICE not in sent[0]
    finally:
        await third.close()


async def test_a_new_session_after_an_instruction_change_gets_the_recent_conversation(
    tmp_path: Path, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trial log, seq 488-492: the new session knew nothing of the discussion and asked the
    user to repeat three work orders (T-070)."""
    _, rig = await _answer_once(tmp_path, clock, monkeypatch, "v1", "draft three work orders")
    await rig.close()

    driver, again = await _answer_once(tmp_path, clock, monkeypatch, "v2", "go on")
    try:
        sent = [c.input.text for c in driver.calls if c.method == "send" and c.input]
        first = sent[0]
        assert first.startswith(UPDATED_NOTICE)
        assert "draft three work orders" in first  # what the user said before
        assert "[Claude" in first and "ok" in first  # what the brain answered
        assert first.index("draft three work orders") < first.index("go on")
        assert first.count("go on") == 1  # the message that opened this turn comes once
    finally:
        await again.close()


async def test_a_session_logged_before_the_version_existed_is_not_resumed(
    tmp_path: Path, clock: ManualClock
) -> None:
    driver = fake_brain(Vendor.CLAUDE, default_text="ok")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: driver, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    number = await say(rig, "one")
    await poll_until(lambda: answered(rig, number, CLAUDE))
    await rig.close()
    # Rewrite the log as an older kernel wrote it: no ``instructions`` in the session event.
    log = tmp_path / ".orchestra" / "events.jsonl"
    lines = log.read_text(encoding="utf-8").splitlines()
    rewritten: list[str] = []
    for line in lines:
        record = json.loads(line)
        if record["type"] == "brain.session_started":
            record["payload"].pop("instructions", None)
        rewritten.append(json.dumps(record, ensure_ascii=False))
    log.write_text("\n".join(rewritten) + "\n", encoding="utf-8")
    (tmp_path / ".orchestra" / "snapshot.json").unlink(missing_ok=True)

    second = fake_brain(Vendor.CLAUDE, default_text="after")
    again = await make_rig(
        tmp_path, clock, {CLAUDE: second, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        number = await say(again, "two")
        await poll_until(lambda: answered(again, number, CLAUDE))
        methods = [c.method for c in second.calls]
        assert "resume" not in methods and "open" in methods
    finally:
        await again.close()


async def test_an_answer_streamed_line_by_line_is_not_repeated_in_the_notes(
    tmp_path: Path, clock: ManualClock
) -> None:
    """agy streams the whole answer as chunks around its tool calls and then reports it again as
    the turn's text, with other blank lines: the notes must not carry the answer a second time."""
    hydrogen = fake_brain(
        Vendor.AGY,
        Reply(
            "Plan:\n- one\n- two\n\nSubmitted.",
            steps=("Plan:", "- one", ToolAction("unattended", "{}"), "- two", "Submitted."),
        ),
    )
    claude = fake_brain(Vendor.CLAUDE, default_text="ok")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    try:
        round_ = await say(rig, "plan it", GEMINI)
        await poll_until(lambda: answered(rig, round_, GEMINI))
        assert rig.texts("gemini", "message") == ["Plan:\n- one\n- two\n\nSubmitted."]
        notes = rig.texts("gemini", "notes")
        assert notes == ["[unattended] {}"]
    finally:
        await rig.close()


def _sent_texts(rig: BrainRig, member: ChatMember) -> list[str]:
    driver = rig.drivers[member]
    assert isinstance(driver, FakeDriver)
    return [c.input.text for c in driver.calls if c.method == "send" and c.input is not None]


def _progress_texts(rig: BrainRig) -> list[str]:
    return [
        ChatProgress.model_validate(e.payload).text
        for e in rig.kernel.events()
        if e.type is EventType.CHAT_PROGRESS
    ]


async def test_a_turn_that_only_read_a_file_is_continued_once(
    tmp_path: Path, clock: ManualClock
) -> None:
    hydrogen = fake_brain(
        Vendor.AGY,
        Reply("", steps=(ToolAction("Read file", "unattended.json"),)),
        Reply("Plan submitted."),
    )
    claude = fake_brain(Vendor.CLAUDE, default_text="ok")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    try:
        round_ = await say(rig, "tonight unattended", GEMINI)
        await poll_until(lambda: answered(rig, round_, GEMINI))
        sent = _sent_texts(rig, GEMINI)
        assert len(sent) == 2 and "tonight unattended" in sent[0]
        assert "请继续完成用户的请求" in sent[1]
        assert rig.texts("gemini", "message") == ["Plan submitted."]
        assert any("自动继续" in text for text in _progress_texts(rig))
    finally:
        await rig.close()


async def test_a_silent_turn_is_continued_at_most_once_per_message(
    tmp_path: Path, clock: ManualClock
) -> None:
    hydrogen = fake_brain(Vendor.AGY, Reply(""), Reply(""), Reply("never asked"))
    claude = fake_brain(Vendor.CLAUDE, default_text="ok")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    try:
        round_ = await say(rig, "hello", GEMINI)
        await poll_until(lambda: answered(rig, round_, GEMINI))
        assert len(_sent_texts(rig, GEMINI)) == 2  # the original and one continuation
        assert rig.texts("gemini", "message") == ["(这一轮没有给出文字回答。)"]
    finally:
        await rig.close()


async def test_a_turn_with_only_a_progress_line_is_continued_for_its_answer(
    tmp_path: Path, clock: ManualClock
) -> None:
    """T-069: Hydrogen read a few files, said so in a ``<progress>`` line and stopped."""
    said = "<progress>先读几个文件</progress>"
    hydrogen = fake_brain(
        Vendor.AGY,
        Reply(said, steps=(ToolAction("Read file", "a.py"), said)),
        Reply("答案在这里。"),
    )
    claude = fake_brain(Vendor.CLAUDE, default_text="ok")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    try:
        round_ = await say(rig, "看一下", GEMINI)
        await poll_until(lambda: answered(rig, round_, GEMINI))
        sent = _sent_texts(rig, GEMINI)
        assert len(sent) == 2 and "请继续完成用户的请求" in sent[1]
        assert rig.texts("gemini", "message") == ["答案在这里。"]
        progress = _progress_texts(rig)
        assert progress.count("先读几个文件") == 1  # shown once, not again with the answer
        assert any("自动继续" in text for text in progress)
    finally:
        await rig.close()


async def test_a_progress_only_turn_is_continued_at_most_once_per_message(
    tmp_path: Path, clock: ManualClock
) -> None:
    said = "<progress>还在看</progress>"
    hydrogen = fake_brain(
        Vendor.AGY, Reply(said, steps=(said,)), Reply(said, steps=(said,)), Reply("never asked")
    )
    claude = fake_brain(Vendor.CLAUDE, default_text="ok")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    try:
        round_ = await say(rig, "hello", GEMINI)
        await poll_until(lambda: answered(rig, round_, GEMINI))
        assert len(_sent_texts(rig, GEMINI)) == 2
        assert rig.texts("gemini", "message") == ["(这一轮没有给出文字回答。)"]
    finally:
        await rig.close()


async def test_a_turn_with_progress_and_an_answer_is_not_continued(
    tmp_path: Path, clock: ManualClock
) -> None:
    hydrogen = fake_brain(
        Vendor.AGY,
        Reply("<progress>读文件</progress>\n\n结论如下。", steps=("<progress>读文件</progress>",)),
        Reply("never asked"),
    )
    claude = fake_brain(Vendor.CLAUDE, default_text="ok")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    try:
        round_ = await say(rig, "hello", GEMINI)
        await poll_until(lambda: answered(rig, round_, GEMINI))
        assert len(_sent_texts(rig, GEMINI)) == 1
        assert rig.texts("gemini", "message") == ["结论如下。"]
    finally:
        await rig.close()


async def test_a_turn_that_called_an_orchestra_tool_is_not_continued(
    tmp_path: Path, clock: ManualClock
) -> None:
    hydrogen = fake_brain(
        Vendor.AGY, Reply("", steps=(ToolAction("MCP Tool task_retry", "T-0032"),)), Reply("x")
    )
    claude = fake_brain(Vendor.CLAUDE, default_text="ok")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    try:
        round_ = await say(rig, "retry it", GEMINI)
        await poll_until(lambda: answered(rig, round_, GEMINI))
        assert len(_sent_texts(rig, GEMINI)) == 1
    finally:
        await rig.close()
