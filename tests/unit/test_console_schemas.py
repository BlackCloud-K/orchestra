"""T-127 (W0): Console V2 contract models: request rules, sealing, identifiers, config."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from orchestra.drivers.base import SessionSpec
from orchestra.kernel.config import ensure_default_configs, load_configs
from orchestra.schemas.config import ConsoleConfig
from orchestra.schemas.console import (
    MessageBody,
    MessageView,
    Quote,
    RoundMode,
    child_id,
    conversation_of,
    number_of,
)
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import PAYLOAD_TYPES

M1, M2 = "C-0001.m1", "C-0001.m2"


def body(mode: RoundMode, *recipients: str) -> MessageBody:
    return MessageBody(client_key="k", text="hi", recipients=recipients, mode=mode)


def test_single_names_one_member_and_the_other_modes_at_least_two() -> None:
    assert body(RoundMode.SINGLE, M1).recipients == (M1,)
    assert body(RoundMode.RANDOM, M1, M2).mode is RoundMode.RANDOM
    for bad in (
        lambda: body(RoundMode.SINGLE, M1, M2),
        lambda: body(RoundMode.BLIND, M1),
        lambda: body(RoundMode.ORDERED, M1, M1),
        lambda: body(RoundMode.SINGLE),
    ):
        with pytest.raises(ValidationError):
            bad()


def test_a_quote_locates_with_a_short_excerpt_and_a_whole_range() -> None:
    Quote(message="C-0001.n2", author=M1, round=1, start=0, end=2, excerpt="x" * 200)
    with pytest.raises(ValidationError):
        Quote(message="C-0001.n2", author=M1, round=1, excerpt="x" * 201)
    with pytest.raises(ValidationError, match="both"):
        Quote(message="C-0001.n2", author="user", round=1, start=1, excerpt="x")
    with pytest.raises(ValidationError, match="ends before"):
        Quote(message="C-0001.n2", author="user", round=1, start=3, end=1, excerpt="x")
    with pytest.raises(ValidationError):
        Quote(message="C-0001.n2", author="someone", round=1, excerpt="x")


def test_a_sealed_message_view_cannot_carry_text_or_length() -> None:
    MessageView(id="C-0001.n4", seq=3, author=M2, round=1, text="", chars=None, sealed=True)
    with pytest.raises(ValidationError, match="sealed"):
        MessageView(id="C-0001.n4", seq=3, author=M2, round=1, text="", chars=12, sealed=True)
    with pytest.raises(ValidationError, match="sealed"):
        MessageView(id="C-0001.n4", seq=3, author=M2, round=1, text="a", chars=None, sealed=True)


def test_ids_split_into_conversation_and_number() -> None:
    assert child_id("C-0012", "t", 7) == "C-0012.t7"
    assert conversation_of("C-0012.t7") == "C-0012"
    assert number_of("C-0012.a31") == 31


def test_a_member_session_spec_names_the_member() -> None:
    spec = SessionSpec(task=M1, worktree=Path(), model="")
    assert spec.task == M1
    with pytest.raises(ValidationError):
        SessionSpec(task="C-0001.x1", worktree=Path(), model="")


def test_every_console_event_has_a_typed_payload_without_text_fields() -> None:
    console = [t for t in EventType if t.value.startswith("console.")]
    assert len(console) == 19
    forbidden = {"text", "title", "path", "detail", "body", "prompt", "answer", "cwd"}
    for event_type in console:
        fields = set(PAYLOAD_TYPES[event_type].model_fields)
        assert not fields & forbidden, event_type


def test_the_console_is_on_by_default_and_the_shipped_file_says_so(tmp_path: Path) -> None:
    assert ConsoleConfig().enabled
    ensure_default_configs(tmp_path)
    loaded = load_configs(tmp_path).global_config
    assert loaded.console == ConsoleConfig()
