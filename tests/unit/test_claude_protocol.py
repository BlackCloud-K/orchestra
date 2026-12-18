"""Claude stream-json conversion helpers: pure functions (EXE-03, EXE-09)."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from claude_support import fixture
from orchestra.drivers.base import TokenUsage, TurnInput
from orchestra.drivers.claude.protocol import (
    InitMessage,
    RateLimitEvent,
    ResultMessage,
    Usage,
    control_request,
    error_raw,
    init_info,
    input_text,
    parse_line,
    reading_from_event,
    reading_from_usage,
    short,
    token_usage,
    tool_summary,
    user_message,
)


def test_user_message_and_control_request_shapes() -> None:
    assert user_message("hi") == {"type": "user", "message": {"role": "user", "content": "hi"}}
    assert control_request("r1", {"subtype": "get_usage"}) == {
        "type": "control_request",
        "request_id": "r1",
        "request": {"subtype": "get_usage"},
    }


def test_input_text_lists_image_files() -> None:
    assert input_text(TurnInput(text="plain")) == "plain"
    text = input_text(TurnInput(text="see", images=(Path("a.png"), Path("b.png"))))
    assert text.startswith("see\n\n") and "- a.png" in text and "- b.png" in text


def test_short_collapses_whitespace_and_truncates() -> None:
    assert short("a \n  b") == "a b"
    long = short("x" * 500)
    assert len(long) == 200 and long.endswith("...")


def test_tool_summary_prefers_the_telling_argument() -> None:
    assert tool_summary(None) == ""
    assert tool_summary({}) == ""
    assert tool_summary({"command": "ls -la", "description": "list"}) == "ls -la"
    assert tool_summary({"file_path": "a/b.py"}) == "a/b.py"
    assert tool_summary({"weird": [1, 2]}) == '{"weird": [1, 2]}'
    assert tool_summary({"command": ""}) == '{"command": ""}'


def test_token_usage_counts_cache_reads_and_writes_in_the_prompt() -> None:
    usage = Usage(
        input_tokens=2, cache_creation_input_tokens=10, cache_read_input_tokens=100, output_tokens=7
    )
    assert token_usage(usage) == TokenUsage(
        input_tokens=112, cached_input_tokens=100, output_tokens=7
    )
    assert token_usage(Usage()) == TokenUsage()


def test_error_raw_keeps_status_only_when_present() -> None:
    plain = ResultMessage(subtype="success", is_error=True, result=None)
    assert error_raw(plain) == {"subtype": "success", "result": ""}
    with_status = ResultMessage(is_error=True, result="x", api_error_status=429)
    assert error_raw(with_status) == {"subtype": "", "result": "x", "status": 429}


def test_reading_from_usage_rounds_and_skips_bad_windows() -> None:
    limits: dict[str, Any] = {
        "five_hour": {"utilization_precise": 71.94, "resets_at": "2026-12-08T03:20:00+00:00"},
        "seven_day": {"utilization": 48, "resets_at": "not a date"},
    }
    reading = reading_from_usage(limits)
    assert [(w.name, w.used_percent) for w in reading.windows] == [
        ("five_hour", 71.9),
        ("weekly", 48.0),
    ]
    assert reading.windows[0].resets_at == datetime(2026, 12, 8, 3, 20, tzinfo=UTC)
    assert reading.windows[1].resets_at is None
    odd: dict[str, Any] = {
        "five_hour": "x",
        "seven_day": {"utilization_precise": True, "resets_at": "2026-12-08T03:20:00"},
    }
    assert reading_from_usage(odd).windows == ()
    naive: dict[str, Any] = {"five_hour": {"utilization": 5, "resets_at": "2026-12-08T03:20:00"}}
    assert reading_from_usage(naive).windows[0].resets_at is None


def test_reading_from_usage_clamps_to_the_valid_range() -> None:
    reading = reading_from_usage({"five_hour": {"utilization_precise": 140.0}})
    assert reading.windows[0].used_percent == 100.0


def test_reading_from_event_converts_fractions_to_percent() -> None:
    event = RateLimitEvent.model_validate(fixture("normal_turn")["rate_limit_event"])
    reading = reading_from_event(event.rate_limit_info)
    assert [(w.name, w.used_percent) for w in reading.windows] == [
        ("five_hour", 72.0),
        ("weekly", 48.0),
    ]
    assert reading.windows[0].resets_at == datetime(2026, 12, 8, 3, 20, tzinfo=UTC)


def test_reading_from_event_ignores_malformed_windows() -> None:
    info = RateLimitEvent.model_validate(
        {
            "rate_limit_info": {
                "status": "allowed",
                "unifiedWindows": {
                    "five_hour": {"utilization": "high"},
                    "seven_day": {"utilization": 0.5, "resetsAt": "soon"},
                },
            }
        }
    ).rate_limit_info
    reading = reading_from_event(info)
    assert [(w.name, w.used_percent, w.resets_at) for w in reading.windows] == [
        ("weekly", 50.0, None)
    ]


def test_init_info_summarises_what_was_loaded() -> None:
    message = InitMessage.model_validate(fixture("normal_turn")["init"])
    info = init_info(message)
    assert info.mcp_servers == ("orchestra",)
    assert (info.skill_count, info.plugin_count) == (3, 2)
    bare = init_info(InitMessage.model_validate({"mcp_servers": [{"status": "x"}]}))
    assert bare.mcp_servers == ()


def test_parse_line_accepts_only_json_objects() -> None:
    assert parse_line(b'{"a": 1}\r\n') == {"a": 1}
    assert parse_line("中文".encode().join([b'{"k": "', b'"}'])) == {"k": "中文"}
    assert parse_line(b"") is None
    assert parse_line(b"  \n") is None
    assert parse_line(b"not json") is None
    assert parse_line(b"[1]") is None
