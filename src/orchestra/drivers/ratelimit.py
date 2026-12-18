"""Classify raw CLI errors into rate limit, transient and fatal (EXE-09, architecture 5.3).

Pure functions: no clock, no I/O. The caller passes ``now``. The decision is driven by
:data:`ERROR_RULES`, an ordered table; the first matching rule wins, so new rules need no code
change.
"""

import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from pydantic import AwareDatetime, JsonValue

from orchestra.drivers.base import ExecutionError, RateLimitError
from orchestra.schemas.common import FrozenModel

DEFAULT_RESET_DELAY = timedelta(minutes=60)

RuleCategory = Literal["rate_limit", "transient", "fatal"]
RuleScope = Literal["structured", "text"]


@dataclass(frozen=True, slots=True)
class ErrorRule:
    """One classification rule: ``pattern`` is searched (case-insensitive) in ``scope``."""

    name: str
    scope: RuleScope
    pattern: str
    category: RuleCategory


# Order matters: transient rules come before rate-limit rules so an "overloaded" error that also
# says "try again" is not treated as a quota stop; fatal rules come last as labelled fallbacks.
ERROR_RULES: tuple[ErrorRule, ...] = (
    ErrorRule("structured-overloaded", "structured", r"overloaded|server_error", "transient"),
    ErrorRule("structured-timeout", "structured", r"timeout|timed_out|unavailable", "transient"),
    ErrorRule("structured-5xx", "structured", r"^(?:50[0-4]|529)$", "transient"),
    ErrorRule(
        "structured-rate-limit",
        "structured",
        r"rate_?limit|usage_?limit|resource_exhausted|insufficient_quota|^429$",
        "rate_limit",
    ),
    ErrorRule("text-overloaded", "text", r"overloaded", "transient"),
    ErrorRule(
        "text-network",
        "text",
        r"timed? ?out|econnreset|econnrefused|etimedout|enotfound|socket hang up"
        r"|connection (?:reset|refused|closed|error)|network error|temporarily unavailable",
        "transient",
    ),
    ErrorRule("text-5xx", "text", r"\b(?:50[0-4]|529)\b", "transient"),
    ErrorRule(
        "text-rate-limit",
        "text",
        r"rate.?limit|usage limit|limit reached|hit your .{0,20}limit|quota|\b429\b"
        r"|too many requests",
        "rate_limit",
    ),
    ErrorRule(
        "structured-fatal",
        "structured",
        r"authentication|permission|invalid_request|unauthorized|forbidden|not_found"
        r"|^(?:400|401|403|404)$",
        "fatal",
    ),
    ErrorRule(
        "text-fatal",
        "text",
        r"unauthori[sz]ed|not logged in|invalid api key|please (?:run )?.{0,20}login"
        r"|authentication failed|permission denied|invalid request",
        "fatal",
    ),
)

_COMPILED = tuple((rule, re.compile(rule.pattern, re.IGNORECASE)) for rule in ERROR_RULES)

_STRUCTURED_KEYS = frozenset(
    {"type", "code", "status", "status_code", "statuscode", "error_type", "errortype", "subtype"}
    | {"codexerrorinfo", "name", "error"}
)
_RESET_AT_KEYS = frozenset({"resets_at", "resetsat", "reset_at", "resetat", "reset_time"})
_RESET_IN_KEYS = frozenset(
    {"resets_in_seconds", "resetsinseconds", "retry_after", "retry_after_seconds", "retryafter"}
)
_PIPE_EPOCH_RE = re.compile(r"\|\s*(\d{9,13})\b")
_RESETS_IN_TEXT_RE = re.compile(r"\bresets?\s+in\s+((?:\d+\s*[dhms]\s*)+)\b", re.IGNORECASE)
_DURATION_PART_RE = re.compile(r"(\d+)\s*([dhms])", re.IGNORECASE)
_DURATION_UNITS = {"d": 86400, "h": 3600, "m": 60, "s": 1}
_MS_THRESHOLD = 10**11


class ClassifiedError(FrozenModel):
    """Result of :func:`classify_error`.

    ``estimated`` is True only for a rate limit whose reset time could not be read from the
    error and was replaced by ``now`` plus :data:`DEFAULT_RESET_DELAY`.
    """

    error: RateLimitError | ExecutionError
    estimated: bool = False


def _walk(value: JsonValue, structured: list[str], texts: list[str]) -> None:
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower() in _STRUCTURED_KEYS and isinstance(child, str | int):
                structured.append(str(child))
            _walk(child, structured, texts)
    elif isinstance(value, list):
        for child in value:
            _walk(child, structured, texts)
    elif isinstance(value, str):
        texts.append(value)
    elif isinstance(value, int | float) and not isinstance(value, bool):
        texts.append(str(value))


def _flatten(raw: JsonValue) -> tuple[list[str], str]:
    """Return (structured field values, all text) of a raw error that may be JSON text."""
    value = raw
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped[:1] in ("{", "["):
            try:
                value = json.loads(stripped)
            except ValueError:
                value = raw
    structured: list[str] = []
    texts: list[str] = []
    _walk(value, structured, texts)
    return structured, "\n".join(texts)


def _find_keys(value: JsonValue, keys: frozenset[str]) -> list[JsonValue]:
    found: list[JsonValue] = []
    if isinstance(value, dict):
        for key, child in value.items():
            if key.lower() in keys:
                found.append(child)
            found.extend(_find_keys(child, keys))
    elif isinstance(value, list):
        for child in value:
            found.extend(_find_keys(child, keys))
    return found


def _epoch_to_dt(number: float) -> datetime | None:
    seconds = number / 1000 if number >= _MS_THRESHOLD else number
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _parse_reset(raw: JsonValue, text: str, now: AwareDatetime) -> datetime | None:
    value = raw
    if isinstance(raw, str) and raw.strip()[:1] in ("{", "["):
        try:
            value = json.loads(raw)
        except ValueError:
            value = raw
    for found in _find_keys(value, _RESET_AT_KEYS):
        if isinstance(found, int | float) and not isinstance(found, bool):
            return _epoch_to_dt(found)
        if isinstance(found, str):
            try:
                parsed = datetime.fromisoformat(found.replace("Z", "+00:00"))
            except ValueError:
                continue
            if parsed.tzinfo is not None:
                return parsed
    for found in _find_keys(value, _RESET_IN_KEYS):
        if isinstance(found, int | float) and not isinstance(found, bool) and found >= 0:
            return now + timedelta(seconds=found)
    match = _PIPE_EPOCH_RE.search(text)
    if match is not None:
        return _epoch_to_dt(int(match.group(1)))
    return _relative_reset(text, now)


def _relative_reset(text: str, now: AwareDatetime) -> datetime | None:
    duration_match = _RESETS_IN_TEXT_RE.search(text)
    if duration_match is not None:
        try:
            total_seconds = sum(
                int(amount) * _DURATION_UNITS[unit.lower()]
                for amount, unit in _DURATION_PART_RE.findall(duration_match.group(1))
            )
            return now + timedelta(seconds=total_seconds)
        except (ValueError, OverflowError):
            return None
    return None


def _match_category(structured: str, text: str) -> RuleCategory | None:
    for rule, regex in _COMPILED:
        haystack = structured if rule.scope == "structured" else text
        if any(regex.search(part) for part in haystack.split("\n")):
            return rule.category
    return None


def classify_error(raw: JsonValue, *, now: AwareDatetime) -> ClassifiedError:
    """Classify ``raw`` (parsed JSON, JSON text or plain text) as limit, transient or fatal.

    Unrecognised errors are ``fatal`` so they are never silently retried.
    """
    structured_values, text = _flatten(raw)
    category = _match_category("\n".join(structured_values), text) or "fatal"
    if category == "rate_limit":
        reset = _parse_reset(raw, text, now)
        if reset is not None and reset > now:
            return ClassifiedError(error=RateLimitError(resets_at=reset, raw=raw))
        return ClassifiedError(
            error=RateLimitError(resets_at=now + DEFAULT_RESET_DELAY, raw=raw), estimated=True
        )
    return ClassifiedError(error=ExecutionError(category=category, raw=raw))
