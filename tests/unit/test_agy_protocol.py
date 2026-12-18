"""agy ACP wire models and conversion helpers (EXE-01, EXE-04)."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import JsonValue

from agy_support import fixture
from orchestra.drivers.agy.errors import AgyCommandError
from orchestra.drivers.agy.protocol import (
    AcpUsage,
    PromptResult,
    SessionNewResult,
    input_text,
    is_allowed_mcp_call,
    parse_line,
    reading_from_usage,
    short,
    token_usage,
    tool_summary,
)
from orchestra.drivers.base import TurnInput


def test_input_text_names_images(tmp_path: Path) -> None:
    image = tmp_path / "a.png"
    assert input_text(TurnInput(text="x")) == "x"
    assert str(image) in input_text(TurnInput(text="x", images=(image,)))


def test_parse_line() -> None:
    assert parse_line(b'{"a": 1}\n') == {"a": 1}
    assert parse_line(b"  \n") is None
    assert parse_line(b"nope") is None
    assert parse_line(b"[1]") is None
    assert parse_line('{"t": "中文"}'.encode()) == {"t": "中文"}


def test_models_read_recorded_acp_shapes() -> None:
    turns = fixture("normal_turns")
    new_res = SessionNewResult.model_validate(
        {**turns["session_new"], "sessionId": "00000000-0000-4000-8000-0000000000c1"}
    )
    assert new_res.session_id == "00000000-0000-4000-8000-0000000000c1"
    prompt_res = PromptResult.model_validate(turns["turn2"]["result"])
    assert prompt_res.stop_reason == "end_turn"
    assert prompt_res.usage.cached_read_tokens == 9811


def test_token_usage_counts_cache_reads_in_the_prompt() -> None:
    usage = token_usage(AcpUsage(inputTokens=2127, outputTokens=2, cachedReadTokens=9811))
    assert (usage.input_tokens, usage.cached_input_tokens, usage.output_tokens) == (11938, 9811, 2)


def test_tool_summary() -> None:
    assert tool_summary("run_command", {"CommandLine": "ls  -la\n"}) == "ls -la"
    assert tool_summary("write_to_file", {"TargetFile": "a.txt", "Content": "x"}) == "a.txt"
    assert (
        tool_summary("call_mcp_tool", {"ServerName": "orc", "ToolName": "whoami"}) == "orc.whoami"
    )
    assert tool_summary("call_mcp_tool", {"ServerName": 1}) == '{"ServerName": 1}'
    assert tool_summary("x", {"Other": 1}) == '{"Other": 1}'
    assert tool_summary("x", None) == ""
    assert tool_summary("x", {}) == ""
    assert short("a" * 300).endswith("...") and len(short("a" * 300)) == 200


def test_reading_from_usage_reads_the_recorded_output() -> None:
    reading = reading_from_usage(json.dumps(fixture("usage")))
    weekly, five = reading.windows
    assert (weekly.name, weekly.used_percent) == ("weekly", 3.1)
    assert weekly.resets_at == datetime(2026, 12, 14, 4, 40, 13, tzinfo=UTC)
    assert (five.name, five.used_percent) == ("five_hour", 7.8)


def test_reading_from_usage_clamps_and_drops_bad_reset_times() -> None:
    def bucket(window: str, fraction: float, reset: object) -> dict[str, object]:
        return {"window": window, "remaining_fraction": fraction, "reset_time": reset}

    data = {
        "command": {
            "data": {
                "groups": [
                    {
                        "buckets": [
                            bucket("5h", 1.2, "2026-12-08T07:15:09"),  # no timezone
                            bucket("weekly", -0.5, "not a time"),
                            bucket("5h", bool(1), None),  # a bool is not a fraction
                        ]
                    }
                ]
            }
        }
    }
    five, weekly = reading_from_usage(json.dumps(data)).windows
    assert (five.used_percent, five.resets_at) == (0.0, None)
    assert (weekly.used_percent, weekly.resets_at) == (100.0, None)


def test_reading_from_usage_rejects_other_shapes() -> None:
    for text in ("", "plain text", "{", '{"command": 1}', '{"command": {"data": {"groups": {}}}}'):
        with pytest.raises(AgyCommandError, match="expected JSON"):
            reading_from_usage(text)


def test_is_allowed_mcp_call_matches_only_listed_servers() -> None:
    def ask(name: str, server: JsonValue) -> JsonValue:
        return {"toolCall": {"name": name, "rawInput": {"ServerName": server}}}

    assert is_allowed_mcp_call(ask("call_mcp_tool", "orchestra"), ("orchestra",))
    assert not is_allowed_mcp_call(ask("call_mcp_tool", "other"), ("orchestra",))
    assert not is_allowed_mcp_call(ask("run_command", "orchestra"), ("orchestra",))
    assert not is_allowed_mcp_call(ask("call_mcp_tool", 7), ("orchestra",))
    assert not is_allowed_mcp_call({"toolCall": {"name": "call_mcp_tool"}}, ("orchestra",))
    assert not is_allowed_mcp_call(None, ("orchestra",))
    assert not is_allowed_mcp_call(ask("call_mcp_tool", "orchestra"), ())


def test_a_permission_outcome_picks_the_option_of_the_right_kind() -> None:
    """T-079: allow selects an allow option, a refusal a reject option; with none to select, the
    request is answered ``cancelled`` (never an error)."""
    from orchestra.drivers.agy.protocol import permission_outcome  # noqa: PLC0415

    options: JsonValue = {
        "options": [
            {"optionId": "always", "kind": "allow_always"},
            {"optionId": "allow", "kind": "allow_once"},
            {"optionId": "no", "kind": "reject_always"},
            {"optionId": "deny", "kind": "reject_once"},
        ]
    }
    assert permission_outcome(options, allow=True) == {"outcome": "selected", "optionId": "allow"}
    assert permission_outcome(options, allow=False) == {"outcome": "selected", "optionId": "deny"}
    only_kindless: JsonValue = {"options": [{"optionId": "yes"}, {"optionId": "Reject"}]}
    assert permission_outcome(only_kindless, allow=False)["optionId"] == "Reject"
    assert permission_outcome(only_kindless, allow=True)["optionId"] == "yes"
    empty: JsonValue = {"options": []}
    assert permission_outcome(empty, allow=False) == {"outcome": "cancelled"}
    assert permission_outcome({}, allow=True) == {"outcome": "selected", "optionId": "allow"}
