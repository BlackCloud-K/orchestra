"""T-083: Codex is the third chat member. The member list grows without breaking old logs: a
message stored as "both" in the days of two brains still validates and replays."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from orchestra.kernel.chat import resolve_recipients
from orchestra.kernel.config import load_configs
from orchestra.kernel.reducers import KernelState, RejectCode, replay
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ChatConfig
from orchestra.schemas.events import BrainActor, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BothMode,
    ChatAuthor,
    ChatDelivered,
    ChatMember,
    ChatMessage,
)

from support import Run, write_default_configs

CLAUDE, GEMINI, CODEX = ChatMember.CLAUDE, ChatMember.GEMINI, ChatMember.CODEX
USER = UserActor(entry="console")


def test_codex_is_a_brain_with_its_own_name() -> None:
    assert CODEX.is_brain and ChatAuthor("codex") is ChatAuthor.CODEX
    assert ChatMember("codex") is CODEX


def test_an_old_both_message_for_two_brains_still_validates() -> None:
    old = {
        "id": "C-0001",
        "author": "user",
        "text": "what next?",
        "round": 1,
        "to": ["claude", "hydrogen"],
        "both": "blind",
    }
    message = ChatMessage.model_validate(old)
    assert message.to == (CLAUDE, GEMINI) and message.both is BothMode.BLIND


def test_both_needs_at_least_two_receivers() -> None:
    base = {"id": "C-0001", "author": "user", "text": "x", "round": 1, "both": "sequential"}
    with pytest.raises(ValidationError):
        ChatMessage.model_validate({**base, "to": ["codex"]})
    three = ChatMessage.model_validate({**base, "to": ["claude", "gemini", "codex"]})
    assert len(three.to) == 3


def test_a_log_with_a_both_round_of_two_brains_replays_unchanged(tmp_path: Path) -> None:
    run = Run()
    run.mission(seat=False)
    run.do(
        ChatMessage(
            id="C-0001",
            author=ChatAuthor.USER,
            text="both of you",
            round=1,
            to=(CLAUDE, GEMINI),
            both=BothMode.SEQUENTIAL,
        ),
        actor=USER,
    )
    state = run.state
    rebuilt: KernelState = replay(list(run.events))
    assert rebuilt == state
    assert rebuilt.chat.rounds[1].receivers == (CLAUDE, GEMINI)


def test_all_means_every_configured_brain_in_the_configured_order() -> None:
    state = Run().state
    default = ChatConfig()
    assert default.sequential_order == (CLAUDE, GEMINI, CODEX)
    assert resolve_recipients(state, (), BothMode.BLIND, default) == (CLAUDE, GEMINI, CODEX)
    flipped = ChatConfig(sequential_order=(CODEX, CLAUDE, GEMINI))
    assert resolve_recipients(state, (), BothMode.SEQUENTIAL, flipped) == (CODEX, CLAUDE, GEMINI)
    named = resolve_recipients(state, (GEMINI, CODEX), BothMode.SEQUENTIAL, default)
    assert named == (GEMINI, CODEX, CLAUDE)  # the named order first, the rest as configured
    assert resolve_recipients(state, (CODEX,), None, default) == (CODEX,)


def test_the_order_of_answering_is_checked() -> None:
    assert ChatConfig(sequential_order=(CLAUDE, GEMINI)).sequential_order == (CLAUDE, GEMINI)
    for bad in ((CLAUDE,), (CLAUDE, CLAUDE), (CLAUDE, ChatMember.USER), ()):
        with pytest.raises(ValidationError):
            ChatConfig(sequential_order=bad)


def test_the_shipped_config_has_a_codex_default_on_the_whitelist(tmp_path: Path) -> None:
    write_default_configs(tmp_path)
    chat = load_configs(tmp_path).global_config.chat
    assert (chat.codex.model, chat.codex.effort) == ("gpt-6.2-sol", "medium")
    assert chat.sequential_order == (CLAUDE, GEMINI, CODEX)


def test_a_busy_codex_takes_an_interjection_and_a_busy_gemini_does_not() -> None:
    run = Run()
    run.mission(seat=False)

    def user(to: ChatMember, number: int) -> ChatMessage:
        return ChatMessage(
            id=f"C-{run.state.chat.messages + 1:04d}",
            author=ChatAuthor.USER,
            text="more",
            round=number,
            to=(to,),
        )

    run.do(user(CODEX, 1), actor=USER)
    run.do(ChatDelivered(member=CODEX, upto_seq=run.state.seq), actor=KernelActor())
    run.do(user(CODEX, 1), actor=USER)  # joins the round Codex is answering
    assert run.state.chat.last_round == 1
    run.do(user(GEMINI, 2), actor=USER)
    run.do(ChatDelivered(member=GEMINI, upto_seq=run.state.seq), actor=KernelActor())
    refused = run.reject(user(GEMINI, 2), actor=USER)
    assert refused.code is RejectCode.CONFLICT


def test_a_codex_answer_comes_only_from_the_codex_session() -> None:
    run = Run()
    run.mission(seat=False)
    run.do(
        ChatMessage(id="C-0001", author=ChatAuthor.USER, text="q", round=1, to=(CODEX,)),
        actor=USER,
    )
    run.do(ChatDelivered(member=CODEX, upto_seq=run.state.seq), actor=KernelActor())
    answer = ChatMessage(id="C-0002", author=ChatAuthor.CODEX, text="a", round=1)
    wrong = run.reject(answer, actor=BrainActor(vendor=Vendor.CLAUDE, session="s"))
    assert wrong.code is RejectCode.NOT_AUTHORIZED
    run.do(answer, actor=BrainActor(vendor=Vendor.CODEX, session="thread-1"))
