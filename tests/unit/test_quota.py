"""Quota rules as pure functions (WP2.5): available quota, braking, ledger, pause, resume."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from effects_support import load_policy, runnable
from orchestra.drivers.base import QuotaReading, QuotaWindow, TokenUsage
from orchestra.drivers.fake import FakeDriver
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.quota import (
    MIN_SAMPLES,
    DriverQuotaReader,
    QuotaUnavailable,
    available_pct,
    block_reason,
    booked,
    build_cost,
    build_snapshot,
    carries_tokens,
    coefficient,
    conversion_samples,
    decide_resume,
    estimate_windows,
    plan_pause,
    reserve_for,
    resume_timer,
    timer_vendor,
    weighted_tokens,
)
from orchestra.kernel.reducers.state import (
    TallyBucket,
    TaskRecord,
    TaskStatus,
    TokenTally,
    VendorState,
)
from orchestra.kernel.reducers.vendors import MAX_SAMPLES
from orchestra.kernel.scheduler import schedule
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig, QuotaConfig, ReservePctConfig
from orchestra.schemas.payloads import (
    ConversionSample,
    QuotaWindowReading,
    TaskDeferred,
    TaskDispatched,
    VendorPaused,
    VendorResumed,
)

from support import Run

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
RESERVE = ReservePctConfig(weekly=20, five_hour=20)  # explicit; the shipped default is 10
CONFIG = QuotaConfig()


def win(name: str, used: float, resets: datetime | None = None) -> QuotaWindowReading:
    return QuotaWindowReading(name=name, used_percent=used, resets_at=resets)


def sample(delta: float, tokens: float, window: str = "weekly") -> ConversionSample:
    return ConversionSample(window=window, used_delta=delta, weighted_tokens=tokens)


def policy(tmp_path: Path) -> GlobalConfig:
    return load_policy(tmp_path).global_config


def tuned(config: GlobalConfig, *, pause_at: float = 95, reserve: float = 20) -> GlobalConfig:
    return config.model_copy(
        update={
            "quota": QuotaConfig(pause_at_used_pct=pause_at),
            "reserve_pct": ReservePctConfig(weekly=reserve, five_hour=reserve),
        }
    )


# ---------------------------------------------------------------------------- available quota


def test_available_quota_is_the_smaller_window_minus_its_reserve() -> None:
    windows = (win("weekly", 70), win("five_hour", 85))
    assert available_pct(windows, RESERVE) == pytest.approx(-5)  # 100 - 85 - 20
    assert available_pct((win("weekly", 70),), RESERVE) == pytest.approx(10)
    assert available_pct((), RESERVE) is None
    split = ReservePctConfig(weekly=30, five_hour=5)
    assert available_pct((win("weekly", 50), win("five_hour", 50)), split) == pytest.approx(20)
    assert reserve_for("five_hour", split) == 5
    assert reserve_for("weekly", split) == 30
    assert reserve_for("monthly", split) == 30  # an unknown window gets the larger reserve


def test_block_reason_covers_pause_threshold_and_reserve(tmp_path: Path) -> None:
    config = policy(tmp_path)
    assert block_reason(Vendor.CODEX, None, config) is None
    assert block_reason(Vendor.CODEX, VendorState(), config) is None
    assert block_reason(Vendor.CODEX, VendorState(windows=(win("weekly", 50),)), config) is None

    resume_at = NOW + timedelta(minutes=10)
    paused = VendorState(paused_until=NOW, resume_at=resume_at)
    reason = block_reason(Vendor.CODEX, paused, config)
    assert reason is not None and "paused" in reason and resume_at.isoformat() in reason
    only_until = VendorState(paused_until=NOW)
    assert NOW.isoformat() in str(block_reason(Vendor.CODEX, only_until, config))

    # At or above quota.pause_at_used_pct the window brakes dispatch, naming the window.
    reset = NOW + timedelta(hours=2)
    nearly = VendorState(windows=(win("weekly", 10), win("five_hour", 95, reset)))
    reason = block_reason(Vendor.CLAUDE, nearly, config)
    assert reason is not None
    assert "claude five_hour quota is nearly used up" in reason and reset.isoformat() in reason
    assert "raise quota.pause_at_used_pct" in reason  # the next step (NFR-20)
    # Below the threshold but inside the 10% reserve (QTA-03): no quota is left to hand out.
    inside = VendorState(windows=(win("weekly", 91, reset),))
    reason = block_reason(Vendor.CODEX, inside, config)
    assert reason is not None and "weekly quota leaves nothing above the 10% reserve" in reason
    assert "'orchestra reserve'" in reason and "console" in reason  # the next step (NFR-20)
    unknown = VendorState(windows=(win("weekly", 91),))
    assert "an unknown time" in str(block_reason(Vendor.CODEX, unknown, config))
    # Just outside the reserve nothing is blocked.
    assert block_reason(Vendor.CODEX, VendorState(windows=(win("weekly", 89),)), config) is None
    # A reserve the work order carries wins over the configuration file's (T-051).
    wide = ReservePctConfig(weekly=30, five_hour=30)
    assert block_reason(Vendor.CODEX, VendorState(windows=(win("weekly", 71),)), config, wide)
    assert (
        block_reason(Vendor.CODEX, inside, config, ReservePctConfig(weekly=5, five_hour=5)) is None
    )


def test_block_reason_text_is_stable_while_the_reading_moves(tmp_path: Path) -> None:
    config = policy(tmp_path)
    first = block_reason(Vendor.CODEX, VendorState(windows=(win("weekly", 96, NOW),)), config)
    second = block_reason(Vendor.CODEX, VendorState(windows=(win("weekly", 99, NOW),)), config)
    assert first is not None and first == second  # task.deferred is written only on a change


def test_the_pause_threshold_is_configurable(tmp_path: Path) -> None:
    config = tuned(policy(tmp_path), pause_at=50, reserve=0)
    assert block_reason(Vendor.CODEX, VendorState(windows=(win("weekly", 49),)), config) is None
    assert block_reason(Vendor.CODEX, VendorState(windows=(win("weekly", 50),)), config)


# ---------------------------------------------------------------------------- scheduler


def _ready_state(
    tmp_path: Path, vendor_state: VendorState | None, *, pinned: bool = True
) -> tuple[Run, LoadedConfigs]:
    run = Run()
    run.mission()
    spec = runnable("T-0001")
    if pinned:  # a pinned task never changes vendor, so its deferral is what is tested
        spec = spec.model_copy(
            update={"routing": spec.routing.model_copy(update={"pin_vendor": Vendor.CODEX})}
        )
    vendors = {} if vendor_state is None else {Vendor.CODEX: vendor_state}
    run.state = run.state.model_copy(
        update={
            "tasks": {spec.id: TaskRecord(spec=spec, status=TaskStatus.READY, submitted_seq=7)},
            "vendors": vendors,
        }
    )
    return run, load_policy(tmp_path)


def test_scheduler_defers_while_paused_or_nearly_used_up_and_dispatches_after(
    tmp_path: Path,
) -> None:
    run, configs = _ready_state(tmp_path, VendorState(paused_until=NOW, resume_at=NOW))
    (draft,) = schedule(run.state, configs)
    deferred = TaskDeferred.model_validate(draft.payload)
    assert deferred.task == "T-0001" and "paused" in deferred.reason

    # The same reason is not written twice.
    task = run.state.tasks["T-0001"].model_copy(update={"deferred_reason": deferred.reason})
    again = run.state.model_copy(update={"tasks": {"T-0001": task}})
    assert schedule(again, configs) == ()

    nearly = VendorState(windows=(win("five_hour", 96, NOW + timedelta(hours=1)),))
    run, configs = _ready_state(tmp_path, nearly)
    (draft,) = schedule(run.state, configs)
    assert "nearly used up" in TaskDeferred.model_validate(draft.payload).reason

    # The reading fell back (the window reset): the task is dispatched again by itself.
    fallen = VendorState(windows=(win("five_hour", 3, NOW + timedelta(hours=5)),))
    run, configs = _ready_state(tmp_path, fallen)
    (draft,) = schedule(run.state, configs)
    assert TaskDispatched.model_validate(draft.payload).task == "T-0001"
    run, configs = _ready_state(tmp_path, None)  # no reading at all: nothing is held back
    assert TaskDispatched.model_validate(schedule(run.state, configs)[0].payload).vendor is (
        Vendor.CODEX
    )


def test_a_paused_vendor_does_not_stop_a_running_task_or_other_vendors(tmp_path: Path) -> None:
    run, configs = _ready_state(tmp_path, VendorState(paused_until=NOW, resume_at=NOW))
    running = runnable("T-0002")
    other = runnable("T-0003").model_copy(
        update={"routing": runnable("T-0003").routing.model_copy(update={"role": "plan"})}
    )
    tasks = {
        **run.state.tasks,
        running.id: TaskRecord(
            spec=running, status=TaskStatus.RUNNING, submitted_seq=8, vendor=Vendor.CODEX
        ),
        other.id: TaskRecord(spec=other, status=TaskStatus.READY, submitted_seq=9),
    }
    state = run.state.model_copy(update={"tasks": tasks})
    drafts = {draft.payload["task"]: draft for draft in schedule(state, configs)}
    assert set(drafts) == {"T-0001", "T-0003"}  # the plan task goes to claude
    assert TaskDispatched.model_validate(drafts["T-0003"].payload).vendor is Vendor.CLAUDE
    assert state.tasks["T-0002"].status is TaskStatus.RUNNING  # untouched by the pause


# ---------------------------------------------------------------------------- ledger


def test_weighted_tokens_count_cache_hits_at_their_weight() -> None:
    assert weighted_tokens(
        TokenTally(input_tokens=1000, cached_tokens=400, output_tokens=100), 0.1
    ) == (pytest.approx(600 + 40 + 100))
    # A driver that reports more cached than input tokens cannot make the input negative.
    assert weighted_tokens(TokenTally(input_tokens=10, cached_tokens=40), 0.5) == pytest.approx(20)


def test_coefficient_needs_enough_samples_and_slides() -> None:
    assert coefficient(()) is None
    assert coefficient([sample(1, 100)] * (MIN_SAMPLES - 1)) is None
    assert coefficient([sample(1, 100), sample(2, 100), sample(3, 400)]) == pytest.approx(6 / 600)
    old = [sample(9, 1)] * 5  # would dominate if it still counted
    recent = [sample(1, 100)] * MAX_SAMPLES
    assert coefficient([*old, *recent]) == pytest.approx(0.01)


def test_conversion_samples_come_from_rising_windows_with_booked_tokens() -> None:
    reset = NOW + timedelta(hours=3)
    before = (win("weekly", 10, reset), win("five_hour", 40, reset))
    after = (win("weekly", 12, reset), win("five_hour", 41, reset), win("monthly", 5))
    found = conversion_samples(before, after, 1000)
    assert [(s.window, s.used_delta, s.weighted_tokens) for s in found] == [
        ("weekly", 2, 1000),
        ("five_hour", 1, 1000),
    ]
    assert conversion_samples(before, after, 0) == ()  # nothing was booked
    assert conversion_samples((), after, 1000) == ()  # no earlier reading to compare with
    assert conversion_samples(after, before, 1000) == ()  # the windows fell: nothing to learn

    jitter = (win("weekly", 12, reset + timedelta(minutes=1)),)
    assert len(conversion_samples(before, jitter, 1000)) == 1  # reset time noise is tolerated
    rolled = (win("weekly", 50, reset + timedelta(hours=5)),)
    assert conversion_samples(before, rolled, 1000) == ()  # a new window: the rise says nothing


def test_task_cost_gets_a_quota_estimate_only_with_enough_samples(tmp_path: Path) -> None:
    config = policy(tmp_path).quota
    usage = TokenUsage(input_tokens=1000, cached_input_tokens=500, output_tokens=500)
    empty = build_cost("T-0001", Vendor.CODEX, usage, state=None, config=config, at=NOW)
    assert empty is not None
    assert (empty.input_tokens, empty.cached_tokens, empty.output_tokens) == (1000, 500, 500)
    assert empty.quota_pct is None and empty.at == NOW
    assert (
        build_cost("T-0001", Vendor.CODEX, TokenUsage(), state=None, config=config, at=NOW) is None
    )

    few = VendorState(samples={"weekly": (sample(1, 100),) * (MIN_SAMPLES - 1)})
    sparse = build_cost("T-0001", Vendor.CODEX, usage, state=few, config=config, at=NOW)
    assert sparse is not None and sparse.quota_pct is None

    enough = VendorState(samples={"weekly": (sample(2, 2000),) * MIN_SAMPLES})
    cost = build_cost("T-0001", Vendor.CODEX, usage, state=enough, config=config, at=NOW)
    assert cost is not None
    # 500 uncached + 500 * 0.1 cached + 500 output = 1050 weighted tokens at 0.001 points each.
    assert cost.quota_pct == pytest.approx(1.05)
    only_five_hour = VendorState(samples={"five_hour": (sample(2, 2000),) * MIN_SAMPLES})
    unrelated = build_cost(
        "T-0001", Vendor.CODEX, usage, state=only_five_hour, config=config, at=NOW
    )
    assert (
        unrelated is not None and unrelated.quota_pct is None
    )  # the estimate is of the weekly pool


# ---------------------------------------------------------------------------- estimates


def _estimating_state() -> VendorState:
    reset = NOW + timedelta(hours=3)
    return VendorState(
        windows=(win("weekly", 10, reset),),
        real_windows=(win("weekly", 10, reset), win("five_hour", 40, reset)),
        samples={"weekly": (sample(2, 2000),) * MIN_SAMPLES},  # 0.001 points per weighted token
        folded=TokenTally(input_tokens=1000),
        buckets=(
            TallyBucket(start=NOW, tally=TokenTally(input_tokens=1000, cached_tokens=1000)),
            TallyBucket(start=NOW + timedelta(minutes=15), tally=TokenTally(output_tokens=500)),
        ),
    )


def test_booked_tokens_sum_the_folded_part_and_every_bucket() -> None:
    assert booked(_estimating_state()) == TokenTally(
        input_tokens=2000, cached_tokens=1000, output_tokens=500
    )


def test_estimate_is_the_last_real_reading_plus_booked_consumption(tmp_path: Path) -> None:
    config = policy(tmp_path).quota
    estimated = estimate_windows(_estimating_state(), config, NOW)
    # Weighted: (2000 - 1000) + 1000 * 0.1 + 500 = 1600 tokens; weekly has a coefficient,
    # five_hour has none and keeps its real value.
    assert [(w.name, w.used_percent) for w in estimated] == [
        ("weekly", pytest.approx(10 + 1.6)),
        ("five_hour", 40),
    ]
    capped = _estimating_state().model_copy(
        update={"folded": TokenTally(output_tokens=10**9), "buckets": ()}
    )
    assert estimate_windows(capped, config, NOW)[0].used_percent == 100
    # A window whose reset time has passed counts as reset.
    later = estimate_windows(_estimating_state(), config, NOW + timedelta(hours=4))
    assert [(w.used_percent, w.resets_at) for w in later] == [(0, None), (0, None)]


def test_build_snapshot_marks_real_readings_and_estimates(tmp_path: Path) -> None:
    config = policy(tmp_path).quota
    state = _estimating_state()
    reading = QuotaReading(
        windows=(QuotaWindow(name="weekly", used_percent=13, resets_at=NOW + timedelta(hours=3)),)
    )
    real = build_snapshot(Vendor.CODEX, reading, state, config, NOW)
    assert not real.estimated and real.detail == ""
    assert [(w.name, w.used_percent) for w in real.windows] == [("weekly", 13)]
    # The window rose 3 points while 1600 weighted tokens were booked: a new observation.
    assert [(s.window, s.used_delta, s.weighted_tokens) for s in real.samples] == [
        ("weekly", 3, pytest.approx(1600))
    ]
    failed = build_snapshot(Vendor.CODEX, None, state, config, NOW, failure="the CLI is gone")
    assert failed.estimated and failed.detail == "the CLI is gone" and failed.samples == ()
    assert failed.windows == estimate_windows(state, config, NOW)
    nothing = build_snapshot(Vendor.CODEX, None, None, config, NOW)
    assert nothing.estimated and nothing.windows == ()


# ---------------------------------------------------------------------------- pause and resume


def test_plan_pause_waits_for_the_reset_plus_the_delay_and_never_shortens(tmp_path: Path) -> None:
    config = policy(tmp_path).quota
    reset = NOW + timedelta(hours=5)
    paused = plan_pause(Vendor.CODEX, None, reset, NOW, config, detail="5-hour limit")
    assert isinstance(paused, VendorPaused)
    assert (paused.until, paused.resume_at) == (reset, reset + timedelta(minutes=10))
    assert "usage limit" in paused.reason and "5-hour limit" in paused.reason

    state = VendorState(paused_until=reset, resume_at=reset + timedelta(minutes=10))
    assert plan_pause(Vendor.CODEX, state, reset, NOW, config) is None  # same wait: nothing new
    assert plan_pause(Vendor.CODEX, state, reset - timedelta(hours=1), NOW, config) is None
    later = plan_pause(Vendor.CODEX, state, reset + timedelta(hours=1), NOW, config)
    assert later is not None and later.until == reset + timedelta(hours=1)

    # Without a reset time the vendor is retried after one read interval.
    unknown = plan_pause(Vendor.CODEX, None, None, NOW, config)
    assert unknown is not None and unknown.until == NOW + timedelta(minutes=10)
    assert unknown.resume_at == NOW + timedelta(minutes=20)


def test_decide_resume_resumes_or_waits_for_the_next_reset(tmp_path: Path) -> None:
    config = policy(tmp_path).quota
    assert decide_resume(Vendor.CODEX, None, config, NOW) == VendorResumed(vendor=Vendor.CODEX)
    fresh = VendorState(windows=(win("five_hour", 5, NOW + timedelta(hours=5)),))
    assert decide_resume(Vendor.CODEX, fresh, config, NOW) == VendorResumed(vendor=Vendor.CODEX)

    reset = NOW + timedelta(hours=2)
    used_up = VendorState(windows=(win("five_hour", 100, reset), win("weekly", 10)))
    again = decide_resume(Vendor.CODEX, used_up, config, NOW)
    assert isinstance(again, VendorPaused)
    assert (again.until, again.resume_at) == (reset, reset + timedelta(minutes=10))
    assert "five_hour" in again.reason and "waiting again" in again.reason

    # No usable reset time (missing or already past): retry after one read interval.
    for resets_at in (None, NOW - timedelta(minutes=1)):
        stale = VendorState(windows=(win("weekly", 99, resets_at),))
        retry = decide_resume(Vendor.CODEX, stale, config, NOW)
        assert isinstance(retry, VendorPaused)
        assert (retry.until, retry.resume_at) == (NOW, NOW + timedelta(minutes=10))


# ---------------------------------------------------------------------------- ports


def test_timer_names_round_trip() -> None:
    for vendor in Vendor:
        assert timer_vendor(resume_timer(vendor)) is vendor
    assert timer_vendor("quota-read") is None
    assert timer_vendor("vendor-resume:nobody") is None


async def test_driver_reader_reads_the_vendors_driver_and_reports_a_missing_one() -> None:
    reading = QuotaReading(windows=(QuotaWindow(name="weekly", used_percent=12),))
    reader = DriverQuotaReader({Vendor.CODEX: FakeDriver((), vendor=Vendor.CODEX, quota=reading)})
    assert await reader.read(Vendor.CODEX) == reading
    with pytest.raises(QuotaUnavailable, match="No driver for claude"):
        await reader.read(Vendor.CLAUDE)


def test_tokens_stay_booked_when_the_weekly_reading_has_not_moved_yet() -> None:
    """A coarse or lagging source (claude's weekly figure) shows a task's use on a later read:
    the tokens must stay booked until it does, or no conversion sample ever forms (T-060)."""
    reset = NOW + timedelta(hours=3)
    before = (win("weekly", 10, reset), win("five_hour", 40, reset))
    flat = (win("weekly", 10, reset), win("five_hour", 41, reset))
    assert carries_tokens(before, flat, 1000, conversion_samples(before, flat, 1000))
    moved = (win("weekly", 10.3, reset),)
    assert not carries_tokens(before, moved, 1000, conversion_samples(before, moved, 1000))
    assert not carries_tokens(before, flat, 0, ())  # nothing was booked
    assert not carries_tokens((), flat, 1000, ())  # no earlier reading to compare with
    rolled = (win("weekly", 1, reset + timedelta(days=7)),)
    assert not carries_tokens(before, rolled, 1000, ())  # a new window: start over
    assert not carries_tokens(before, (win("five_hour", 41, reset),), 1000, ())  # no weekly


def test_build_snapshot_asks_to_keep_the_tokens_of_an_unmoved_reading(tmp_path: Path) -> None:
    config = policy(tmp_path).quota
    reset = NOW + timedelta(hours=3)
    state = _estimating_state()
    flat = QuotaReading(windows=(QuotaWindow(name="weekly", used_percent=10, resets_at=reset),))
    snapshot = build_snapshot(Vendor.CODEX, flat, state, config, NOW)
    assert snapshot.samples == () and snapshot.carry_tokens
    moved = QuotaReading(windows=(QuotaWindow(name="weekly", used_percent=13, resets_at=reset),))
    assert not build_snapshot(Vendor.CODEX, moved, state, config, NOW).carry_tokens
