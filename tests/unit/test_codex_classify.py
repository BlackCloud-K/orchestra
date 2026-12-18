"""Pure classification of Codex turn errors (EXE-09)."""

from datetime import UTC, datetime, timedelta

import pytest
from pydantic import JsonValue

from orchestra.drivers.base import ExecutionError, RateLimitError
from orchestra.drivers.codex.classify import classify_turn_error, error_kind, snapshot_reset
from orchestra.drivers.codex.protocol import RateLimitSnapshot, RateLimitWindow, TurnError

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
HOUR = int(NOW.timestamp()) + 3600
DAY = int(NOW.timestamp()) + 86400


def snapshot(
    primary: int, secondary: int, *, p_reset: int = HOUR, s_reset: int = DAY
) -> RateLimitSnapshot:
    return RateLimitSnapshot(
        primary=RateLimitWindow(used_percent=primary, resets_at=p_reset),
        secondary=RateLimitWindow(used_percent=secondary, resets_at=s_reset),
    )


def error(kind: JsonValue, message: str = "") -> TurnError:
    return TurnError(message=message, codex_error_info=kind)


def test_error_kind_reads_strings_and_single_key_objects() -> None:
    assert error_kind("usageLimitExceeded") == "usageLimitExceeded"
    assert error_kind({"httpConnectionFailed": {"httpStatusCode": None}}) == "httpConnectionFailed"
    assert error_kind({"a": 1, "b": 2}) is None
    assert error_kind(None) is None


def test_exhausted_window_decides_the_reset_time() -> None:
    reset = snapshot_reset(snapshot(100, 60), NOW)
    assert reset == NOW + timedelta(hours=1)
    both = snapshot_reset(snapshot(100, 100), NOW)
    assert both == NOW + timedelta(days=1)


def test_without_exhausted_window_the_earliest_future_reset_is_used() -> None:
    assert snapshot_reset(snapshot(10, 20), NOW) == NOW + timedelta(hours=1)
    stale = snapshot(10, 20, p_reset=int(NOW.timestamp()) - 5)
    assert snapshot_reset(stale, NOW) == NOW + timedelta(days=1)
    assert snapshot_reset(None, NOW) is None
    assert snapshot_reset(RateLimitSnapshot(), NOW) is None


def test_usage_limit_uses_snapshot_reset_and_keeps_raw() -> None:
    result = classify_turn_error(
        error("usageLimitExceeded", "limit"), now=NOW, snapshot=snapshot(100, 5)
    )
    assert isinstance(result, RateLimitError)
    assert result.resets_at == NOW + timedelta(hours=1)
    assert isinstance(result.raw, dict)
    assert result.raw["message"] == "limit"
    assert "rateLimits" in result.raw


def test_usage_limit_without_snapshot_uses_default_delay() -> None:
    result = classify_turn_error(error("rateLimitExceeded"), now=NOW, snapshot=None)
    assert isinstance(result, RateLimitError)
    assert result.resets_at == NOW + timedelta(minutes=60)


@pytest.mark.parametrize("kind", ["serverOverloaded", "internalServerError", "flexUnavailable"])
def test_transient_kinds(kind: str) -> None:
    result = classify_turn_error(error(kind), now=NOW, snapshot=None)
    assert isinstance(result, ExecutionError)
    assert result.category == "transient"


@pytest.mark.parametrize("kind", ["unauthorized", "badRequest", "modelNotFound", "mystery"])
def test_other_kinds_are_fatal(kind: str) -> None:
    result = classify_turn_error(error(kind, "nope"), now=NOW, snapshot=None)
    assert isinstance(result, ExecutionError)
    assert result.category == "fatal"


def test_text_fallback_when_error_info_is_missing() -> None:
    limit = classify_turn_error(
        error(None, "You've hit your usage limit."), now=NOW, snapshot=snapshot(100, 1)
    )
    assert isinstance(limit, RateLimitError)
    assert limit.resets_at == NOW + timedelta(hours=1)
    timeout = classify_turn_error(error(None, "request timed out"), now=NOW, snapshot=None)
    assert isinstance(timeout, ExecutionError)
    assert timeout.category == "transient"
    unknown = classify_turn_error(error(None, "something odd"), now=NOW, snapshot=None)
    assert isinstance(unknown, ExecutionError)
    assert unknown.category == "fatal"


def test_text_fallback_keeps_an_explicit_reset_time() -> None:
    reset = int(NOW.timestamp()) + 7200
    result = classify_turn_error(
        error(None, f"Rate limit reached | {reset}"), now=NOW, snapshot=snapshot(100, 1)
    )
    assert isinstance(result, RateLimitError)
    assert result.resets_at == NOW + timedelta(hours=2)
