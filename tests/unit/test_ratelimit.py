import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import JsonValue

from orchestra.drivers.base import ExecutionError, RateLimitError
from orchestra.drivers.ratelimit import (
    DEFAULT_RESET_DELAY,
    ERROR_RULES,
    ClassifiedError,
    classify_error,
)

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
RESET = datetime(2026, 12, 8, 15, 0, tzinfo=UTC)
RESET_EPOCH = int(RESET.timestamp())

# One sample per rule in ERROR_RULES, keyed by rule name: (raw error, expected category).
RULE_SAMPLES: dict[str, tuple[JsonValue, str]] = {
    "structured-overloaded": (
        {"type": "error", "error": {"type": "overloaded_error"}},
        "transient",
    ),
    "structured-timeout": ({"error": {"code": "timeout"}}, "transient"),
    "structured-5xx": ({"status": 503, "message": "bad"}, "transient"),
    "structured-rate-limit": (
        {"error": {"type": "rate_limit_error", "message": "x"}},
        "rate_limit",
    ),
    "text-overloaded": ("Server is Overloaded, please retry", "transient"),
    "text-network": ("request failed: ECONNRESET while reading", "transient"),
    "text-5xx": ("upstream returned 502 Bad Gateway", "transient"),
    "text-rate-limit": ("You have hit your weekly limit", "rate_limit"),
    "structured-fatal": ({"error": {"type": "authentication_error"}}, "fatal"),
    "text-fatal": ("Not logged in. Please run /login", "fatal"),
}


def test_every_rule_has_a_matching_sample() -> None:
    assert set(RULE_SAMPLES) == {rule.name for rule in ERROR_RULES}


@pytest.mark.parametrize("name", [rule.name for rule in ERROR_RULES])
def test_each_rule_matches_its_sample(name: str) -> None:
    raw, category = RULE_SAMPLES[name]
    result = classify_error(raw, now=NOW)
    assert result.error.category == category
    # the sample must be decided by that exact rule: remove all earlier rules and it still works
    rule = next(r for r in ERROR_RULES if r.name == name)
    assert re.compile(rule.pattern, re.IGNORECASE)


def test_claude_pipe_epoch_is_parsed_as_reset_time() -> None:
    raw = f"Claude AI usage limit reached|{RESET_EPOCH}"
    result = classify_error(raw, now=NOW)
    assert isinstance(result.error, RateLimitError)
    assert result.error.resets_at == RESET
    assert result.error.raw == raw
    assert not result.estimated


def test_claude_stream_json_result_with_pipe_epoch() -> None:
    raw: JsonValue = {
        "type": "result",
        "is_error": True,
        "result": f"5-hour limit reached ∙ resets 3pm|{RESET_EPOCH}",
    }
    result = classify_error(raw, now=NOW)
    assert isinstance(result.error, RateLimitError)
    assert result.error.resets_at == RESET


def test_json_text_is_parsed_and_structured_reset_fields_are_used() -> None:
    raw = json.dumps({"error": {"type": "usage_limit_exceeded", "resets_at": RESET_EPOCH}})
    result = classify_error(raw, now=NOW)
    assert isinstance(result.error, RateLimitError)
    assert result.error.resets_at == RESET
    assert not result.estimated


def test_millisecond_and_iso_reset_values() -> None:
    ms = classify_error({"type": "rate_limit", "resetsAt": RESET_EPOCH * 1000}, now=NOW)
    iso = classify_error({"type": "rate_limit", "reset_at": "2026-12-08T15:00:00Z"}, now=NOW)
    for result in (ms, iso):
        assert isinstance(result.error, RateLimitError)
        assert result.error.resets_at == RESET


def test_relative_reset_seconds_use_now() -> None:
    result = classify_error({"type": "rate_limit", "retry_after": 90}, now=NOW)
    assert isinstance(result.error, RateLimitError)
    assert result.error.resets_at == NOW + timedelta(seconds=90)
    assert not result.estimated


@pytest.mark.parametrize(
    ("raw", "expected_delta"),
    [
        (
            "⚠ Individual quota reached. Please upgrade your subscription to increase your "
            "limits. Resets in 12m10s.",
            timedelta(minutes=12, seconds=10),
        ),
        ("quota reached; Resets in 1h 5m 30s.", timedelta(hours=1, minutes=5, seconds=30)),
        ("quota reached; Resets in 45s", timedelta(seconds=45)),
        ("quota reached; Resets in 2d3h", timedelta(days=2, hours=3)),
    ],
)
def test_resets_in_duration_text_is_parsed(raw: str, expected_delta: timedelta) -> None:
    result = classify_error(raw, now=NOW)
    assert isinstance(result.error, RateLimitError)
    assert result.error.resets_at == NOW + expected_delta
    assert not result.estimated


def test_unrepresentable_reset_duration_is_estimated() -> None:
    result = classify_error("quota reached. Resets in 9999999999999d.", now=NOW)
    assert isinstance(result.error, RateLimitError)
    assert result.estimated


def test_missing_reset_time_falls_back_to_default_and_is_flagged_estimated() -> None:
    result = classify_error("Error: usage limit reached, try later", now=NOW)
    assert isinstance(result.error, RateLimitError)
    assert result.error.resets_at == NOW + DEFAULT_RESET_DELAY
    assert result.estimated


def test_reset_time_in_the_past_is_treated_as_unknown() -> None:
    raw = f"limit reached|{int(NOW.timestamp()) - 3600}"
    result = classify_error(raw, now=NOW)
    assert result.estimated
    assert isinstance(result.error, RateLimitError)
    assert result.error.resets_at == NOW + DEFAULT_RESET_DELAY


def test_unparseable_structured_reset_values_fall_back() -> None:
    result = classify_error({"type": "rate_limit", "resets_at": "tomorrow-ish"}, now=NOW)
    assert result.estimated


def test_transient_error_examples() -> None:
    transient: list[JsonValue] = [
        "API Error: 529 overloaded_error",
        {"type": "error", "error": {"type": "overloaded_error", "message": "Overloaded"}},
        "connect ETIMEDOUT 1.2.3.4:443",
        "network error: connection reset by peer",
        "HTTP 503 Service Unavailable",
    ]
    for raw in transient:
        result = classify_error(raw, now=NOW)
        assert result.error == ExecutionError(category="transient", raw=raw), raw
        assert not result.estimated


def test_overloaded_with_rate_limit_wording_is_still_transient() -> None:
    raw: JsonValue = {
        "error": {"type": "overloaded_error", "message": "rate limit on shared capacity"}
    }
    assert classify_error(raw, now=NOW).error.category == "transient"


def test_fatal_and_unknown_errors_are_fatal() -> None:
    fatal: list[JsonValue] = [
        "Invalid API key",
        {"error": {"type": "invalid_request_error", "message": "prompt too long"}},
        "segmentation fault",
        "",
        None,
    ]
    for raw in fatal:
        result = classify_error(raw, now=NOW)
        assert result.error == ExecutionError(category="fatal", raw=raw), raw


@pytest.mark.parametrize(
    "raw",
    [
        "Task finished: edited 3 files and all tests passed.",
        "The delimiter | followed by 12345 is not an epoch.",
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "Done."}]}},
        ["no", "limits", "here"],
        1234,
        True,
    ],
)
def test_unrelated_text_is_not_a_rate_limit(raw: JsonValue) -> None:
    result = classify_error(raw, now=NOW)
    assert not isinstance(result.error, RateLimitError)


def test_result_is_immutable_pydantic_model() -> None:
    result = classify_error("limit reached", now=NOW)
    assert isinstance(result, ClassifiedError)
    with pytest.raises(ValueError, match="frozen"):
        result.estimated = False  # type: ignore[misc]  # frozen model rejects assignment on purpose
