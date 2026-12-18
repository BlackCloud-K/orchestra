"""Quota service rules: available quota, braking, conversion, estimation, pause and resume.

Everything here is a pure function of the kernel state, the configuration and the timestamps
that events carry (``timer.fired.observed_at`` or an event's ``ts``, ADR-08). Nothing reads
a clock or does I/O; the effect shell in :mod:`orchestra.kernel.effects.quota` does.

Formulas (architecture 3.7, requirements QTA-01/02/03/09/10):

* **Reserve of a window**: ``reserve_pct.five_hour`` for ``five_hour``, ``reserve_pct.weekly``
  for ``weekly``, the larger of the two for any other window name.
* **Available quota**: ``min over windows of (100 - used%) - reserve%`` (QTA-03). A vendor
  with ``available <= 0`` gets no new dispatch.
* **Braking** (QTA-10): a window with ``used% >= quota.pause_at_used_pct`` also stops new
  dispatches. Running tasks are never touched.
* **Weighted tokens** of a task: ``(input - cached) + cached_token_weight * cached + output``.
  ``input`` is the whole prompt as the drivers report it, ``cached`` the part served from the
  prompt cache.
* **Conversion coefficient** of a window (percentage points per weighted token): between two
  real readings, if the window rose by ``d > 0`` points while ``W > 0`` weighted tokens were
  booked, ``(d, W)`` is one sample. The coefficient is ``sum(d) / sum(W)`` over the latest
  ``MAX_SAMPLES`` samples, and exists once there are ``MIN_SAMPLES`` of them. A window whose
  reset time moved by more than ``RESET_JITTER`` between the two readings rolled over, so it
  gives no sample.
* **Task quota estimate** (``task.cost_attributed.quota_pct``): weighted tokens times the
  ``weekly`` coefficient; empty without one.
* **Estimate when a read fails** (QTA-09): per window, the latest real reading plus
  ``coefficient * weighted tokens booked since`` (tokens grouped in 15-minute buckets, see
  :mod:`orchestra.kernel.reducers.vendors`), capped at 100. A window without a coefficient
  keeps its real value. A window whose reset time has passed counts as reset (0%).
"""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Protocol

from orchestra.drivers.base import Driver, QuotaReading, TokenUsage
from orchestra.kernel.reducers.state import TokenTally, VendorState
from orchestra.kernel.reducers.vendors import MAX_SAMPLES
from orchestra.schemas.common import TaskId, Vendor
from orchestra.schemas.config import GlobalConfig, QuotaConfig, ReservePctConfig
from orchestra.schemas.payloads import (
    ConversionSample,
    QuotaSnapshot,
    QuotaWindowReading,
    TaskCostAttributed,
    VendorPaused,
    VendorResumed,
)

QUOTA_READ_TIMER = "quota-read"
RESUME_TIMER_PREFIX = "vendor-resume:"
WEEKLY_WINDOW = "weekly"
MIN_SAMPLES = 3
"""Conversion observations needed before a coefficient is trusted."""
RESET_JITTER = timedelta(minutes=10)
"""How much a window's reset time may move between readings without counting as a rollover."""


class QuotaReadError(Exception):
    """A quota read failed; the service falls back to an estimate (QTA-09)."""


class QuotaUnavailable(QuotaReadError):  # noqa: N818 - reads as a condition, not a failure
    """There is nothing to read from (no driver for the vendor); nothing is estimated either."""


class QuotaReader(Protocol):
    """How the kernel reads a vendor's quota (QTA-01). It never calls a real driver itself."""

    async def read(self, vendor: Vendor) -> QuotaReading:
        """Read the vendor's windows without spending model calls.

        Raise :class:`QuotaUnavailable` if the vendor has no source, any other exception if
        the read failed.
        """
        ...


class DriverQuotaReader:
    """Reads through the vendors' drivers (fake drivers in demos and tests)."""

    def __init__(self, drivers: Mapping[Vendor, Driver]) -> None:
        self._drivers = drivers

    async def read(self, vendor: Vendor) -> QuotaReading:
        driver = self._drivers.get(vendor)
        if driver is None:
            raise QuotaUnavailable(f"No driver for {vendor}. Configure it to read its quota.")
        return await driver.read_quota()


# ---------------------------------------------------------------------------- timers


def resume_timer(vendor: Vendor) -> str:
    return f"{RESUME_TIMER_PREFIX}{vendor.value}"


def timer_vendor(name: str) -> Vendor | None:
    """The vendor a ``vendor-resume:<vendor>`` timer belongs to, else ``None``."""
    if not name.startswith(RESUME_TIMER_PREFIX):
        return None
    try:
        return Vendor(name[len(RESUME_TIMER_PREFIX) :])
    except ValueError:
        return None


# ---------------------------------------------------------------------------- available quota


def reserve_for(window: str, reserve: ReservePctConfig) -> float:
    if window == "five_hour":
        return reserve.five_hour
    if window == WEEKLY_WINDOW:
        return reserve.weekly
    return max(reserve.five_hour, reserve.weekly)


def limiting_window(
    windows: Sequence[QuotaWindowReading], reserve: ReservePctConfig
) -> tuple[float, QuotaWindowReading] | None:
    """The window that leaves the least quota, with its available percentage (QTA-03)."""
    best: tuple[float, QuotaWindowReading] | None = None
    for window in windows:
        available = (100.0 - window.used_percent) - reserve_for(window.name, reserve)
        if best is None or available < best[0]:
            best = (available, window)
    return best


def available_pct(windows: Sequence[QuotaWindowReading], reserve: ReservePctConfig) -> float | None:
    """Available quota of the pool, ``None`` when no window is known."""
    best = limiting_window(windows, reserve)
    return None if best is None else best[0]


def _reset_text(window: QuotaWindowReading) -> str:
    return "an unknown time" if window.resets_at is None else window.resets_at.isoformat()


def block_reason(
    vendor: Vendor,
    state: VendorState | None,
    config: GlobalConfig,
    reserve: ReservePctConfig | None = None,
) -> str | None:
    """Why no new work may go to ``vendor`` now (QTA-03, QTA-10), or ``None``.

    ``reserve`` is the reserve the work order was submitted under (T-051); without one the
    configuration file's ``reserve_pct`` applies.

    The text carries no moving numbers, so it is stable between readings and the scheduler
    writes ``task.deferred`` only when something really changed.
    """
    if state is None:
        return None
    if state.paused_until is not None:
        resume = state.resume_at or state.paused_until
        return (
            f"{vendor} hit its usage limit and is paused; it resumes automatically after "
            f"{resume.isoformat()}. Wait, or pin the task to another vendor."
        )
    limit = config.quota.pause_at_used_pct
    for window in state.windows:
        if window.used_percent >= limit:
            return (
                f"{vendor} {window.name} quota is nearly used up (at or above {limit:g}%); "
                f"it resets at {_reset_text(window)}. Dispatch resumes automatically when "
                f"the reading drops, or raise quota.pause_at_used_pct."
            )
    effective = config.reserve_pct if reserve is None else reserve
    best = limiting_window(state.windows, effective)
    if best is not None and best[0] <= 0:
        window = best[1]
        held = reserve_for(window.name, effective)
        return (
            f"{vendor} {window.name} quota leaves nothing above the {held:g}% reserve; "
            f"it resets at {_reset_text(window)}. Dispatch resumes automatically after the "
            f"reset, or lower the reserve in the console's quota reserve setting or with "
            f"'orchestra reserve' (it applies to work orders submitted afterwards)."
        )
    return None


# ---------------------------------------------------------------------------- ledger


def weighted_tokens(tally: TokenTally, cached_weight: float) -> float:
    uncached = max(0, tally.input_tokens - tally.cached_tokens)
    return uncached + cached_weight * tally.cached_tokens + tally.output_tokens


def booked(state: VendorState) -> TokenTally:
    """Everything booked since the latest real reading."""
    input_tokens = state.folded.input_tokens
    cached_tokens = state.folded.cached_tokens
    output_tokens = state.folded.output_tokens
    for bucket in state.buckets:
        input_tokens += bucket.tally.input_tokens
        cached_tokens += bucket.tally.cached_tokens
        output_tokens += bucket.tally.output_tokens
    return TokenTally(
        input_tokens=input_tokens, cached_tokens=cached_tokens, output_tokens=output_tokens
    )


def coefficient(samples: Sequence[ConversionSample]) -> float | None:
    """Percentage points per weighted token, or ``None`` with too few samples."""
    recent = samples[-MAX_SAMPLES:]
    if len(recent) < MIN_SAMPLES:
        return None
    return sum(s.used_delta for s in recent) / sum(s.weighted_tokens for s in recent)


def _rolled(old: QuotaWindowReading, new: QuotaWindowReading) -> bool:
    """Whether the window began anew between two readings (its reset time moved)."""
    return (
        old.resets_at is not None
        and new.resets_at is not None
        and abs(new.resets_at - old.resets_at) > RESET_JITTER
    )


def carries_tokens(
    previous: Sequence[QuotaWindowReading],
    current: Sequence[QuotaWindowReading],
    tokens: float,
    samples: Sequence[ConversionSample],
) -> bool:
    """Whether the tokens booked since the last reading should stay booked (T-060).

    A source that rounds coarsely or lags (Claude's weekly figure moves in tenths and shows a
    task's use only on a later read) shows no rise right after a task. If the ledger started over
    then, the rise that appears later would meet zero booked tokens and never become a
    conversion sample, so a coefficient would never exist. When the weekly window is known on both
    sides, did not roll over and gave no sample, the tokens are kept for the next reading."""
    if tokens <= 0 or any(s.window == WEEKLY_WINDOW for s in samples):
        return False
    old = next((w for w in previous if w.name == WEEKLY_WINDOW), None)
    new = next((w for w in current if w.name == WEEKLY_WINDOW), None)
    return old is not None and new is not None and not _rolled(old, new)


def conversion_samples(
    previous: Sequence[QuotaWindowReading], current: Sequence[QuotaWindowReading], tokens: float
) -> tuple[ConversionSample, ...]:
    """The observations a new real reading adds, given the tokens booked since the last one."""
    if tokens <= 0:
        return ()
    before = {window.name: window for window in previous}
    found: list[ConversionSample] = []
    for window in current:
        old = before.get(window.name)
        if old is None:
            continue
        if _rolled(old, window):
            continue  # the window rolled over: the difference says nothing about tokens
        delta = window.used_percent - old.used_percent
        if delta > 0:
            found.append(
                ConversionSample(window=window.name, used_delta=delta, weighted_tokens=tokens)
            )
    return tuple(found)


def estimate_windows(
    state: VendorState, config: QuotaConfig, now: datetime
) -> tuple[QuotaWindowReading, ...]:
    """The windows when no read is possible (QTA-09): last real reading plus booked usage."""
    weighted = weighted_tokens(booked(state), config.cached_token_weight)
    estimated: list[QuotaWindowReading] = []
    for window in state.real_windows:
        if window.resets_at is not None and window.resets_at <= now:
            estimated.append(window.model_copy(update={"used_percent": 0.0, "resets_at": None}))
            continue
        factor = coefficient(state.samples.get(window.name, ()))
        used = window.used_percent
        if factor is not None:
            used = min(100.0, used + factor * weighted)
        estimated.append(window.model_copy(update={"used_percent": round(used, 4)}))
    return tuple(estimated)


def build_snapshot(
    vendor: Vendor,
    reading: QuotaReading | None,
    state: VendorState | None,
    config: QuotaConfig,
    now: datetime,
    *,
    failure: str = "",
) -> QuotaSnapshot:
    """The ``quota.snapshot`` for a read (``reading``) or for a failed read (``None``)."""
    current = state or VendorState()
    if reading is None:
        return QuotaSnapshot(
            vendor=vendor,
            windows=estimate_windows(current, config, now),
            estimated=True,
            detail=failure,
        )
    windows = tuple(
        QuotaWindowReading(name=w.name, used_percent=w.used_percent, resets_at=w.resets_at)
        for w in reading.windows
    )
    tokens = weighted_tokens(booked(current), config.cached_token_weight)
    samples = conversion_samples(current.real_windows, windows, tokens)
    return QuotaSnapshot(
        vendor=vendor,
        windows=windows,
        samples=samples,
        carry_tokens=carries_tokens(current.real_windows, windows, tokens, samples),
    )


def build_cost(
    task: TaskId,
    vendor: Vendor,
    usage: TokenUsage,
    *,
    state: VendorState | None,
    config: QuotaConfig,
    at: datetime,
) -> TaskCostAttributed | None:
    """The ``task.cost_attributed`` for a finished turn (QTA-02); ``None`` if it used nothing."""
    if not (usage.input_tokens or usage.cached_input_tokens or usage.output_tokens):
        return None
    tally = TokenTally(
        input_tokens=usage.input_tokens,
        cached_tokens=usage.cached_input_tokens,
        output_tokens=usage.output_tokens,
    )
    factor = coefficient(state.samples.get(WEEKLY_WINDOW, ())) if state is not None else None
    quota_pct = (
        None
        if factor is None
        else round(factor * weighted_tokens(tally, config.cached_token_weight), 4)
    )
    return TaskCostAttributed(
        task=task,
        vendor=vendor,
        input_tokens=tally.input_tokens,
        cached_tokens=tally.cached_tokens,
        output_tokens=tally.output_tokens,
        quota_pct=quota_pct,
        at=at,
    )


# ---------------------------------------------------------------------------- pause and resume


def plan_pause(
    vendor: Vendor,
    state: VendorState | None,
    until: datetime | None,
    now: datetime,
    config: QuotaConfig,
    *,
    detail: str = "",
) -> VendorPaused | None:
    """The pause for a rate-limited task, or ``None`` if the vendor already waits that long.

    ``until`` is the reset time the driver reported; without one the vendor is retried after
    one read interval. The resume timer is set to ``until`` plus ``resume_delay_minutes``.
    """
    reset = until if until is not None else now + timedelta(minutes=config.read_interval_minutes)
    resume_at = reset + timedelta(minutes=config.resume_delay_minutes)
    if state is not None and state.resume_at is not None and resume_at <= state.resume_at:
        return None
    reason = f"{vendor} hit its usage limit; new dispatches stop until its quota resets."
    return VendorPaused(
        vendor=vendor,
        until=reset,
        resume_at=resume_at,
        reason=f"{reason} {detail}".strip(),
    )


def decide_resume(
    vendor: Vendor, state: VendorState | None, config: QuotaConfig, now: datetime
) -> VendorResumed | VendorPaused:
    """After the refresh: resume, or pause again if a window still shows no quota (5.3).

    The new timer follows the latest reset time still ahead of ``now``; if none is known the
    vendor is retried after one read interval.
    """
    windows = () if state is None else state.windows
    exhausted = [w for w in windows if w.used_percent >= config.pause_at_used_pct]
    if not exhausted:
        return VendorResumed(vendor=vendor)
    ahead = [w.resets_at for w in exhausted if w.resets_at is not None and w.resets_at > now]
    if ahead:
        reset = max(ahead)
        resume_at = reset + timedelta(minutes=config.resume_delay_minutes)
    else:
        reset = now
        resume_at = now + timedelta(minutes=config.read_interval_minutes)
    names = ", ".join(w.name for w in exhausted)
    return VendorPaused(
        vendor=vendor,
        until=reset,
        resume_at=resume_at,
        reason=f"The refresh still shows the {names} quota of {vendor} used up; waiting again.",
    )
