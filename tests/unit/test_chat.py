"""The group chat: payloads, the reducer's rules, recipients, <progress> and packages."""

import pytest
from pydantic import ValidationError

from orchestra.kernel.chat import (
    format_message,
    interjection_package,
    next_package,
    resolve_recipients,
    split_progress,
)
from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import ChatState
from orchestra.schemas.chat import BrainTurnOutput, ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ChatConfig
from orchestra.schemas.events import BrainActor, Event, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BothMode,
    ChatAuthor,
    ChatDelivered,
    ChatKind,
    ChatMember,
    ChatMessage,
    ChatProgress,
    ChatReportInfo,
    ChatRevealed,
    SeatClaimed,
    SessionIdentity,
)

from support import TOKEN, TS, Run

CLAUDE, GEMINI, USER_M = ChatMember.CLAUDE, ChatMember.GEMINI, ChatMember.USER
CLAUDE_ACTOR = BrainActor(vendor=Vendor.CLAUDE, session="chat-c")
HYDROGEN_ACTOR = BrainActor(vendor=Vendor.AGY, session="chat-h")
CONFIG = ChatConfig(sequential_order=(CLAUDE, GEMINI))


# ---------------------------------------------------------------------------- split_progress


def test_split_progress_takes_complete_tags_and_keeps_the_notes() -> None:
    progress, rest = split_progress("Looking.\n<progress>Reading the logs</progress>\nThen more.")
    assert progress == ["Reading the logs"]
    assert rest == "Looking.\n\nThen more."


def test_split_progress_several_tags_in_order() -> None:
    progress, rest = split_progress("<progress>one</progress> x <progress> two </progress>")
    assert progress == ["one", "two"]
    assert rest == "x"


def test_an_unclosed_tag_is_plain_text() -> None:
    progress, rest = split_progress("a <progress>never closed")
    assert progress == []
    assert rest == "a <progress>never closed"


def test_a_closing_tag_alone_is_plain_text() -> None:
    assert split_progress("oops </progress> here") == ([], "oops </progress> here")


def test_tags_in_a_fenced_block_do_not_count() -> None:
    text = "before\n```xml\n<progress>example</progress>\n```\nafter"
    assert split_progress(text) == ([], text)


def test_tags_in_a_tilde_fence_and_an_unclosed_fence_do_not_count() -> None:
    tilde = "~~~\n<progress>x</progress>\n~~~\n<progress>y</progress>"
    assert split_progress(tilde) == (["y"], "~~~\n<progress>x</progress>\n~~~")
    unclosed = "```\n<progress>x</progress>\nstill code"
    assert split_progress(unclosed) == ([], unclosed)


def test_a_longer_fence_is_not_closed_by_a_shorter_one() -> None:
    text = "````\n```\n<progress>x</progress>\n````\n<progress>y</progress>"
    assert split_progress(text)[0] == ["y"]


def test_tags_in_inline_code_do_not_count() -> None:
    text = "write `<progress>x</progress>` to report, then <progress>real</progress>"
    progress, rest = split_progress(text)
    assert progress == ["real"]
    assert rest == "write `<progress>x</progress>` to report, then"


def test_double_backtick_span_and_a_lone_backtick() -> None:
    text = "``a ` <progress>x</progress> b`` and it`s <progress>y</progress>"
    assert split_progress(text)[0] == ["y"]


def test_a_closing_tag_inside_code_does_not_close_the_tag() -> None:
    text = "<progress>see `</progress>` here</progress>"
    progress, rest = split_progress(text)
    assert progress == ["see `</progress>` here"]
    assert rest == ""


def test_markup_inside_the_tag_is_kept() -> None:
    progress, _ = split_progress("<progress>ran **tests** <b>ok</b>\nsecond line</progress>")
    assert progress == ["ran **tests** <b>ok</b>\nsecond line"]


def test_nested_open_tags_pair_the_innermost() -> None:
    progress, rest = split_progress("<progress>a <progress>b</progress> c")
    assert progress == ["b"]
    assert rest == "<progress>a  c"


def test_an_empty_progress_is_dropped() -> None:
    assert split_progress("x <progress>  </progress> y") == ([], "x  y")


def test_text_without_tags_is_unchanged() -> None:
    assert split_progress("plain\n\n\n\ntext") == ([], "plain\n\ntext")
    assert split_progress("") == ([], "")


# ---------------------------------------------------------------------------- payload rules


def user_message(**fields: object) -> ChatMessage:
    data: dict[str, object] = {
        "id": "C-0001",
        "author": ChatAuthor.USER,
        "text": "hello",
        "round": 1,
        "to": (CLAUDE,),
    }
    data.update(fields)
    return ChatMessage.model_validate(data)


@pytest.mark.parametrize(
    "fields",
    [
        {"to": ()},
        {"to": (USER_M,)},
        {"to": (CLAUDE, CLAUDE)},
        {"round": 0},
        {"text": "  "},
        {"both": BothMode.BLIND},
        {"queued_for": (GEMINI,)},
        {"sealed": True},
        {"kind": ChatKind.NOTES},
        {"attachments": ("/etc/passwd",)},
        {"attachments": ("../secret.txt",)},
        {"attachments": ("C:\\x\\y.txt",)},
        {"id": "C-1"},
    ],
)
def test_malformed_user_messages_are_refused(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        user_message(**fields)


def test_attachments_inside_the_project_are_accepted() -> None:
    message = user_message(attachments=("uploads/a.png", "notes/b.txt"))
    assert message.attachments == ("uploads/a.png", "notes/b.txt")


def test_other_authors_have_no_receivers_and_reports_need_their_part() -> None:
    with pytest.raises(ValidationError):
        ChatMessage(id="C-0001", author=ChatAuthor.CLAUDE, text="x", round=1, to=(CLAUDE,))
    with pytest.raises(ValidationError):
        ChatMessage(id="C-0001", author=ChatAuthor.SYSTEM, text="x", round=0)  # no report
    with pytest.raises(ValidationError):
        ChatMessage(
            id="C-0001",
            author=ChatAuthor.USER,
            text="x",
            round=1,
            to=(CLAUDE,),
            report=None,
            kind=ChatKind.REPORT,
        )
    info = ChatReportInfo(source_type="task.verified", status="verified", summary="done")
    with pytest.raises(ValidationError):
        ChatMessage(
            id="C-0001",
            author=ChatAuthor.SYSTEM,
            text="x",
            round=1,
            kind=ChatKind.REPORT,
            report=info,
        )
    with pytest.raises(ValidationError):
        ChatMessage(
            id="C-0001",
            author=ChatAuthor.CLAUDE,
            text="x",
            round=0,
            sealed=True,
            kind=ChatKind.REPORT,
        )
    with pytest.raises(ValidationError):
        ChatMessage(id="C-0001", author=ChatAuthor.SYSTEM, text="x", round=0, kind=ChatKind.NOTES)


def test_progress_and_delivery_come_from_brains_only() -> None:
    with pytest.raises(ValidationError):
        ChatProgress(round=1, author=USER_M, text="x")
    with pytest.raises(ValidationError):
        ChatDelivered(member=USER_M, upto_seq=1)


def test_bodies_are_validated() -> None:
    with pytest.raises(ValidationError):
        ChatMessageBody(text=" ")
    with pytest.raises(ValidationError):
        BrainTurnOutput(member=USER_M, session="s", round=1, final_text="x")
    with pytest.raises(ValidationError):
        ChatConfig(default_member=USER_M)
    with pytest.raises(ValidationError):
        ChatConfig(sequential_order=(CLAUDE, CLAUDE))


# ---------------------------------------------------------------------------- recipients


def seat_run(entry: str, harness: Vendor) -> Run:
    run = Run()
    run.mission(seat=False)
    run.do(
        SeatClaimed(
            holder=SessionIdentity(entry=entry, harness=harness, session_key="s"),
            token_sha256=TOKEN,
        ),
        actor=BrainActor(vendor=harness, session="s"),
    )
    return run


def test_a_mention_decides() -> None:
    state = seat_run("chat", Vendor.CLAUDE).state
    assert resolve_recipients(state, (GEMINI,), None, CONFIG) == (GEMINI,)
    assert resolve_recipients(state, (USER_M, GEMINI, GEMINI), None, CONFIG) == (GEMINI,)
    both = resolve_recipients(state, (CLAUDE, GEMINI), None, CONFIG)
    assert both == (CLAUDE, GEMINI)


def test_without_a_mention_the_chat_session_that_commands_answers() -> None:
    assert resolve_recipients(seat_run("chat", Vendor.AGY).state, (), None, CONFIG) == (GEMINI,)
    assert resolve_recipients(seat_run("chat", Vendor.CLAUDE).state, (USER_M,), None, CONFIG) == (
        CLAUDE,
    )


def test_a_native_commander_is_not_in_the_chat_so_the_default_answers() -> None:
    native = seat_run("claude-code", Vendor.CLAUDE).state
    assert resolve_recipients(native, (), None, CONFIG) == (CLAUDE,)
    configured = ChatConfig(default_member=GEMINI)
    assert resolve_recipients(native, (), None, configured) == (GEMINI,)
    assert resolve_recipients(Run().state, (), None, configured) == (GEMINI,)


def test_both_answers_follow_the_configured_order() -> None:
    state = Run().state
    assert resolve_recipients(state, (GEMINI,), BothMode.BLIND, CONFIG) == (CLAUDE, GEMINI)
    flipped = ChatConfig(sequential_order=(GEMINI, CLAUDE))
    assert resolve_recipients(state, (), BothMode.SEQUENTIAL, flipped) == (GEMINI, CLAUDE)


def test_a_sequential_round_goes_in_the_order_the_user_named_the_brains() -> None:
    state = Run().state
    seq = BothMode.SEQUENTIAL
    assert resolve_recipients(state, (GEMINI, CLAUDE), seq, CONFIG) == (GEMINI, CLAUDE)
    assert resolve_recipients(state, (CLAUDE, GEMINI), seq, CONFIG) == (CLAUDE, GEMINI)
    # a repeated name counts once; the first appearance decides
    assert resolve_recipients(state, (GEMINI, CLAUDE, GEMINI), seq, CONFIG) == (
        GEMINI,
        CLAUDE,
    )
    # fewer than two names, or none: the configured order
    assert resolve_recipients(state, (GEMINI,), seq, CONFIG) == (CLAUDE, GEMINI)
    assert resolve_recipients(state, (), seq, CONFIG) == (CLAUDE, GEMINI)
    flipped = ChatConfig(sequential_order=(GEMINI, CLAUDE))
    assert resolve_recipients(state, (), seq, flipped) == (GEMINI, CLAUDE)
    assert resolve_recipients(state, (CLAUDE, GEMINI), seq, flipped) == (CLAUDE, GEMINI)


def test_a_blind_round_ignores_the_order_of_the_names() -> None:
    state = Run().state
    assert resolve_recipients(state, (GEMINI, CLAUDE), BothMode.BLIND, CONFIG) == (
        CLAUDE,
        GEMINI,
    )


# ---------------------------------------------------------------------------- a chat to drive


class Chat:
    """A hand-driven chat on :class:`Run`, to test the reducer and the package rules."""

    def __init__(self) -> None:
        self.run = Run()
        self.run.mission(seat=False)

    @property
    def chat(self) -> ChatState:
        return self.run.state.chat

    def _id(self) -> str:
        return f"C-{self.chat.messages + 1:04d}"

    def user(
        self,
        text: str = "hi",
        *,
        to: tuple[ChatMember, ...] = (CLAUDE,),
        both: BothMode | None = None,
        round_: int | None = None,
        queued: tuple[ChatMember, ...] = (),
    ) -> int:
        number = round_ if round_ is not None else self.chat.last_round + 1
        self.run.do(
            ChatMessage(
                id=self._id(),
                author=ChatAuthor.USER,
                text=text,
                round=number,
                to=to,
                both=both,
                queued_for=queued,
            ),
            actor=UserActor(entry="console"),
        )
        return self.run.state.seq

    def brain(
        self,
        member: ChatMember,
        text: str,
        round_: int,
        *,
        kind: ChatKind = ChatKind.MESSAGE,
        sealed: bool = False,
    ) -> int:
        actor = CLAUDE_ACTOR if member is CLAUDE else HYDROGEN_ACTOR
        self.run.do(
            ChatMessage(
                id=self._id(),
                author=ChatAuthor(member.value),
                text=text,
                round=round_,
                kind=kind,
                sealed=sealed,
            ),
            actor=actor,
        )
        return self.run.state.seq

    def deliver(self, member: ChatMember, upto: int | None = None) -> None:
        self.run.do(
            ChatDelivered(member=member, upto_seq=upto or self.run.state.seq), actor=KernelActor()
        )

    def report(self, source: int | None, text: str = "task done") -> int:
        info = ChatReportInfo(
            source_type="task.verified", source_seq=source, status="verified", summary=text
        )
        self.run.do(
            ChatMessage(
                id=self._id(),
                author=ChatAuthor.SYSTEM,
                text=text,
                round=0,
                kind=ChatKind.REPORT,
                report=info,
            ),
            actor=KernelActor(),
        )
        return self.run.state.seq

    def package(self, member: ChatMember, *, uncertain: bool = False) -> str | None:
        found = next_package(self.chat, member, self.messages(), uncertain=uncertain)
        return None if found is None else found.text

    def messages(self) -> list[tuple[Event, ChatMessage]]:
        return [
            (e, ChatMessage.model_validate(e.payload))
            for e in self.run.events
            if e.type is EventType.CHAT_MESSAGE
        ]


def test_ids_run_on_without_gaps_and_duplicates_are_refused() -> None:
    c = Chat()
    c.user()
    error = c.run.reject(
        ChatMessage(id="C-0001", author=ChatAuthor.USER, text="again", round=2, to=(CLAUDE,)),
        actor=UserActor(entry="console"),
    )
    assert error.code is RejectCode.DUPLICATE
    error = c.run.reject(
        ChatMessage(id="C-0007", author=ChatAuthor.USER, text="skip", round=2, to=(CLAUDE,)),
        actor=UserActor(entry="console"),
    )
    assert error.code is RejectCode.OUT_OF_ORDER
    assert c.chat.messages == 1


def test_a_message_must_come_from_its_author() -> None:
    c = Chat()
    error = c.run.reject(
        ChatMessage(id="C-0001", author=ChatAuthor.USER, text="x", round=1, to=(CLAUDE,)),
        actor=CLAUDE_ACTOR,
    )
    assert error.code is RejectCode.NOT_AUTHORIZED
    error = c.run.reject(
        ChatMessage(id="C-0001", author=ChatAuthor.GEMINI, text="x", round=0),
        actor=CLAUDE_ACTOR,
    )
    assert error.code is RejectCode.NOT_AUTHORIZED


def test_a_user_message_opens_a_round() -> None:
    c = Chat()
    seq = c.user(to=(CLAUDE, GEMINI), both=BothMode.BLIND)
    current = c.chat.rounds[1]
    assert (current.opener_seq, current.receivers, current.both) == (
        seq,
        (CLAUDE, GEMINI),
        BothMode.BLIND,
    )
    assert c.chat.last_round == 1
    error = c.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.USER, text="x", round=5, to=(CLAUDE,)),
        actor=UserActor(entry="console"),
    )
    assert error.code is RejectCode.OUT_OF_ORDER


def test_a_brain_answers_only_a_round_it_was_sent() -> None:
    c = Chat()
    c.user()
    error = c.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.CLAUDE, text="x", round=1),
        actor=CLAUDE_ACTOR,
    )
    assert error.code is RejectCode.ILLEGAL_TRANSITION  # not delivered yet
    c.deliver(CLAUDE)
    wrong = c.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.GEMINI, text="x", round=1),
        actor=HYDROGEN_ACTOR,
    )
    assert wrong.code is RejectCode.NOT_AUTHORIZED
    unknown = c.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.CLAUDE, text="x", round=9), actor=CLAUDE_ACTOR
    )
    assert unknown.code is RejectCode.UNKNOWN_OBJECT
    c.brain(CLAUDE, "answer", 1)
    assert c.chat.rounds[1].done == (CLAUDE,)
    again = c.run.reject(
        ChatMessage(id="C-0003", author=ChatAuthor.CLAUDE, text="twice", round=1),
        actor=CLAUDE_ACTOR,
    )
    assert again.code is RejectCode.ILLEGAL_TRANSITION


def test_a_brain_may_speak_outside_a_round_but_not_seal_there() -> None:
    c = Chat()
    c.brain(CLAUDE, "unprompted", 0)
    error = c.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.CLAUDE, text="x", round=0, sealed=True),
        actor=CLAUDE_ACTOR,
    )
    assert error.code is RejectCode.INVALID_PAYLOAD


def test_delivery_moves_the_cursor_only_forward_and_marks_the_round_sent() -> None:
    c = Chat()
    first = c.user()
    c.deliver(CLAUDE)
    assert c.chat.cursor(CLAUDE) == first
    assert c.chat.rounds[1].delivered == (CLAUDE,)
    assert c.chat.cursor(GEMINI) == 0
    c.deliver(CLAUDE, first)  # a repeat changes nothing
    assert c.chat.cursor(CLAUDE) == first
    assert c.chat.rounds[1].delivered == (CLAUDE,)
    future = c.run.reject(ChatDelivered(member=CLAUDE, upto_seq=999), actor=KernelActor())
    assert future.code is RejectCode.UNKNOWN_OBJECT


def test_progress_needs_a_brain_that_is_answering() -> None:
    c = Chat()
    c.user()
    error = c.run.reject(ChatProgress(round=1, author=CLAUDE, text="x"), actor=CLAUDE_ACTOR)
    assert error.code is RejectCode.ILLEGAL_TRANSITION
    c.deliver(CLAUDE)
    c.run.do(ChatProgress(round=1, author=CLAUDE, text="working"), actor=CLAUDE_ACTOR)
    c.run.do(ChatProgress(round=0, author=CLAUDE, text="free"), actor=CLAUDE_ACTOR)


def test_queue_marks_must_match_who_is_busy() -> None:
    c = Chat()
    c.user(to=(GEMINI,))
    c.deliver(GEMINI)
    stale = c.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.USER, text="x", round=2, to=(GEMINI,)),
        actor=UserActor(entry="console"),
    )
    assert stale.code is RejectCode.CONFLICT
    c.user("again", to=(GEMINI,), queued=(GEMINI,))
    assert c.chat.rounds[2].receivers == (GEMINI,)


def test_only_a_busy_claude_takes_an_interjection() -> None:
    c = Chat()
    c.user(to=(GEMINI,))
    c.deliver(GEMINI)
    nobody = c.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.USER, text="x", round=1, to=(GEMINI,)),
        actor=UserActor(entry="console"),
    )
    assert nobody.code is RejectCode.CONFLICT
    idle = Chat()
    idle.user()
    not_sent = idle.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.USER, text="x", round=1, to=(CLAUDE,)),
        actor=UserActor(entry="console"),
    )
    assert not_sent.code is RejectCode.CONFLICT


def test_a_blind_answer_is_sealed_until_the_reveal() -> None:
    c = Chat()
    c.user(to=(CLAUDE, GEMINI), both=BothMode.BLIND)
    c.deliver(CLAUDE)
    c.deliver(GEMINI)
    open_answer = c.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.CLAUDE, text="x", round=1), actor=CLAUDE_ACTOR
    )
    assert open_answer.code is RejectCode.INVALID_PAYLOAD
    early = c.run.reject(ChatRevealed(round=1), actor=KernelActor())
    assert early.code is RejectCode.ILLEGAL_TRANSITION
    c.brain(CLAUDE, "mine", 1, sealed=True)
    still = c.run.reject(ChatRevealed(round=1), actor=KernelActor())
    assert still.code is RejectCode.ILLEGAL_TRANSITION
    c.brain(GEMINI, "theirs", 1, sealed=True)
    c.run.do(ChatRevealed(round=1), actor=KernelActor())
    assert c.chat.rounds[1].revealed
    twice = c.run.reject(ChatRevealed(round=1), actor=KernelActor())
    assert twice.code is RejectCode.ILLEGAL_TRANSITION
    plain = Chat()
    plain.user()
    plain.deliver(CLAUDE)
    sealed = plain.run.reject(
        ChatMessage(id="C-0002", author=ChatAuthor.CLAUDE, text="x", round=1, sealed=True),
        actor=CLAUDE_ACTOR,
    )
    assert sealed.code is RejectCode.INVALID_PAYLOAD
    not_blind = plain.run.reject(ChatRevealed(round=1), actor=KernelActor())
    assert not_blind.code is RejectCode.ILLEGAL_TRANSITION
    missing = plain.run.reject(ChatRevealed(round=4), actor=KernelActor())
    assert missing.code is RejectCode.UNKNOWN_OBJECT


def test_one_report_per_source_event() -> None:
    c = Chat()
    first = c.report(1)
    assert c.chat.reported == (1,)
    assert first > 1
    error = c.run.reject(
        ChatMessage(
            id="C-0002",
            author=ChatAuthor.SYSTEM,
            text="again",
            round=0,
            kind=ChatKind.REPORT,
            report=ChatReportInfo(
                source_type="task.verified", source_seq=1, status="v", summary="x"
            ),
        ),
        actor=KernelActor(),
    )
    assert error.code is RejectCode.DUPLICATE
    future = c.run.reject(
        ChatMessage(
            id="C-0002",
            author=ChatAuthor.SYSTEM,
            text="x",
            round=0,
            kind=ChatKind.REPORT,
            report=ChatReportInfo(
                source_type="task.verified", source_seq=99, status="v", summary="x"
            ),
        ),
        actor=KernelActor(),
    )
    assert future.code is RejectCode.UNKNOWN_OBJECT
    c.report(None, "morning briefing")  # no source: nothing to deduplicate
    c.report(None, "morning briefing")


def test_the_mission_in_the_envelope_must_exist() -> None:
    run = Run()
    error = run.reject(
        ChatMessage(id="C-0001", author=ChatAuthor.USER, text="x", round=1, to=(CLAUDE,)),
        actor=UserActor(entry="console"),
        mission="M-0009",
    )
    assert error.code is RejectCode.UNKNOWN_OBJECT
    run.do(
        ChatMessage(id="C-0001", author=ChatAuthor.USER, text="x", round=1, to=(CLAUDE,)),
        actor=UserActor(entry="console"),
        mission=None,
    )


# ---------------------------------------------------------------------------- packages


def test_a_package_gives_source_time_and_the_words() -> None:
    c = Chat()
    c.user("Please look at\nthe failing test")
    text = c.package(CLAUDE)
    assert text == "[用户 · 21:03]\nPlease look at\nthe failing test"
    event, payload = c.messages()[0]
    assert format_message(event, payload) == text
    assert event.ts == TS


def test_attachments_are_listed() -> None:
    c = Chat()
    c.run.do(
        ChatMessage(
            id="C-0001",
            author=ChatAuthor.USER,
            text="see",
            round=1,
            to=(CLAUDE,),
            attachments=("uploads/a.png", "b.txt"),
        ),
        actor=UserActor(entry="console"),
    )
    assert c.package(CLAUDE) == "[用户 · 21:03]\nsee\n附件: uploads/a.png, b.txt"


def test_the_package_leaves_out_the_members_own_messages_and_notes() -> None:
    c = Chat()
    c.user("one")
    c.deliver(CLAUDE)
    c.brain(CLAUDE, "thinking...", 1, kind=ChatKind.NOTES)
    c.brain(CLAUDE, "answer", 1)
    c.user("two", to=(GEMINI,))
    assert c.package(CLAUDE) is None  # Claude is not asked in round 2
    package = c.package(GEMINI)
    assert package is not None
    assert "one" in package and "answer" in package and "two" in package
    assert "thinking" not in package
    assert package.count("[Claude") == 1


def test_the_cursor_moves_only_on_confirmation() -> None:
    c = Chat()
    c.user("one")
    assert c.package(CLAUDE) == c.package(CLAUDE)  # nothing confirmed: same package again
    found = next_package(c.chat, CLAUDE, c.messages())
    assert found is not None
    c.deliver(CLAUDE, found.upto_seq)
    assert c.package(CLAUDE) is None


def test_a_resent_package_says_it_may_repeat() -> None:
    c = Chat()
    c.user("one")
    again = next_package(c.chat, CLAUDE, c.messages(), uncertain=True)
    assert again is not None
    assert again.uncertain
    assert again.text.startswith("[注意")
    assert again.text.endswith("one")


def test_reports_reach_the_brains_but_the_package_ends_before_the_next_round() -> None:
    c = Chat()
    c.user("one", to=(GEMINI,))
    c.deliver(GEMINI)
    c.report(None, "T-0001 verified")
    c.user("two", to=(GEMINI,), queued=(GEMINI,))
    c.user("three", to=(GEMINI,), queued=(GEMINI,))
    c.brain(GEMINI, "ok", 1)
    first = next_package(c.chat, GEMINI, c.messages())
    assert first is not None
    assert first.round == 2
    assert "T-0001 verified" in first.text and "two" in first.text
    assert "three" not in first.text
    assert "[系统" in first.text
    c.deliver(GEMINI, first.upto_seq)
    assert c.package(GEMINI) is None  # busy with round 2
    c.brain(GEMINI, "ok2", 2)
    second = next_package(c.chat, GEMINI, c.messages())
    assert second is not None and second.round == 3 and "three" in second.text


def test_sequential_rounds_wait_for_the_first_answer_and_carry_it() -> None:
    c = Chat()
    c.user("question", to=(CLAUDE, GEMINI), both=BothMode.SEQUENTIAL)
    assert c.package(GEMINI) is None
    c.deliver(CLAUDE)
    assert c.package(GEMINI) is None  # Claude is still answering
    c.brain(CLAUDE, "Claude's view", 1)
    package = c.package(GEMINI)
    assert package is not None
    assert "question" in package and "Claude's view" in package


def test_blind_rounds_go_to_both_and_answers_stay_hidden_until_the_reveal() -> None:
    c = Chat()
    c.user("question", to=(CLAUDE, GEMINI), both=BothMode.BLIND)
    first, second = c.package(CLAUDE), c.package(GEMINI)
    assert first == second
    c.deliver(CLAUDE)
    c.deliver(GEMINI)
    c.brain(CLAUDE, "secret Claude answer", 1, sealed=True)
    c.user("next", to=(GEMINI,), queued=(GEMINI,))  # while Hydrogen is still writing
    assert c.package(GEMINI) is None
    c.brain(GEMINI, "Hydrogen answer", 1, sealed=True)
    before = c.package(CLAUDE)
    assert before is None  # Claude is done and not asked in round 2
    c.run.do(ChatRevealed(round=1), actor=KernelActor())
    found = next_package(c.chat, GEMINI, c.messages())
    assert found is not None
    assert "secret Claude answer" in found.text  # visible only now
    assert "Hydrogen answer" not in found.text  # never its own


def test_a_hidden_answer_is_not_skipped_by_the_cursor() -> None:
    c = Chat()
    c.user("q", to=(CLAUDE, GEMINI), both=BothMode.BLIND)
    c.deliver(CLAUDE)
    c.brain(CLAUDE, "hidden one", 1, sealed=True)
    # Hydrogen has not been sent the round yet; its package stops before the hidden answer.
    found = next_package(c.chat, GEMINI, c.messages())
    assert found is not None
    assert "hidden one" not in found.text
    c.deliver(GEMINI, found.upto_seq)
    c.brain(GEMINI, "mine", 1, sealed=True)
    c.run.do(ChatRevealed(round=1), actor=KernelActor())
    c.user("later", to=(GEMINI,))
    later = next_package(c.chat, GEMINI, c.messages())
    assert later is not None
    assert "hidden one" in later.text and "later" in later.text


def test_only_claude_can_be_interjected() -> None:
    c = Chat()
    c.user("work on it")
    assert interjection_package(c.chat, CLAUDE, c.messages()) is None  # not answering yet
    c.deliver(CLAUDE)
    assert interjection_package(c.chat, CLAUDE, c.messages()) is None  # nothing added
    c.user("also check the docs", round_=1)
    found = interjection_package(c.chat, CLAUDE, c.messages())
    assert found is not None
    assert found.interjection and found.round == 1
    assert "also check the docs" in found.text and "work on it" not in found.text
    c.deliver(CLAUDE, found.upto_seq)
    assert interjection_package(c.chat, CLAUDE, c.messages()) is None
    assert c.chat.rounds[1].receivers == (CLAUDE,)
    assert c.chat.last_round == 1
