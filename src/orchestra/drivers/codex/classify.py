"""Turn errors from Codex to :class:`RateLimitError` / :class:`ExecutionError` (EXE-09).

The primary signal is ``codexErrorInfo`` (a string such as ``usageLimitExceeded`` or a
single-key object such as ``httpConnectionFailed``); anything not listed falls back to the
text rules in :mod:`orchestra.drivers.ratelimit`. Pure functions: ``now`` is a parameter.
"""

from datetime import UTC, datetime

from pydantic import AwareDatetime, JsonValue

from orchestra.drivers.base import ExecutionError, RateLimitError
from orchestra.drivers.codex.protocol import RateLimitSnapshot, RateLimitWindow, TurnError
from orchestra.drivers.ratelimit import DEFAULT_RESET_DELAY, classify_error

RATE_LIMIT_KINDS = frozenset(
    {
        "usageLimitExceeded",
        "rateLimitExceeded",
        "sessionBudgetExceeded",
        "apiKeySpendLimitExceeded",
        "projectSpendLimitExceeded",
        "organizationSpendLimitExceeded",
    }
)
TRANSIENT_KINDS = frozenset(
    {
        "serverOverloaded",
        "internalServerError",
        "flexUnavailable",
        "policyCapacityUnavailable",
        "httpConnectionFailed",
        "responseStreamConnectionFailed",
        "responseStreamDisconnected",
        "responseTooManyFailedAttempts",
    }
)


def error_kind(info: JsonValue) -> str | None:
    """Name of a ``codexErrorInfo`` value: the string itself or the key of a one-key object."""
    if isinstance(info, str):
        return info
    if isinstance(info, dict) and len(info) == 1:
        return next(iter(info))
    return None


def snapshot_reset(snapshot: RateLimitSnapshot | None, now: AwareDatetime) -> datetime | None:
    """When capacity returns: latest reset of exhausted windows, else earliest future reset."""
    if snapshot is None:
        return None
    windows = [w for w in (snapshot.primary, snapshot.secondary) if w is not None]
    future = [(w, _to_dt(w.resets_at)) for w in windows if w.resets_at is not None]
    future = [(w, at) for w, at in future if at > now]
    exhausted = [at for w, at in future if _exhausted(w)]
    if exhausted:
        return max(exhausted)
    return min((at for _, at in future), default=None)


def _exhausted(window: RateLimitWindow) -> bool:
    return window.used_percent >= 100


def _to_dt(epoch_seconds: int) -> datetime:
    return datetime.fromtimestamp(epoch_seconds, UTC)


def classify_turn_error(
    error: TurnError, *, now: AwareDatetime, snapshot: RateLimitSnapshot | None
) -> RateLimitError | ExecutionError:
    """Classify one Codex turn error. ``snapshot`` is the latest known rate-limit reading."""
    raw: dict[str, JsonValue] = error.model_dump(mode="json", by_alias=True, exclude_none=True)
    kind = error_kind(error.codex_error_info)
    if kind in RATE_LIMIT_KINDS:
        category = "rate_limit"
    elif kind in TRANSIENT_KINDS:
        category = "transient"
    else:
        classified = classify_error(raw, now=now)
        if isinstance(classified.error, ExecutionError) or not classified.estimated:
            return classified.error
        category = "rate_limit"  # text said "limit" but carried no reset time
    if category == "transient":
        return ExecutionError(category="transient", raw=raw)
    reset = snapshot_reset(snapshot, now)
    if snapshot is not None:
        raw["rateLimits"] = snapshot.model_dump(mode="json", by_alias=True, exclude_none=True)
    return RateLimitError(resets_at=reset or now + DEFAULT_RESET_DELAY, raw=raw)
