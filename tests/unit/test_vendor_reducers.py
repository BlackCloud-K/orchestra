"""The vendor projection of the reducer: snapshots, pauses and the booked-token ledger."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from effects_support import load_policy
from orchestra.drivers.base import QuotaReading, QuotaWindow
from orchestra.kernel.quota import build_snapshot
from orchestra.kernel.reducers.state import TaskStatus, TokenTally
from orchestra.kernel.reducers.vendors import (
    BUCKET_MINUTES,
    MAX_BUCKETS,
    MAX_SAMPLES,
    bucket_start,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import (
    ConversionSample,
    QuotaSnapshot,
    QuotaWindowReading,
    TaskCostAttributed,
    VendorPaused,
    VendorResumed,
)

from support import KERNEL, Run, task_spec

AT = datetime(2026, 12, 8, 12, 7, 31, tzinfo=UTC)


def window(name: str, used: float) -> QuotaWindowReading:
    return QuotaWindowReading(name=name, used_percent=used, resets_at=AT + timedelta(hours=1))


def sample(delta: float = 1, tokens: float = 100, name: str = "weekly") -> ConversionSample:
    return ConversionSample(window=name, used_delta=delta, weighted_tokens=tokens)


def run_with_task() -> Run:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.drive("T-0001", TaskStatus.RUNNING)
    return run


def cost(*, at: datetime | None, input_tokens: int = 100, output: int = 10) -> TaskCostAttributed:
    return TaskCostAttributed(
        task="T-0001",
        vendor=Vendor.CODEX,
        input_tokens=input_tokens,
        cached_tokens=40,
        output_tokens=output,
        at=at,
    )


def test_a_real_snapshot_replaces_the_windows_and_restarts_the_ledger() -> None:
    run = run_with_task()
    run.do(cost(at=AT), actor=KERNEL)
    assert run.state.vendors[Vendor.CODEX].buckets
    snapshot = QuotaSnapshot(
        vendor=Vendor.CODEX,
        windows=(window("weekly", 12),),
        samples=(sample(), sample(2, 50)),
    )
    state = run.do(snapshot, actor=KERNEL, mission=None)
    vendor = state.vendors[Vendor.CODEX]
    assert vendor.windows == vendor.real_windows == snapshot.windows
    assert not vendor.estimated
    assert vendor.samples == {"weekly": (sample(), sample(2, 50))}
    assert vendor.buckets == () and vendor.folded == TokenTally()
    assert Vendor.CLAUDE not in state.vendors  # other vendors are untouched


def test_an_estimated_snapshot_keeps_the_real_reading_and_the_ledger() -> None:
    run = run_with_task()
    run.do(
        QuotaSnapshot(vendor=Vendor.CODEX, windows=(window("weekly", 10),)),
        actor=KERNEL,
        mission=None,
    )
    run.do(cost(at=AT), actor=KERNEL)
    estimate = QuotaSnapshot(vendor=Vendor.CODEX, windows=(window("weekly", 11),), estimated=True)
    vendor = run.do(estimate, actor=KERNEL, mission=None).vendors[Vendor.CODEX]
    assert vendor.estimated and vendor.windows == estimate.windows
    assert vendor.real_windows == (window("weekly", 10),)
    assert vendor.buckets  # tokens still count towards the next estimate and sample


def test_conversion_samples_slide_over_the_latest_observations() -> None:
    run = Run()
    for index in range(MAX_SAMPLES + 3):
        run.do(
            QuotaSnapshot(
                vendor=Vendor.CODEX,
                windows=(window("weekly", 1 + index),),
                samples=(sample(delta=index + 1),),
            ),
            actor=KERNEL,
            mission=None,
        )
    kept = run.state.vendors[Vendor.CODEX].samples["weekly"]
    assert [s.used_delta for s in kept] == [float(i + 1) for i in range(3, MAX_SAMPLES + 3)]


def test_booked_tokens_go_into_15_minute_buckets() -> None:
    assert BUCKET_MINUTES == 15
    assert bucket_start(AT) == datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    run = run_with_task()
    run.do(cost(at=AT), actor=KERNEL)
    run.do(cost(at=AT + timedelta(minutes=3)), actor=KERNEL)  # same bucket
    run.do(cost(at=AT - timedelta(minutes=20), input_tokens=7), actor=KERNEL)  # an earlier one
    run.do(cost(at=None, input_tokens=5, output=1), actor=KERNEL)  # no timestamp: folded
    vendor = run.state.vendors[Vendor.CODEX]
    assert [(b.start.isoformat(), b.tally.input_tokens) for b in vendor.buckets] == [
        ("2026-12-08T11:45:00+00:00", 7),
        ("2026-12-08T12:00:00+00:00", 200),
    ]
    assert vendor.folded == TokenTally(input_tokens=5, cached_tokens=40, output_tokens=1)
    # The task's own cost projection still works as before.
    assert run.state.tasks["T-0001"].cost.input_tokens == 212


def test_old_buckets_fold_into_the_remainder() -> None:
    run = run_with_task()
    for index in range(MAX_BUCKETS + 2):
        run.do(cost(at=AT + timedelta(minutes=BUCKET_MINUTES * index), output=1), actor=KERNEL)
    vendor = run.state.vendors[Vendor.CODEX]
    assert len(vendor.buckets) == MAX_BUCKETS
    assert vendor.folded.output_tokens == 2  # the two oldest buckets
    assert vendor.buckets[0].start == bucket_start(AT) + timedelta(minutes=BUCKET_MINUTES * 2)


def test_pause_and_resume_follow_the_rules() -> None:
    run = Run()
    until = AT + timedelta(hours=5)
    first = VendorPaused(vendor=Vendor.CODEX, until=until, resume_at=until + timedelta(minutes=10))
    state = run.do(first, actor=KERNEL, mission=None)
    vendor = state.vendors[Vendor.CODEX]
    assert (vendor.paused_until, vendor.resume_at) == (first.until, first.resume_at)

    rejected = run.reject(first, actor=KERNEL, mission=None)  # not later: refused with a hint
    assert "already paused" in rejected.reason and "later reset time" in rejected.hint
    earlier = first.model_copy(update={"resume_at": first.resume_at - timedelta(minutes=1)})
    run.reject(earlier, actor=KERNEL, mission=None)
    later = first.model_copy(update={"resume_at": first.resume_at + timedelta(hours=2)})
    assert (
        run.do(later, actor=KERNEL, mission=None).vendors[Vendor.CODEX].resume_at == later.resume_at
    )

    resumed = run.do(VendorResumed(vendor=Vendor.CODEX), actor=KERNEL, mission=None)
    assert resumed.vendors[Vendor.CODEX].paused_until is None
    assert resumed.vendors[Vendor.CODEX].resume_at is None
    again = run.reject(VendorResumed(vendor=Vendor.CODEX), actor=KERNEL, mission=None)
    assert "not paused" in again.reason and again.hint
    other = run.reject(VendorResumed(vendor=Vendor.CLAUDE), actor=KERNEL, mission=None)
    assert "claude is not paused" in other.reason
    # A new pause is accepted again after the resume, whatever its time.
    run.do(first, actor=KERNEL, mission=None)


def test_a_snapshot_that_carries_tokens_keeps_the_ledger_for_the_next_reading() -> None:
    run = run_with_task()
    run.do(cost(at=AT), actor=KERNEL)
    booked = run.state.vendors[Vendor.CODEX].buckets
    flat = QuotaSnapshot(vendor=Vendor.CODEX, windows=(window("weekly", 12),), carry_tokens=True)
    vendor = run.do(flat, actor=KERNEL, mission=None).vendors[Vendor.CODEX]
    assert vendor.buckets == booked and vendor.real_windows == flat.windows
    again = QuotaSnapshot(vendor=Vendor.CODEX, windows=(window("weekly", 13),))
    vendor = run.do(again, actor=KERNEL, mission=None).vendors[Vendor.CODEX]
    assert vendor.buckets == () and vendor.folded == TokenTally()  # without the flag: start over


def test_a_lagging_reading_still_yields_a_sample_with_the_carried_tokens(tmp_path: Path) -> None:
    """The claude case of T-060: the read right after a task shows no rise, a later one does."""
    quota = load_policy(tmp_path).global_config.quota
    run = run_with_task()
    reset = AT + timedelta(days=3)

    def reading(used: float) -> QuotaReading:
        return QuotaReading(
            windows=(QuotaWindow(name="weekly", used_percent=used, resets_at=reset),)
        )

    def read(used: float) -> QuotaSnapshot:
        state = run.state.vendors.get(Vendor.CODEX)
        snap = build_snapshot(Vendor.CODEX, reading(used), state, quota, AT)
        run.do(snap, actor=KERNEL, mission=None)
        return snap

    read(50.0)  # the baseline
    run.do(cost(at=AT), actor=KERNEL)
    assert read(50.0).samples == ()  # right after the task: nothing yet
    later = read(50.3)  # the lagging figure catches up
    (found,) = later.samples
    assert found.used_delta == pytest.approx(0.3) and found.weighted_tokens > 0
    assert run.state.vendors[Vendor.CODEX].samples["weekly"] == (found,)
