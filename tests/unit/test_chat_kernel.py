"""The chat commands on a live kernel: rounds, delivery, turns, interjections, reports, restart."""

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from orchestra.kernel.chat import ChatCommands, ChatError, ChatReporter
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import CommandRejectedError, Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers import InvalidEventError, RejectCode, replay
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.chat import BrainTurnOutput, ChatMessageBody, DeliveryPackage
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ChatConfig
from orchestra.schemas.events import BrainActor, Event, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BothMode,
    BranchCreated,
    ChatAuthor,
    ChatKind,
    ChatMember,
    ChatMessage,
    ConsentChannel,
    IntegrationMerged,
    IntegrationRequested,
    MissionActivated,
    MissionCreated,
    SeatClaimed,
    TaskSubmitted,
    UserConsent,
    typed_draft,
)

from support import (
    COMMANDER,
    COMMANDER_ID,
    KERNEL,
    TOKEN,
    USER,
    drive_kernel,
    mission_spec,
    task_spec,
)

CLAUDE, GEMINI = ChatMember.CLAUDE, ChatMember.GEMINI
SESSIONS = {CLAUDE: "chat-c", GEMINI: "chat-h"}


class Rig:
    """A kernel with its chat commands, reporter and the project directory."""

    def __init__(self, kernel: Kernel, config: ChatConfig | None = None) -> None:
        self.kernel = kernel
        pair = (ChatMember.CLAUDE, ChatMember.GEMINI)
        self.chat = ChatCommands(Commands(kernel), config or ChatConfig(sequential_order=pair))
        self.reporter = ChatReporter(self.chat)
        kernel.subscribe(self.reporter.on_event)

    async def say(self, text: str, *mentions: ChatMember, both: BothMode | None = None) -> int:
        sent = await self.chat.send_user_message(
            ChatMessageBody(text=text, mentions=mentions, both=both)
        )
        return sent.round

    async def sent(self, member: ChatMember) -> DeliveryPackage:
        """Take the member's next package and confirm it."""
        package = await self.chat.next_delivery(member)
        assert package is not None
        await self.chat.confirm_delivery(package)
        return package

    async def answer(
        self, member: ChatMember, round_: int, text: str, *, notes: str = ""
    ) -> tuple[Event, ...]:
        return await self.chat.submit_turn(
            BrainTurnOutput(
                member=member, session=SESSIONS[member], round=round_, notes=notes, final_text=text
            )
        )

    def messages(self) -> list[tuple[Event, ChatMessage]]:
        found: list[tuple[Event, ChatMessage]] = []
        for event in self.kernel.events():
            if event.type is EventType.CHAT_MESSAGE:
                found.append((event, ChatMessage.model_validate(event.payload)))
        return found

    def types(self) -> list[EventType]:
        return [e.type for e in self.kernel.events()]


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def rig(kernel: Kernel) -> Rig:
    return Rig(kernel)


async def start_mission(kernel: Kernel, *, seat_entry: str | None = None) -> None:
    await kernel.emit(
        typed_draft(MissionCreated(spec=mission_spec()), actor=USER, mission="M-0001")
    )
    await kernel.emit(
        typed_draft(BranchCreated(title="main"), actor=USER, mission="M-0001", branch="B-01")
    )
    await kernel.emit(typed_draft(MissionActivated(), actor=USER, mission="M-0001"))
    holder = COMMANDER_ID.model_copy(update={"entry": seat_entry or COMMANDER_ID.entry})
    await kernel.emit(
        typed_draft(
            SeatClaimed(holder=holder, token_sha256=TOKEN), actor=COMMANDER, mission="M-0001"
        )
    )


# ---------------------------------------------------------------------------- recipients


async def test_the_default_member_answers_a_message_with_no_mention(rig: Rig) -> None:
    sent = await rig.chat.send_user_message(ChatMessageBody(text="hello"))
    assert sent.message == "C-0001"
    assert (sent.round, sent.to, sent.queued_for, sent.interjection) == (1, (CLAUDE,), (), False)
    assert rig.kernel.state.chat.rounds[1].receivers == (CLAUDE,)


async def test_the_default_member_is_configurable(kernel: Kernel) -> None:
    rig = Rig(kernel, ChatConfig(default_member=GEMINI))
    sent = await rig.chat.send_user_message(ChatMessageBody(text="hello"))
    assert sent.to == (GEMINI,)


async def test_a_mention_picks_the_member(rig: Rig) -> None:
    sent = await rig.chat.send_user_message(
        ChatMessageBody(text="@hydrogen hi", mentions=(GEMINI,))
    )
    assert sent.to == (GEMINI,)


async def test_the_chat_session_that_commands_answers_when_nobody_is_mentioned(
    kernel: Kernel,
) -> None:
    await start_mission(kernel, seat_entry="chat")
    rig = Rig(kernel, ChatConfig(default_member=GEMINI))
    sent = await rig.chat.send_user_message(ChatMessageBody(text="status?"))
    assert sent.to == (CLAUDE,)  # the seat holder is Claude's chat session
    message = rig.messages()[0][0]
    assert message.mission == "M-0001"  # the message carries the active mission


async def test_a_native_commander_leaves_it_to_the_default(kernel: Kernel) -> None:
    await start_mission(kernel)
    rig = Rig(kernel, ChatConfig(default_member=GEMINI))
    sent = await rig.chat.send_user_message(ChatMessageBody(text="status?"))
    assert sent.to == (GEMINI,)


# ---------------------------------------------------------------------------- delivery


async def test_a_delivery_is_sent_confirmed_and_not_repeated(rig: Rig) -> None:
    await rig.say("first")
    package = await rig.chat.next_delivery(CLAUDE)
    assert package is not None
    assert (package.round, package.messages) == (1, ("C-0001",))
    assert package.text == "[用户 · 00:00]\nfirst"
    again = await rig.chat.next_delivery(CLAUDE)
    assert again == package  # nothing confirmed yet
    assert rig.kernel.state.chat.cursor(CLAUDE) == 0
    await rig.chat.confirm_delivery(package)
    assert rig.kernel.state.chat.cursor(CLAUDE) == package.upto_seq
    assert await rig.chat.next_delivery(CLAUDE) is None
    assert await rig.chat.next_delivery(GEMINI) is None  # nothing was for Hydrogen's round
    assert rig.types()[-1] is EventType.CHAT_DELIVERED


async def test_only_a_brain_is_sent_messages(rig: Rig) -> None:
    with pytest.raises(ChatError) as info:
        await rig.chat.next_delivery(ChatMember.USER)
    assert info.value.hint


async def test_a_resend_is_marked_uncertain_and_the_mark_is_logged(rig: Rig) -> None:
    await rig.say("first")
    package = await rig.chat.next_delivery(CLAUDE, uncertain=True)
    assert package is not None and package.uncertain
    assert package.text.startswith("[注意")
    await rig.chat.confirm_delivery(package)
    last = list(rig.kernel.events())[-1]
    assert last.payload["uncertain"] is True


async def test_the_package_does_not_hold_the_members_own_words(rig: Rig) -> None:
    round_ = await rig.say("one")
    await rig.sent(CLAUDE)
    await rig.answer(CLAUDE, round_, "Claude says hi")
    await rig.say("two", GEMINI)
    package = await rig.chat.next_delivery(GEMINI)
    assert package is not None
    assert "Claude says hi" in package.text and "[Claude" in package.text
    await rig.say("three")
    nxt = await rig.chat.next_delivery(CLAUDE)
    assert nxt is not None
    assert "Claude says hi" not in nxt.text
    assert "two" in nxt.text and "three" in nxt.text


async def test_the_delivery_survives_a_restart(tmp_path: Path, clock: ManualClock) -> None:
    async with Kernel.open(tmp_path, clock=clock) as first:
        rig = Rig(first)
        round_ = await rig.say("one")
        await rig.sent(CLAUDE)
        await rig.answer(CLAUDE, round_, "answer one")
        await rig.say("two", GEMINI)
        await rig.say("three", GEMINI)
        before = await rig.chat.next_delivery(GEMINI)
        assert before is not None
        await rig.chat.confirm_delivery(before)
        claude_before = await rig.chat.next_delivery(CLAUDE)
    async with Kernel.open(tmp_path, clock=clock) as second:
        again = Rig(second)
        assert second.state.chat.cursor(GEMINI) == before.upto_seq
        assert await again.chat.next_delivery(GEMINI) is None  # busy, not sent twice
        assert await again.chat.next_delivery(CLAUDE) == claude_before


# ---------------------------------------------------------------------------- a turn


async def test_a_turn_writes_progress_notes_and_the_answer(rig: Rig) -> None:
    round_ = await rig.say("do it")
    await rig.sent(CLAUDE)
    written = await rig.chat.submit_turn(
        BrainTurnOutput(
            member=CLAUDE,
            session="chat-c",
            round=round_,
            progress=("from the host",),
            notes="Let me look.\n<progress>reading the code</progress>\nGot it.",
            final_text="Done.\n<progress>last bit</progress>",
        )
    )
    kinds = [(e.type, e.payload.get("kind"), e.payload["text"]) for e in written]
    assert kinds == [
        (EventType.CHAT_PROGRESS, None, "from the host"),
        (EventType.CHAT_PROGRESS, None, "reading the code"),
        (EventType.CHAT_PROGRESS, None, "last bit"),
        (EventType.CHAT_MESSAGE, "notes", "Let me look.\n\nGot it."),
        (EventType.CHAT_MESSAGE, "message", "Done."),
    ]
    assert rig.kernel.state.chat.rounds[round_].done == (CLAUDE,)
    answer = written[-1]
    assert answer.actor == BrainActor(vendor=Vendor.CLAUDE, session="chat-c")


async def test_a_turn_without_notes_writes_only_the_answer(rig: Rig) -> None:
    round_ = await rig.say("do it")
    await rig.sent(CLAUDE)
    written = await rig.answer(CLAUDE, round_, "ok")
    assert [e.type for e in written] == [EventType.CHAT_MESSAGE]


async def test_a_turn_for_a_round_not_being_answered_is_refused_and_writes_nothing(
    rig: Rig,
) -> None:
    round_ = await rig.say("do it")
    before = rig.kernel.state.seq
    with pytest.raises(ChatError) as info:
        await rig.answer(CLAUDE, round_, "too early")  # not delivered yet
    assert info.value.hint and "confirm" in info.value.hint.lower()
    await rig.sent(CLAUDE)
    await rig.answer(CLAUDE, round_, "ok")
    with pytest.raises(ChatError):
        await rig.answer(CLAUDE, round_, "twice")
    with pytest.raises(ChatError):
        await rig.answer(GEMINI, round_, "not asked")
    assert rig.kernel.state.seq == before + 2  # the delivery and the one answer, nothing else
    assert not [e for e in rig.kernel.events() if e.type is EventType.COMMAND_REJECTED]


async def test_an_answer_that_is_only_progress_is_refused(rig: Rig) -> None:
    round_ = await rig.say("do it")
    await rig.sent(CLAUDE)
    before = rig.kernel.state.seq
    with pytest.raises(ChatError) as info:
        await rig.answer(CLAUDE, round_, "<progress>only this</progress>")
    assert "answer" in info.value.reason
    assert rig.kernel.state.seq == before


async def test_streamed_progress_is_written_one_by_one(rig: Rig) -> None:
    round_ = await rig.say("do it")
    await rig.sent(CLAUDE)
    event = await rig.chat.write_progress(CLAUDE, "chat-c", round_, "  step one  ")
    assert event.payload["text"] == "step one"
    with pytest.raises(ChatError):
        await rig.chat.write_progress(CLAUDE, "chat-c", round_, "   ")
    with pytest.raises(CommandRejectedError):
        await rig.chat.write_progress(GEMINI, "chat-h", round_, "not asked")


# ---------------------------------------------------------------------------- both answer


async def test_sequential_hydrogen_follows_claude_and_sees_the_answer(rig: Rig) -> None:
    round_ = await rig.say("compare", both=BothMode.SEQUENTIAL)
    assert await rig.chat.next_delivery(GEMINI) is None
    await rig.sent(CLAUDE)
    assert await rig.chat.next_delivery(GEMINI) is None
    await rig.answer(CLAUDE, round_, "Claude's take")
    package = await rig.sent(GEMINI)
    assert "compare" in package.text and "Claude's take" in package.text
    await rig.answer(GEMINI, round_, "Hydrogen's take")
    assert not any(e.type is EventType.CHAT_REVEALED for e in rig.kernel.events())


async def test_the_sequential_order_is_configurable(kernel: Kernel) -> None:
    rig = Rig(kernel, ChatConfig(sequential_order=(GEMINI, CLAUDE)))
    round_ = await rig.say("compare", both=BothMode.SEQUENTIAL)
    assert await rig.chat.next_delivery(CLAUDE) is None
    await rig.sent(GEMINI)
    await rig.answer(GEMINI, round_, "H first")
    package = await rig.sent(CLAUDE)
    assert "H first" in package.text


async def test_the_user_can_name_who_answers_first_and_the_order_is_in_the_log(
    rig: Rig,
) -> None:
    round_ = await rig.say("compare", GEMINI, CLAUDE, both=BothMode.SEQUENTIAL)
    assert rig.kernel.state.chat.rounds[round_].receivers == (GEMINI, CLAUDE)
    event = next(e for e in rig.kernel.events() if e.type is EventType.CHAT_MESSAGE)
    assert event.payload["to"] == ["gemini", "claude"]  # a replay and the page read it here
    replayed = replay(list(rig.kernel.events()))  # the order needs no field of its own
    assert replayed.chat.rounds[round_].receivers == (GEMINI, CLAUDE)
    assert await rig.chat.next_delivery(CLAUDE) is None
    await rig.sent(GEMINI)
    await rig.answer(GEMINI, round_, "H first")
    assert "H first" in (await rig.sent(CLAUDE)).text


async def test_a_blind_round_keeps_the_configured_order_whatever_was_named(rig: Rig) -> None:
    round_ = await rig.say("compare", GEMINI, CLAUDE, both=BothMode.BLIND)
    assert rig.kernel.state.chat.rounds[round_].receivers == (CLAUDE, GEMINI)


async def test_blind_answers_stay_apart_until_both_are_in(rig: Rig) -> None:
    round_ = await rig.say("compare", both=BothMode.BLIND)
    claude, hydrogen = await rig.sent(CLAUDE), await rig.sent(GEMINI)
    assert claude.text == hydrogen.text
    first = await rig.answer(CLAUDE, round_, "secret from Claude")
    assert first[-1].payload["sealed"] is True
    assert not any(e.type is EventType.CHAT_REVEALED for e in rig.kernel.events())
    await rig.say("one more", GEMINI)  # arrives while Hydrogen is writing
    assert await rig.chat.next_delivery(GEMINI) is None
    second = await rig.answer(GEMINI, round_, "secret from Hydrogen")
    assert second[-2].payload["sealed"] is True
    assert second[-1].type is EventType.CHAT_REVEALED
    assert rig.kernel.state.chat.rounds[round_].revealed
    package = await rig.chat.next_delivery(GEMINI)
    assert package is not None and package.round == 2
    assert "secret from Claude" in package.text  # public now
    assert "secret from Hydrogen" not in package.text
    await rig.chat.confirm_delivery(package)
    await rig.say("and you?", CLAUDE)
    claude_next = await rig.chat.next_delivery(CLAUDE)
    assert claude_next is not None
    assert "secret from Hydrogen" in claude_next.text and "one more" in claude_next.text


async def test_a_reveal_a_crash_left_out_is_completed(rig: Rig) -> None:
    round_ = await rig.say("compare", both=BothMode.BLIND)
    await rig.sent(CLAUDE)
    await rig.sent(GEMINI)
    await rig.answer(CLAUDE, round_, "one")
    # The second answer is committed but the reveal was never written.
    draft = typed_draft(
        ChatMessage(
            id="C-0003",
            author=ChatAuthor.GEMINI,
            text="two",
            round=round_,
            sealed=True,
        ),
        actor=BrainActor(vendor=Vendor.AGY, session="chat-h"),
    )
    await rig.kernel.emit(draft)
    assert not rig.kernel.state.chat.rounds[round_].revealed
    revealed = await rig.chat.recover()
    assert [e.type for e in revealed] == [EventType.CHAT_REVEALED]
    assert await rig.chat.recover() == []


# ---------------------------------------------------------------------------- interjections


async def test_a_message_for_a_busy_claude_joins_his_round(rig: Rig) -> None:
    round_ = await rig.say("long job")
    await rig.sent(CLAUDE)
    sent = await rig.chat.send_user_message(ChatMessageBody(text="and also this"))
    assert (sent.round, sent.interjection, sent.queued_for) == (round_, True, ())
    assert rig.kernel.state.chat.last_round == 1
    assert await rig.chat.next_delivery(CLAUDE) is None
    package = await rig.chat.take_interjections(CLAUDE)
    assert package is not None and package.interjection and package.round == round_
    assert "and also this" in package.text and "long job" not in package.text
    await rig.chat.confirm_delivery(package)
    assert await rig.chat.take_interjections(CLAUDE) is None
    await rig.answer(CLAUDE, round_, "done, both")
    assert await rig.chat.take_interjections(CLAUDE) is None  # no longer answering


async def test_an_answer_waits_for_what_the_user_added_and_the_brain_was_not_sent(
    rig: Rig,
) -> None:
    round_ = await rig.say("job")
    await rig.sent(CLAUDE)
    await rig.chat.send_user_message(ChatMessageBody(text="late thought"))
    output = BrainTurnOutput(
        member=CLAUDE, session=SESSIONS[CLAUDE], round=round_, notes="looked", final_text="done"
    )
    result = await rig.chat.hand_back(output)
    assert result.follow is not None and result.follow.interjection
    assert "late thought" in result.follow.text and "job" not in result.follow.text
    assert [e.type for e in result.written] == [EventType.CHAT_MESSAGE]  # the notes only
    assert rig.kernel.state.chat.busy_round(CLAUDE) is not None  # not answered
    with pytest.raises(ChatError, match="added to round"):
        await rig.answer(CLAUDE, round_, "done")
    await rig.chat.confirm_delivery(result.follow)
    await rig.answer(CLAUDE, round_, "done, late thought included")
    assert rig.kernel.state.chat.busy_round(CLAUDE) is None


async def test_the_reducer_refuses_an_answer_that_leaves_an_interjection_unsent(rig: Rig) -> None:
    round_ = await rig.say("job")
    await rig.sent(CLAUDE)
    await rig.chat.send_user_message(ChatMessageBody(text="late thought"))
    answer = typed_draft(
        ChatMessage(id="C-0003", author=ChatAuthor.CLAUDE, text="done", round=round_),
        actor=BrainActor(vendor=Vendor.CLAUDE, session=SESSIONS[CLAUDE]),
    )
    with pytest.raises(InvalidEventError) as caught:
        await rig.kernel.emit(answer)
    assert caught.value.code is RejectCode.CONFLICT and "added to round" in caught.value.reason
    # the kernel may still close the round (the turn failed): what was added stays unsent
    closed = await rig.chat.close_round(CLAUDE, round_, "(failed)")
    assert len(closed) == 1 and closed[0].actor == KernelActor()
    assert rig.kernel.state.chat.busy_round(CLAUDE) is None
    await rig.say("next topic")
    package = await rig.chat.next_delivery(CLAUDE)
    assert package is not None and "late thought" in package.text and "next topic" in package.text


async def test_the_kernel_closes_an_unsent_part_of_a_blind_round_and_reveals_it(rig: Rig) -> None:
    round_ = await rig.say("q", both=BothMode.BLIND)
    await rig.sent(CLAUDE)
    await rig.answer(CLAUDE, round_, "claude's view")
    assert not rig.kernel.state.chat.rounds[round_].revealed
    written = await rig.chat.close_round(GEMINI, round_, "(could not start)")
    assert [e.type for e in written] == [EventType.CHAT_MESSAGE, EventType.CHAT_REVEALED]
    assert ChatMessage.model_validate(written[0].payload).sealed
    current = rig.kernel.state.chat.rounds[round_]
    assert current.revealed and GEMINI in current.delivered and GEMINI in current.done
    assert await rig.chat.close_round(GEMINI, round_, "again") == ()  # closed already
    assert await rig.chat.next_delivery(GEMINI) is None  # nothing held for it
    nxt = await rig.say("and now?", GEMINI)
    package = await rig.sent(GEMINI)
    # what it missed comes with its next package; its own placeholder does not
    assert package.round == nxt and "claude's view" in package.text
    assert "could not start" not in package.text


async def test_only_the_kernel_writes_a_placeholder_and_only_as_an_answer(rig: Rig) -> None:
    round_ = await rig.say("q", GEMINI)
    notes = typed_draft(
        ChatMessage(
            id="C-0002", author=ChatAuthor.GEMINI, text="n", round=round_, kind=ChatKind.NOTES
        ),
        actor=KERNEL,
    )
    with pytest.raises(InvalidEventError, match="placeholder"):
        await rig.kernel.emit(notes)
    by_user = typed_draft(
        ChatMessage(id="C-0002", author=ChatAuthor.GEMINI, text="x", round=round_),
        actor=USER,
    )
    with pytest.raises(InvalidEventError) as caught:
        await rig.kernel.emit(by_user)
    assert caught.value.code is RejectCode.NOT_AUTHORIZED
    other = typed_draft(
        ChatMessage(id="C-0002", author=ChatAuthor.CLAUDE, text="x", round=round_), actor=KERNEL
    )
    with pytest.raises(InvalidEventError, match="was not asked"):
        await rig.kernel.emit(other)


async def test_a_message_to_claude_in_a_blind_round_opens_a_round_of_its_own(rig: Rig) -> None:
    round_ = await rig.say("q", both=BothMode.BLIND)
    await rig.sent(CLAUDE)
    sent = await rig.chat.send_user_message(ChatMessageBody(text="also"))
    assert (sent.round, sent.interjection, sent.queued_for) == (round_ + 1, False, (CLAUDE,))


async def test_a_hand_back_cut_short_by_a_crash_does_not_write_its_parts_twice(
    rig: Rig,
) -> None:
    round_ = await rig.say("job")
    await rig.sent(CLAUDE)
    # the first hand-back got as far as the progress and the notes, then the kernel went down
    await rig.chat.write_progress(CLAUDE, SESSIONS[CLAUDE], round_, "step one")
    notes = typed_draft(
        ChatMessage(
            id="C-0002", author=ChatAuthor.CLAUDE, text="looked", round=round_, kind=ChatKind.NOTES
        ),
        actor=BrainActor(vendor=Vendor.CLAUDE, session=SESSIONS[CLAUDE]),
    )
    await rig.kernel.emit(notes)
    # after the restart the brain hands back the same turn again
    again = BrainTurnOutput(
        member=CLAUDE,
        session=SESSIONS[CLAUDE],
        round=round_,
        progress=("step one", "step two"),
        notes="looked",
        final_text="done",
    )
    written = await rig.chat.submit_turn(again)
    kinds = [(e.type, e.payload.get("kind")) for e in written]
    assert kinds == [(EventType.CHAT_PROGRESS, None), (EventType.CHAT_MESSAGE, "message")]
    assert written[0].payload["text"] == "step two"


async def test_a_message_for_a_busy_hydrogen_is_queued_for_its_next_round(rig: Rig) -> None:
    first = await rig.say("slow job", GEMINI)
    await rig.sent(GEMINI)
    sent = await rig.chat.send_user_message(ChatMessageBody(text="then this", mentions=(GEMINI,)))
    assert (sent.round, sent.interjection, sent.queued_for) == (first + 1, False, (GEMINI,))
    assert await rig.chat.take_interjections(GEMINI) is None
    assert await rig.chat.next_delivery(GEMINI) is None
    history = await rig.chat.history()
    assert history.messages[-1].waiting_for == (GEMINI,)
    await rig.answer(GEMINI, first, "first done")
    package = await rig.sent(GEMINI)
    assert package.round == first + 1 and "then this" in package.text
    assert (await rig.chat.history()).messages[1].waiting_for == ()


async def test_both_answers_asked_of_a_busy_member_queue_for_it(rig: Rig) -> None:
    await rig.say("one", CLAUDE)
    await rig.sent(CLAUDE)
    sent = await rig.chat.send_user_message(ChatMessageBody(text="both?", both=BothMode.BLIND))
    assert sent.queued_for == (CLAUDE,) and sent.round == 2 and not sent.interjection


# ---------------------------------------------------------------------------- system reports


async def verified_task(kernel: Kernel, task: str = "T-0001") -> None:
    await kernel.emit(
        typed_draft(TaskSubmitted(spec=task_spec(task)), actor=COMMANDER, mission="M-0001")
    )
    await drive_kernel(kernel, task, TaskStatus.VERIFIED)


def report_lines(rig: Rig) -> list[str]:
    path = rig.reporter.path
    return path.read_text(encoding="utf-8").splitlines() if path.is_file() else []


async def test_a_verified_task_is_reported(kernel: Kernel) -> None:
    await start_mission(kernel)
    rig = Rig(kernel)
    await verified_task(kernel)
    [(event, message)] = rig.messages()
    assert message.kind is ChatKind.REPORT and message.author == "system"
    assert event.actor.kind == "kernel"
    assert message.report is not None
    assert (message.report.source_type, message.report.task, message.report.status) == (
        "task.verified",
        "T-0001",
        "verified",
    )
    assert "T-0001" in message.text and "work T-0001" in message.text
    assert event.mission == "M-0001"
    [line] = report_lines(rig)
    assert "task.verified" in line and "T-0001" in line and "[C-0001]" in line
    source = next(e for e in kernel.events() if e.type is EventType.TASK_VERIFIED)
    assert message.report.source_seq == source.seq
    assert line.startswith("- 2026-01-01T00:00:00")


async def test_a_failed_task_an_approval_and_a_merge_are_reported(kernel: Kernel) -> None:
    await start_mission(kernel)
    rig = Rig(kernel)
    await kernel.emit(
        typed_draft(TaskSubmitted(spec=task_spec("T-0001")), actor=COMMANDER, mission="M-0001")
    )
    await drive_kernel(kernel, "T-0001", TaskStatus.FAILED)
    await kernel.emit(
        typed_draft(
            ApprovalRequested(approval="A-0001", kind=ApprovalKind.OTHER, question="Spend more?"),
            actor=COMMANDER,
            mission="M-0001",
        )
    )
    await verified_task(kernel, "T-0002")
    await kernel.emit(
        typed_draft(
            IntegrationRequested(task="T-0002"), actor=COMMANDER, mission="M-0001", branch="B-01"
        )
    )
    await kernel.emit(
        typed_draft(
            IntegrationMerged(task="T-0002", commit="abcdef0123456789"),
            actor=KERNEL,
            mission="M-0001",
            branch="B-01",
        )
    )
    reports = [m.report for _, m in rig.messages() if m.report is not None]
    assert [(r.source_type, r.status) for r in reports] == [
        ("task.failed", "failed"),
        ("approval.requested", "pending"),
        ("task.verified", "verified"),
        ("integration.merged", "merged"),
    ]
    texts = [m.text for _, m in rig.messages()]
    assert "A-0001" in texts[1] and "Spend more?" in texts[1]
    assert "abcdef01" in texts[3]
    assert len(report_lines(rig)) == 4
    assert [line.rsplit("[", 1)[1] for line in report_lines(rig)] == [
        "C-0001]",
        "C-0002]",
        "C-0003]",
        "C-0004]",
    ]


async def test_other_events_make_no_report(kernel: Kernel) -> None:
    await start_mission(kernel)
    rig = Rig(kernel)
    await kernel.emit(
        typed_draft(TaskSubmitted(spec=task_spec("T-0001")), actor=COMMANDER, mission="M-0001")
    )
    await drive_kernel(kernel, "T-0001", TaskStatus.RUNNING)
    assert rig.messages() == []
    assert report_lines(rig) == []


async def test_reports_reach_the_brains_in_their_packages(kernel: Kernel) -> None:
    await start_mission(kernel)
    rig = Rig(kernel)
    await verified_task(kernel)
    await rig.say("what happened?")
    package = await rig.chat.next_delivery(CLAUDE)
    assert package is not None
    assert "[系统" in package.text and "T-0001" in package.text and "what happened?" in package.text


async def test_an_event_is_reported_once_even_when_seen_again(kernel: Kernel) -> None:
    await start_mission(kernel)
    rig = Rig(kernel)
    await verified_task(kernel)
    source = next(e for e in kernel.events() if e.type is EventType.TASK_VERIFIED)
    await rig.reporter.on_event(source, kernel.state)  # delivered again
    assert len(rig.messages()) == 1
    assert len(report_lines(rig)) == 1
    stale = kernel.state.model_copy(
        update={"chat": kernel.state.chat.model_copy(update={"reported": ()})}
    )
    await rig.reporter.on_event(source, stale)  # even with a stale view the reducer says no
    assert len(rig.messages()) == 1
    assert not [e for e in kernel.events() if e.type is EventType.COMMAND_REJECTED]


async def test_a_restart_does_not_repeat_reports(tmp_path: Path, clock: ManualClock) -> None:
    async with Kernel.open(tmp_path, clock=clock) as first:
        await start_mission(first)
        rig = Rig(first)
        await verified_task(first)
        before = report_lines(rig)
    async with Kernel.open(tmp_path, clock=clock) as second:
        again = Rig(second)
        assert await again.reporter.catch_up(second.events()) == 0
        assert again.reporter.sync(second.events()) == 0
        assert report_lines(again) == before
        assert len(again.messages()) == 1
        await verified_task(second, "T-0002")
        assert len(again.messages()) == 2
        assert len(report_lines(again)) == 2


async def test_catch_up_writes_the_report_a_crash_left_out(
    tmp_path: Path, clock: ManualClock
) -> None:
    async with Kernel.open(tmp_path, clock=clock) as first:
        await start_mission(first)
        Rig(first)
        await verified_task(first)
    async with Kernel.open(tmp_path, clock=clock) as second:
        await verified_task(second, "T-0002")  # no reporter: the crash window
        again = Rig(second)
        assert len(again.messages()) == 1
        assert await again.reporter.catch_up(second.events()) == 1
        assert await again.reporter.catch_up(second.events()) == 0
        assert [m.report.task for _, m in again.messages() if m.report] == ["T-0001", "T-0002"]
        assert len(report_lines(again)) == 2


async def test_catch_up_reports_nothing_when_no_report_exists_yet(kernel: Kernel) -> None:
    await start_mission(kernel)
    await verified_task(kernel)  # no reporter was listening
    rig = Rig(kernel)
    assert await rig.reporter.catch_up(kernel.events()) == 0
    assert rig.messages() == []


async def test_sync_restores_report_lines_a_crash_left_out(kernel: Kernel) -> None:
    await start_mission(kernel)
    rig = Rig(kernel)
    await verified_task(kernel)
    rig.reporter.path.unlink()
    assert rig.reporter.sync(kernel.events()) == 1
    assert len(report_lines(rig)) == 1
    assert rig.reporter.sync(kernel.events()) == 0


# ---------------------------------------------------------------------------- history


async def test_the_history_projects_the_log_in_order(rig: Rig) -> None:
    round_ = await rig.say("hello")
    await rig.sent(CLAUDE)
    await rig.chat.submit_turn(
        BrainTurnOutput(
            member=CLAUDE,
            session="chat-c",
            round=round_,
            notes="n <progress>p</progress>",
            final_text="answer",
        )
    )
    history = await rig.chat.history()
    assert [m.id for m in history.messages] == ["C-0001", "C-0002", "C-0003"]
    assert [m.kind for m in history.messages] == [
        ChatKind.MESSAGE,
        ChatKind.NOTES,
        ChatKind.MESSAGE,
    ]
    assert [p.text for p in history.progress] == ["p"]
    assert history.last_seq == rig.kernel.state.seq
    assert history.messages[0].text == "hello" and history.messages[0].to == (CLAUDE,)
    tail = await rig.chat.history(after=history.messages[1].seq)
    assert [m.id for m in tail.messages] == ["C-0003"]
    assert (await rig.chat.history(after=history.last_seq)).messages == ()
    cut = await rig.chat.history(limit=1)
    assert cut.more and [m.id for m in cut.messages] == ["C-0001"]
    rest = await rig.chat.history(after=cut.last_seq)
    assert [m.id for m in rest.messages] == ["C-0002", "C-0003"] and not rest.more


async def test_a_message_text_is_kept_whole(rig: Rig) -> None:
    text = "line one\n\n  indented\n" + "x" * 5000
    await rig.say(text)
    assert (await rig.chat.history()).messages[0].text == text
    package = await rig.chat.next_delivery(CLAUDE)
    assert package is not None and package.text.endswith(text)


async def test_a_restart_does_not_announce_an_approval_that_ended_while_no_reporter_ran(
    tmp_path: Path, clock: ManualClock
) -> None:
    """Trial log, seq 440 and 480: an approval closed before reports of its kind existed was
    announced as approved by the catch-up after the next restart (T-070)."""
    async with Kernel.open(tmp_path, clock=clock) as first:
        await start_mission(first)
        Rig(first)
        await verified_task(first)  # a report exists: the catch-up has a horizon
    async with Kernel.open(tmp_path, clock=clock) as second:  # an older kernel: no reporter
        ask = ApprovalRequested(approval="A-0001", kind=ApprovalKind.OTHER, question="Go?")
        await second.emit(typed_draft(ask, actor=COMMANDER, mission="M-0001"))
        resolved = ApprovalResolved(
            approval="A-0001",
            approved=True,
            consent=UserConsent(channel=ConsentChannel.CONSOLE),
        )
        await second.emit(typed_draft(resolved, actor=UserActor(entry="console"), mission="M-0001"))
    async with Kernel.open(tmp_path, clock=clock) as third:
        again = Rig(third)
        before = len(again.messages())
        written = await again.reporter.catch_up(third.events())
        texts = [m.text for _, m in again.messages()]
        assert not any("已批准" in text for text in texts), texts
        assert written == 1 and len(again.messages()) == before + 1  # only the announcement


async def test_the_recent_context_has_the_formal_words_of_the_user_and_the_brains(
    rig: Rig,
) -> None:
    for n in range(1, 4):
        round_ = await rig.say(f"question {n}", CLAUDE)
        await rig.sent(CLAUDE)
        await rig.answer(CLAUDE, round_, f"answer {n}", notes=f"thinking {n}")
    last = await rig.say("question 4", CLAUDE)
    assert await rig.chat.recent_context(thread="thread-0") == ""  # no such conversation yet
    context = await rig.chat.recent_context()
    assert context.index("question 1") < context.index("answer 1") < context.index("question 4")
    assert "thinking" not in context  # the working notes are left out
    opener = rig.kernel.state.chat.rounds[last].opener_seq
    before = await rig.chat.recent_context(before_seq=opener)
    assert "answer 3" in before and "question 4" not in before


async def test_the_recent_context_keeps_the_newest_messages_within_its_limits(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(1, 31):
        round_ = await rig.say(f"q{n:02d}", CLAUDE)
        await rig.sent(CLAUDE)
        await rig.answer(CLAUDE, round_, f"a{n:02d}")
    context = await rig.chat.recent_context()
    assert "q30" in context and "a30" in context and "q01" not in context
    assert context.count("[用户") + context.count("[Claude") == 20

    monkeypatch.setattr("orchestra.kernel.chat.CONTEXT_CHARS", 120)
    monkeypatch.setattr("orchestra.kernel.chat.CONTEXT_MESSAGE_CHARS", 10)
    short = await rig.chat.recent_context()
    assert "a30" in short and "q15" not in short
    assert short.count("[用户") + short.count("[Claude") < 20
