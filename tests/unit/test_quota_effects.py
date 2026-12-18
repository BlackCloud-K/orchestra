"""The quota effects over in-memory ports: reads, pause, resume timer, ready fan-out, recovery."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import pytest

import orchestra.kernel.effects.quota as quota_effects
from effects_support import MemoryKernel, load_policy, runnable
from orchestra.drivers.base import QuotaReading, QuotaWindow
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects.quota import QuotaEffects
from orchestra.kernel.quota import QuotaUnavailable
from orchestra.kernel.recovery import plan_recovery
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.timers import Timers
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventDraft, EventType
from orchestra.schemas.payloads import (
    BranchCreated,
    ConversionSample,
    InterruptReason,
    MissionActivated,
    MissionCreated,
    QuotaSnapshot,
    QuotaWindowReading,
    TaskAccepted,
    TaskCostAttributed,
    TaskDispatched,
    TaskInterrupted,
    TaskQueued,
    TaskReady,
    TaskStarted,
    TaskSubmitted,
    VendorPaused,
    VendorResumed,
    typed_draft,
)

from support import KERNEL, Run, mission_spec

T1, T2 = "T-0001", "T-0002"


@dataclass(slots=True)
class ScriptedReader:
    """A quota reader whose answers the test sets: per vendor windows, a failure, or no source."""

    windows: dict[Vendor, tuple[QuotaWindow, ...]] = field(
        default_factory=dict[Vendor, tuple[QuotaWindow, ...]]
    )
    failing: set[Vendor] = field(default_factory=set[Vendor])
    unavailable: set[Vendor] = field(default_factory=set[Vendor])
    calls: list[Vendor] = field(default_factory=list[Vendor])

    async def read(self, vendor: Vendor) -> QuotaReading:
        self.calls.append(vendor)
        if vendor in self.unavailable:
            raise QuotaUnavailable("no driver in this test")
        if vendor in self.failing:
            raise RuntimeError("the CLI is not signed in")
        return QuotaReading(windows=self.windows.get(vendor, ()))


@dataclass(slots=True)
class Service:
    kernel: MemoryKernel
    effects: QuotaEffects
    timers: Timers
    reader: ScriptedReader
    clock: ManualClock

    async def idle(self) -> None:
        async with asyncio.timeout(10):
            while pending := list(self.effects.pending()):
                await asyncio.gather(*pending, return_exceptions=True)

    async def fire(self, delta: timedelta) -> tuple[Event, ...]:
        self.clock.advance(delta)
        fired = await self.timers.fire_due()
        await self.idle()
        return fired

    def types(self, after: int = 0) -> list[EventType]:
        return [event.type for event in self.kernel.events if event.seq > after]

    async def start_tasks(self, *tasks: str) -> None:
        kernel = self.kernel
        await kernel.write(MissionCreated(spec=mission_spec()))
        await kernel.write(MissionActivated())
        await kernel.write(BranchCreated(title="main"), branch="B-01")
        for task in tasks:
            await kernel.write(TaskSubmitted(spec=runnable(task)), branch="B-01")
            await kernel.write(TaskQueued(task=task), branch="B-01")
            route = TaskDispatched(task=task, vendor=Vendor.CODEX, model="m", reason="test")
            await kernel.write(route, branch="B-01")
            await kernel.write(TaskAccepted(task=task), branch="B-01")
            await kernel.write(TaskStarted(task=task), branch="B-01")

    async def rate_limit(self, task: str, hours: float) -> Event:
        payload = TaskInterrupted(
            task=task,
            reason=InterruptReason.RATE_LIMITED,
            until=self.clock.now() + timedelta(hours=hours),
            detail="usage limit reached",
        )
        event = await self.kernel.write(payload, branch="B-01")
        await self.idle()
        return event


def make_service(
    tmp_path: Path,
    clock: ManualClock,
    *,
    reader: ScriptedReader | None = None,
    use_reader: bool = True,
    commit: Callable[[MemoryKernel], Callable[[EventDraft], Awaitable[Event]]] | None = None,
) -> Service:
    kernel = MemoryKernel(clock)
    timers = Timers(kernel, clock=clock)
    scripted = reader or ScriptedReader()
    effects = QuotaEffects(
        kernel,
        load_policy(tmp_path),
        reader=scripted if use_reader else None,
        timers=timers,
        clock=clock,
        commit=commit(kernel) if commit else kernel.emit,
        resolved=set(),
    )

    async def listener(event: Event, state: object) -> None:
        effects.on_event(event)

    kernel.subscribe(listener)
    return Service(kernel, effects, timers, scripted, clock)


def when(event: Event, key: str) -> datetime:
    return datetime.fromisoformat(str(event.payload[key]))


def window(name: str, used: float, resets_at: datetime | None = None) -> QuotaWindow:
    return QuotaWindow(name=name, used_percent=used, resets_at=resets_at)


# ---------------------------------------------------------------------------- the main path


async def test_limit_pause_timer_refresh_resume_and_ready(
    tmp_path: Path, clock: ManualClock
) -> None:
    service = make_service(tmp_path, clock)
    kernel, reader = service.kernel, service.reader
    start = clock.now()
    await service.start_tasks(T1)
    interrupted = await service.rate_limit(T1, 1)

    paused = kernel.events[-1]
    assert paused.type is EventType.VENDOR_PAUSED and paused.causation == interrupted.id
    assert paused.payload["vendor"] == "codex"
    assert when(paused, "until") == start + timedelta(hours=1)
    assert when(paused, "resume_at") == start + timedelta(hours=1, minutes=10)
    assert kernel.state.tasks[T1].status is TaskStatus.PAUSED_QUOTA

    # Nothing happens before the resume time; at the idle interval the service only reads.
    assert [e.payload["name"] for e in await service.fire(timedelta(minutes=30))] == ["quota-read"]
    assert not any(e.type is EventType.VENDOR_RESUMED for e in kernel.events)

    def after(event: Event) -> Event:
        return next(e for e in kernel.events if e.causation == event.id)

    # At reset + 10 minutes the refresh still shows the window used up: paused again.
    second_reset = start + timedelta(hours=3)
    reader.windows[Vendor.CODEX] = (window("five_hour", 100, second_reset),)
    fired = await service.fire(timedelta(minutes=40))  # now: reset + 10 minutes
    timer = next(e for e in fired if e.payload["name"] == "vendor-resume:codex")
    snapshot = after(timer)
    again = after(snapshot)
    assert snapshot.type is EventType.QUOTA_SNAPSHOT and snapshot.payload["estimated"] is False
    assert again.type is EventType.VENDOR_PAUSED
    assert when(again, "resume_at") == second_reset + timedelta(minutes=10)
    assert kernel.state.vendors[Vendor.CODEX].paused_until is not None
    assert kernel.state.tasks[T1].status is TaskStatus.PAUSED_QUOTA

    # After the next reset the refresh shows free quota: resumed, then task.ready.
    reader.windows[Vendor.CODEX] = (window("five_hour", 4, start + timedelta(hours=8)),)
    fired = await service.fire(timedelta(hours=2, minutes=10))  # now: second reset + 10 minutes
    timer = next(e for e in fired if e.payload["name"] == "vendor-resume:codex")
    resumed = after(after(timer))
    ready = after(resumed)
    assert resumed.type is EventType.VENDOR_RESUMED
    assert ready.type is EventType.TASK_READY
    assert "额度已恢复" in str(ready.payload["reason"]) and ready.payload["task"] == T1
    assert kernel.state.tasks[T1].status is TaskStatus.READY
    assert kernel.state.vendors[Vendor.CODEX].paused_until is None

    # A repeated delivery of the same triggers changes nothing (idempotent effects).
    count = len(kernel.events)
    service.effects.on_event(timer)
    service.effects.on_event(resumed)
    service.effects.on_event(interrupted)
    await service.idle()
    assert len(kernel.events) == count


async def test_a_second_limit_with_an_earlier_reset_does_not_shorten_the_pause(
    tmp_path: Path, clock: ManualClock
) -> None:
    service = make_service(tmp_path, clock)
    await service.start_tasks(T1, T2)
    await service.rate_limit(T1, 5)
    before = len(service.kernel.events)
    await service.rate_limit(T2, 1)  # earlier reset: the vendor already waits longer
    assert service.types(before) == [EventType.TASK_INTERRUPTED]


async def test_without_a_quota_source_the_pause_and_resume_still_work(
    tmp_path: Path, clock: ManualClock
) -> None:
    service = make_service(tmp_path, clock, use_reader=False)
    await service.start_tasks(T1)
    await service.rate_limit(T1, 1)
    # Cost events trigger no read; the idle timer is not even armed.
    cost = TaskCostAttributed(task=T1, vendor=Vendor.CODEX, input_tokens=5, output_tokens=1)
    await service.kernel.write(cost, branch="B-01")
    await service.idle()
    fired = await service.fire(timedelta(hours=1, minutes=10))
    assert [e.payload["name"] for e in fired] == ["vendor-resume:codex"]
    types = service.types()
    assert EventType.QUOTA_SNAPSHOT not in types
    assert types[-2:] == [EventType.VENDOR_RESUMED, EventType.TASK_READY]


async def test_a_vendor_with_no_driver_is_skipped_but_still_resumes(
    tmp_path: Path, clock: ManualClock
) -> None:
    reader = ScriptedReader(unavailable=set(Vendor))
    service = make_service(tmp_path, clock, reader=reader)
    await service.start_tasks(T1)
    await service.rate_limit(T1, 1)
    await service.fire(timedelta(hours=1, minutes=10))
    assert EventType.QUOTA_SNAPSHOT not in service.types()
    assert service.kernel.state.tasks[T1].status is TaskStatus.READY


# ---------------------------------------------------------------------------- reads


async def test_every_task_cost_triggers_a_read_and_the_idle_timer_reads_all_vendors(
    tmp_path: Path, clock: ManualClock
) -> None:
    service = make_service(tmp_path, clock)
    await service.start_tasks(T1)
    reader = service.reader
    reader.windows[Vendor.CODEX] = (window("weekly", 11, clock.now() + timedelta(days=3)),)
    cost = TaskCostAttributed(task=T1, vendor=Vendor.CODEX, input_tokens=5, output_tokens=1)
    event = await service.kernel.write(cost, branch="B-01")
    await service.idle()
    snapshot = service.kernel.events[-1]
    assert snapshot.type is EventType.QUOTA_SNAPSHOT and snapshot.causation == event.id
    assert reader.calls == [Vendor.CODEX]
    assert service.kernel.state.vendors[Vendor.CODEX].windows[0].used_percent == 11
    assert service.kernel.state.vendors[Vendor.CODEX].read_at == clock.now()

    # The idle timer reads Claude and Codex (not agy) and re-arms itself relative to observed.
    first = await service.fire(timedelta(minutes=10))
    assert [e.payload["name"] for e in first] == ["quota-read"]
    assert reader.calls[1:] == [Vendor.CLAUDE, Vendor.CODEX]
    assert await service.fire(timedelta(minutes=9)) == ()
    assert [e.payload["name"] for e in await service.fire(timedelta(minutes=1))] == ["quota-read"]


async def test_a_failed_read_writes_an_estimate_once_and_marks_it(
    tmp_path: Path, clock: ManualClock
) -> None:
    service = make_service(tmp_path, clock)
    kernel, reader = service.kernel, service.reader
    await service.start_tasks(T1)
    base = QuotaSnapshot(
        vendor=Vendor.CODEX,
        windows=(QuotaWindowReading(name="weekly", used_percent=10),),
        read_at=clock.now() - timedelta(minutes=5),
        samples=(ConversionSample(window="weekly", used_delta=2, weighted_tokens=2000),) * 3,
    )
    await kernel.write(base)
    reader.failing.update(Vendor)
    cost = TaskCostAttributed(
        task=T1,
        vendor=Vendor.CODEX,
        input_tokens=1500,
        cached_tokens=0,
        output_tokens=500,
        at=clock.now(),
    )
    await kernel.write(cost, branch="B-01")
    await service.idle()
    estimate = kernel.events[-1]
    assert estimate.type is EventType.QUOTA_SNAPSHOT and estimate.payload["estimated"] is True
    assert "read failed" in str(estimate.payload["detail"]) and "signed in" in str(
        estimate.payload["detail"]
    )
    (weekly,) = kernel.state.vendors[Vendor.CODEX].windows
    assert weekly.used_percent == 12.0  # 10 + 2000 weighted tokens * 0.001 points per token
    assert kernel.state.vendors[Vendor.CODEX].estimated
    assert kernel.state.vendors[Vendor.CODEX].read_at == base.read_at

    # More booked consumption moves the estimate; an unchanged estimate is not written again.
    more = cost.model_copy(update={"input_tokens": 500, "output_tokens": 500})
    await kernel.write(more, branch="B-01")
    await service.idle()
    assert kernel.state.vendors[Vendor.CODEX].windows[0].used_percent == 13.0
    count = len(kernel.events)
    await service.fire(timedelta(minutes=10))  # the idle read fails again for every vendor
    written = [e for e in kernel.events if e.seq > count and e.type is EventType.QUOTA_SNAPSHOT]
    assert [e.payload["vendor"] for e in written] == ["claude"]  # codex unchanged, agy skipped
    assert all(e.payload["estimated"] for e in written)

    # A real read after the outage replaces the estimate and starts a new sample.
    reader.failing.clear()
    reader.windows[Vendor.CODEX] = (window("weekly", 14, clock.now() + timedelta(days=3)),)
    await service.fire(timedelta(minutes=10))
    vendor = kernel.state.vendors[Vendor.CODEX]
    assert not vendor.estimated and vendor.windows[0].used_percent == 14
    assert vendor.buckets == () and len(vendor.samples["weekly"]) == 4


async def test_a_read_that_never_answers_counts_as_failed(
    tmp_path: Path, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Stuck:
        async def read(self, vendor: Vendor) -> QuotaReading:
            await asyncio.sleep(3600)
            return QuotaReading()

    monkeypatch.setattr(quota_effects, "READ_TIMEOUT_SECONDS", 0.01)
    kernel = MemoryKernel(clock)
    effects = QuotaEffects(
        kernel,
        load_policy(tmp_path),
        reader=Stuck(),
        timers=None,
        clock=clock,
        commit=kernel.emit,
        resolved=set(),
    )

    async def listener(event: Event, state: object) -> None:
        effects.on_event(event)

    kernel.subscribe(listener)
    await Service(
        kernel, effects, Timers(kernel, clock=clock), ScriptedReader(), clock
    ).start_tasks(T1)
    await kernel.write(
        TaskCostAttributed(task=T1, vendor=Vendor.CODEX, input_tokens=1, output_tokens=1),
        branch="B-01",
    )
    async with asyncio.timeout(10):
        while pending := list(effects.pending()):
            await asyncio.gather(*pending)
    assert kernel.events[-1].type is EventType.QUOTA_SNAPSHOT
    assert kernel.events[-1].payload["estimated"] is True


# ---------------------------------------------------------------------------- failures


async def test_a_resume_that_fails_is_tried_again_after_one_interval(
    tmp_path: Path, clock: ManualClock
) -> None:
    failures: list[EventType] = []

    def flaky(kernel: MemoryKernel) -> Callable[[EventDraft], Awaitable[Event]]:
        async def commit(draft: EventDraft) -> Event:
            if draft.type is EventType.VENDOR_RESUMED and not failures:
                failures.append(draft.type)
                raise RuntimeError("the log is busy")
            return await kernel.emit(draft)

        return commit

    service = make_service(tmp_path, clock, commit=flaky)
    await service.start_tasks(T1)
    await service.rate_limit(T1, 1)
    await service.fire(timedelta(hours=1, minutes=10))
    assert failures and service.kernel.state.vendors[Vendor.CODEX].paused_until is not None
    await service.fire(timedelta(minutes=10))  # the retry timer
    assert service.kernel.state.tasks[T1].status is TaskStatus.READY


async def test_closing_stops_the_effects(tmp_path: Path, clock: ManualClock) -> None:
    service = make_service(tmp_path, clock)
    await service.start_tasks(T1)
    await service.effects.close()
    count = len(service.kernel.events)
    await service.rate_limit(T1, 1)
    assert len(service.kernel.events) == count + 1  # only the interruption itself


# ---------------------------------------------------------------------------- recovery


def _paused_run() -> tuple[Run, Event]:
    run = Run()
    run.mission()
    run.submit(runnable(T1))
    run.drive(T1, TaskStatus.PAUSED_QUOTA)
    interrupted = next(e for e in reversed(run.events) if e.type is EventType.TASK_INTERRUPTED)
    return run, interrupted


def _paused_draft(cause: Event, hours: int = 5) -> EventDraft:
    until = cause.ts + timedelta(hours=hours)
    payload = VendorPaused(
        vendor=Vendor.CODEX, until=until, resume_at=until + timedelta(minutes=10)
    )
    return typed_draft(payload, actor=KERNEL, causation=cause.id)


def test_recovery_redoes_a_pause_the_kernel_died_before_writing() -> None:
    run, interrupted = _paused_run()
    plan = plan_recovery(run.state, iter(run.events))
    assert interrupted in plan.pending and plan.timers == ()

    run.do_draft(_paused_draft(interrupted))
    done = plan_recovery(run.state, iter(run.events))
    assert interrupted not in done.pending and interrupted.id in done.resolved
    state = run.state.vendors[Vendor.CODEX]
    assert done.timers == (("vendor-resume:codex", state.resume_at),)


def test_recovery_finishes_a_ready_fan_out_the_kernel_died_in() -> None:
    run, interrupted = _paused_run()
    run.do_draft(_paused_draft(interrupted))
    resumed = run.do(VendorResumed(vendor=Vendor.CODEX), actor=KERNEL, mission=None)
    assert resumed.vendors[Vendor.CODEX].paused_until is None
    resumed_event = run.events[-1]
    plan = plan_recovery(run.state, iter(run.events))
    assert resumed_event in plan.pending and plan.timers == ()  # T-0001 still waits

    run.do(TaskReady(task=T1, reason="quota restored"), actor=KERNEL, branch="B-01")
    done = plan_recovery(run.state, iter(run.events))
    assert resumed_event not in done.pending and interrupted not in done.pending


def test_recovery_ignores_an_old_resume_when_the_vendor_paused_again() -> None:
    run, interrupted = _paused_run()
    run.do_draft(_paused_draft(interrupted))
    run.do(VendorResumed(vendor=Vendor.CODEX), actor=KERNEL, mission=None)
    resumed_event = run.events[-1]
    run.do_draft(_paused_draft(run.events[-1], hours=8))  # a later pause, T-0001 still waiting
    plan = plan_recovery(run.state, iter(run.events))
    assert resumed_event not in plan.pending
    assert [name for name, _ in plan.timers] == ["vendor-resume:codex"]


# ---------------------------------------------------------------------------- ensure_fresh


async def test_ensure_fresh_reads_only_when_missing_or_stale_and_coalesces(
    tmp_path: Path, clock: ManualClock
) -> None:
    gate = asyncio.Event()
    calls: list[Vendor] = []

    class SlowReader:
        async def read(self, vendor: Vendor) -> QuotaReading:
            calls.append(vendor)
            await gate.wait()
            return QuotaReading(windows=(window("weekly", 12, clock.now() + timedelta(days=3)),))

    kernel = MemoryKernel(clock)
    effects = QuotaEffects(
        kernel,
        load_policy(tmp_path),
        reader=SlowReader(),
        timers=None,
        clock=clock,
        commit=kernel.emit,
        resolved=set(),
    )

    # Missing reading: concurrent ensure_fresh calls coalesce into one read.
    t1 = asyncio.create_task(effects.ensure_fresh(Vendor.AGY))
    t2 = asyncio.create_task(effects.ensure_fresh(Vendor.AGY))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(t1, t2)
    assert calls == [Vendor.AGY]
    assert kernel.state.vendors[Vendor.AGY].read_at == clock.now()

    # Within read_interval_minutes (10m): does not read again.
    clock.advance(timedelta(minutes=5))
    await effects.ensure_fresh(Vendor.AGY)
    assert calls == [Vendor.AGY]

    # Exactly at read_interval_minutes (10m): still fresh.
    clock.advance(timedelta(minutes=5))
    await effects.ensure_fresh(Vendor.AGY)
    assert calls == [Vendor.AGY]

    # Older than read_interval_minutes: reads again.
    clock.advance(timedelta(minutes=1))
    await effects.ensure_fresh(Vendor.AGY)
    assert calls == [Vendor.AGY, Vendor.AGY]
    assert kernel.state.vendors[Vendor.AGY].read_at == clock.now()


async def test_agy_still_reads_on_resume_timer(tmp_path: Path, clock: ManualClock) -> None:
    service = make_service(tmp_path, clock)
    await service.kernel.write(MissionCreated(spec=mission_spec()))
    await service.kernel.write(MissionActivated())
    await service.kernel.write(BranchCreated(title="main"), branch="B-01")
    await service.kernel.write(TaskSubmitted(spec=runnable(T1)), branch="B-01")
    await service.kernel.write(TaskQueued(task=T1), branch="B-01")
    route = TaskDispatched(task=T1, vendor=Vendor.AGY, model="m", reason="test")
    await service.kernel.write(route, branch="B-01")
    await service.kernel.write(TaskAccepted(task=T1), branch="B-01")
    await service.kernel.write(TaskStarted(task=T1), branch="B-01")

    await service.rate_limit(T1, 1)
    service.reader.calls.clear()
    service.reader.windows[Vendor.AGY] = (window("weekly", 10, clock.now() + timedelta(days=5)),)
    await service.fire(timedelta(hours=1, minutes=10))
    assert Vendor.AGY in service.reader.calls
    assert service.kernel.state.vendors[Vendor.AGY].paused_until is None
