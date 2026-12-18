"""Quota service scenarios: ledger, estimates and restarts (WP2.5, QTA-02/09, EXE-09, 5.3).

The whole kernel runs with fake drivers over real HTTP, log and git; reads are scripted through
the harness and the manual clock moves the timers (ADR-08).
"""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from effects_support import runnable
from orchestra.drivers.base import QuotaWindow, RateLimitError, TokenUsage
from orchestra.drivers.fake import Reply
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.payloads import QuotaSnapshot
from scenario_support import KernelHarness, delivered

USAGE = TokenUsage(input_tokens=1000, cached_input_tokens=500, output_tokens=500)
"""Weighted: (1000 - 500) + 0.1 * 500 + 500 = 1050 tokens."""


def metered(task: str) -> Reply:
    return replace(delivered(task, "ok"), usage=USAGE)


def codex(event: Event) -> bool:
    return event.payload["vendor"] == "codex"


class Meter:
    """Runs one task at a time against a scripted weekly reading and waits for its read."""

    def __init__(self, harness: KernelHarness) -> None:
        self.harness = harness
        self.reset = harness.clock.now() + timedelta(days=3)
        self.snapshots = 0
        self.count = 0

    def run(self, used: float) -> str:
        harness = self.harness
        self.count += 1
        task = f"T-{self.count:04d}"
        harness.set_quota(
            Vendor.CODEX, QuotaWindow(name="weekly", used_percent=used, resets_at=self.reset)
        )
        harness.script(task, metered(task))
        harness.submit(runnable(task))
        harness.wait_status(task, TaskStatus.VERIFIED)
        self.snapshots += 1
        harness.wait_events(EventType.QUOTA_SNAPSHOT, self.snapshots, codex)
        return task


def test_finished_tasks_book_tokens_and_estimates_follow_the_conversion_samples(
    harness: KernelHarness,
) -> None:
    """QTA-02, QTA-09: tokens come from the driver; quota_pct needs three observations; a failed
    read is an estimate that accumulates the booked consumption."""
    harness.start()
    harness.prepare_mission()
    meter = Meter(harness)

    first = meter.run(10)  # the baseline reading: no sample yet
    meter.run(12)
    meter.run(14)  # two observations: still not enough
    (cost,) = harness.events_of(EventType.TASK_COST_ATTRIBUTED, first)
    assert cost.payload["vendor"] == "codex"
    assert (cost.payload["input_tokens"], cost.payload["cached_tokens"]) == (1000, 500)
    assert cost.payload["output_tokens"] == 500 and cost.payload["quota_pct"] is None
    assert datetime.fromisoformat(str(cost.payload["at"])) == harness.clock.now()
    costs = harness.events_of(EventType.TASK_COST_ATTRIBUTED)
    assert [c.payload["quota_pct"] for c in costs] == [None, None, None]

    meter.run(16)  # the third observation: 3 x (2 points per 1050 weighted tokens)
    fourth = harness.events_of(EventType.TASK_COST_ATTRIBUTED)[-1]
    assert fourth.payload["quota_pct"] is None  # computed before its own reading arrived
    meter.run(18)
    fifth = harness.events_of(EventType.TASK_COST_ATTRIBUTED)[-1]
    assert fifth.payload["quota_pct"] == pytest.approx(2.0, abs=1e-3)
    snapshot = harness.events_of(EventType.QUOTA_SNAPSHOT)[-1]
    assert snapshot.payload["estimated"] is False and snapshot.payload["samples"]

    # The read fails now: the snapshot is an estimate (last reading + booked consumption).
    harness.fail_quota(Vendor.CODEX)
    sixth = f"T-{meter.count + 1:04d}"
    harness.script(sixth, metered(sixth))
    harness.submit(runnable(sixth))
    harness.wait_status(sixth, TaskStatus.VERIFIED)
    estimates = harness.wait_events(
        EventType.QUOTA_SNAPSHOT, 1, lambda e: e.payload["estimated"] is True
    )
    (weekly,) = QuotaSnapshot.model_validate(estimates[0].payload).windows
    assert weekly.name == "weekly" and weekly.used_percent == pytest.approx(20.0)  # 18 + 2
    assert "read failed" in str(estimates[0].payload["detail"])

    seventh = f"T-{meter.count + 2:04d}"
    harness.script(seventh, metered(seventh))
    harness.submit(runnable(seventh))
    harness.wait_status(seventh, TaskStatus.VERIFIED)
    later = harness.wait_events(
        EventType.QUOTA_SNAPSHOT, 2, lambda e: e.payload["estimated"] is True
    )
    (accumulated,) = QuotaSnapshot.model_validate(later[1].payload).windows
    assert accumulated.used_percent == pytest.approx(22.0)  # the booked consumption accumulates


def test_a_restart_after_vendor_paused_rebuilds_the_timer_and_resumes_exactly_once(
    harness: KernelHarness,
) -> None:
    """EXE-09, 5.7: the resume timer comes back from the log; replay repeats nothing."""
    harness.start()
    resets_at = harness.clock.now() + timedelta(hours=2)
    harness.script(
        "T-0001",
        RateLimitError(resets_at=resets_at, raw="usage limit reached"),
        delivered("T-0001", "ok"),
    )
    harness.prepare_mission()
    harness.submit(runnable("T-0001"))
    harness.wait_status("T-0001", TaskStatus.PAUSED_QUOTA)
    harness.wait_events(EventType.VENDOR_PAUSED, 1)

    harness.crash()
    harness.start()
    harness.wait_events(EventType.KERNEL_RECOVERED, 1)
    assert harness.client.get_task("T-0001").summary.status == "paused_quota"
    assert len(harness.events_of(EventType.VENDOR_PAUSED)) == 1  # recovery did not pause twice

    harness.advance_and_fire(timedelta(hours=2, minutes=10))  # the rebuilt timer is due
    harness.wait_status(
        "T-0001", TaskStatus.VERIFIED, tolerate=frozenset({TaskStatus.PAUSED_QUOTA})
    )
    assert len(harness.events_of(EventType.VENDOR_RESUMED)) == 1
    assert len(harness.events_of(EventType.TASK_READY, "T-0001")) == 1

    # Another restart replays the whole log and writes only its own recovery marker.
    before = harness.events()
    harness.stop()
    harness.start()
    harness.wait_events(EventType.KERNEL_RECOVERED, 2)
    # The start-up quota read (timer and snapshots) is the only other thing a start writes.
    startup = {EventType.TIMER_FIRED, EventType.QUOTA_SNAPSHOT}
    added = [e for e in harness.events()[len(before) :] if e.type not in startup]
    assert [event.type for event in added] == [EventType.KERNEL_RECOVERED]
    assert len(harness.events_of(EventType.VENDOR_RESUMED)) == 1
    assert len(harness.events_of(EventType.TASK_READY, "T-0001")) == 1
    assert len(harness.events_of(EventType.TASK_DISPATCHED, "T-0001")) == 2
