"""Quota effects: reads, vendor pauses, the resume timer and the ready fan-out (5.3).

Each effect starts from a committed event and ends by committing result events whose
``causation`` names it, so the deduplication index built from the log (``result_cause``,
``plan_recovery``) covers them. Every effect also re-checks the state before it writes, so
delivering the same trigger twice changes nothing.

Triggers and results:

==============================  ===============================================================
``task.cost_attributed``        read the vendor's quota -> ``quota.snapshot``
``timer.fired quota-read``      read every vendor with a source -> ``quota.snapshot``, re-arm
``task.interrupted`` (limit)    ``vendor.paused`` (unless the vendor already waits that long)
``vendor.paused``               arm ``vendor-resume:<vendor>`` at ``resume_at`` (no event)
``timer.fired vendor-resume``   refresh -> ``quota.snapshot`` -> ``vendor.resumed`` | re-pause
``vendor.resumed``              ``task.ready`` for every ``paused_quota`` task of the vendor
==============================  ===============================================================
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from datetime import datetime, timedelta

from orchestra.kernel.clock import Clock
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.ports import EventSink
from orchestra.kernel.quota import (
    QUOTA_READ_TIMER,
    QuotaReader,
    QuotaUnavailable,
    build_snapshot,
    decide_resume,
    plan_pause,
    resume_timer,
    timer_vendor,
)
from orchestra.kernel.reducers import InvalidEventError
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.timers import Timers
from orchestra.schemas.common import EventId, Vendor
from orchestra.schemas.events import Event, EventDraft, EventType, KernelActor
from orchestra.schemas.payloads import (
    InterruptReason,
    TaskCostAttributed,
    TaskInterrupted,
    TaskReady,
    VendorPaused,
    VendorResumed,
    typed_draft,
)

log = logging.getLogger(__name__)

READ_TIMEOUT_SECONDS = 30.0
"""A read that takes longer counts as failed, so one stuck CLI cannot stall the service."""

QUOTA_REFRESH_MIN_INTERVAL = timedelta(seconds=30)
"""Minimum interval between two live quota refreshes triggered by ``POST /quota:refresh``."""


def _observed_at(event: Event) -> datetime:
    """The time a ``timer.fired`` event reports; its envelope time if the payload lacks one."""
    raw = event.payload.get("observed_at")
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw)
        except ValueError:
            return event.ts
        if parsed.utcoffset() is not None:
            return parsed
    return event.ts


class QuotaEffects:
    """Runs the quota service's effects for one :class:`EffectRunner`."""

    def __init__(
        self,
        sink: EventSink,
        configs: LoadedConfigs,
        *,
        reader: QuotaReader | None,
        timers: Timers | None,
        clock: Clock,
        commit: Callable[[EventDraft], Awaitable[Event]],
        resolved: set[EventId],
    ) -> None:
        self._sink = sink
        self._configs = configs
        self._reader = reader
        self._timers = timers
        self._clock = clock
        self._commit = commit
        self._resolved = resolved
        self._jobs: dict[EventId, asyncio.Task[None]] = {}
        self._closed = False
        self._last_refresh_at: datetime | None = None
        self._inflight_refresh: asyncio.Task[None] | None = None
        self._inflight_vendor_reads: dict[Vendor, asyncio.Task[None]] = {}
        if reader is None:
            log.info(
                "No quota source is available, so quota is not read. Enable a driver to read it."
            )
        elif timers is not None:
            # Read once at start-up: until then the scheduler would see no quota at all.
            timers.arm(QUOTA_READ_TIMER, clock.now())

    @property
    def _interval(self) -> timedelta:
        return timedelta(minutes=self._configs.global_config.quota.read_interval_minutes)

    # ------------------------------------------------------------------ triggers

    def on_event(self, event: Event) -> None:
        """React to a committed event; never blocks the event dispatcher."""
        if self._closed:
            return
        match event.type:
            case EventType.TIMER_FIRED:
                self._on_timer(event)
            case EventType.TASK_COST_ATTRIBUTED if self._reader is not None:
                cost = TaskCostAttributed.model_validate(event.payload)
                self._start(event, lambda: self._read_after_task(event, cost.vendor))
            case EventType.TASK_INTERRUPTED:
                interrupted = TaskInterrupted.model_validate(event.payload)
                if interrupted.reason is InterruptReason.RATE_LIMITED:
                    self._start(event, lambda: self._pause(event, interrupted))
            case EventType.VENDOR_PAUSED:
                paused = VendorPaused.model_validate(event.payload)
                if self._timers is not None:
                    self._timers.arm(resume_timer(paused.vendor), paused.resume_at)
            case EventType.VENDOR_RESUMED:
                resumed = VendorResumed.model_validate(event.payload)
                self._start(event, lambda: self._ready_tasks(event, resumed.vendor))
            case _:
                pass

    def _on_timer(self, event: Event) -> None:
        name = str(event.payload.get("name", ""))
        observed = _observed_at(event)
        if name == QUOTA_READ_TIMER:
            self._start(event, lambda: self._read_all(event, observed))
        elif (vendor := timer_vendor(name)) is not None:
            self._start(event, lambda: self._resume(vendor, event, observed))

    def _start(self, trigger: Event, effect: Callable[[], Coroutine[object, object, None]]) -> None:
        if trigger.id in self._resolved or trigger.id in self._jobs:
            return
        job = asyncio.create_task(effect())
        self._jobs[trigger.id] = job
        job.add_done_callback(lambda done: self._finish(trigger.id, done))

    def _finish(self, trigger: EventId, job: asyncio.Task[None]) -> None:
        self._jobs.pop(trigger, None)
        if not job.cancelled() and (error := job.exception()) is not None:
            log.error(
                "Unable to finish a quota effect. Inspect the event log before retrying.",
                exc_info=error,
            )

    # ------------------------------------------------------------------ effects

    async def refresh_now(self) -> None:
        """Read all vendors now, subject to a 30s throttle and concurrent coalescing."""
        if self._reader is None or self._closed:
            return
        if self._inflight_refresh is not None and not self._inflight_refresh.done():
            await asyncio.shield(self._inflight_refresh)
            return
        now = self._clock.now()
        if (
            self._last_refresh_at is not None
            and (now - self._last_refresh_at) < QUOTA_REFRESH_MIN_INTERVAL
        ):
            return
        task = asyncio.create_task(self._run_refresh_now(now))
        self._inflight_refresh = task
        try:
            await asyncio.shield(task)
        finally:
            if self._inflight_refresh is task:
                self._inflight_refresh = None

    async def ensure_fresh(self, vendor: Vendor) -> None:
        """Read ``vendor`` now if it has no reading or its reading is older than the interval."""
        if self._reader is None or self._closed:
            return
        inflight = self._inflight_vendor_reads.get(vendor)
        if inflight is not None and not inflight.done():
            await asyncio.shield(inflight)
            return
        now = self._clock.now()
        current = self._sink.state.vendors.get(vendor)
        if (
            current is not None
            and current.read_at is not None
            and (now - current.read_at) <= self._interval
        ):
            return
        task = asyncio.create_task(self._run_ensure_fresh(vendor, now))
        self._inflight_vendor_reads[vendor] = task
        try:
            await asyncio.shield(task)
        finally:
            if self._inflight_vendor_reads.get(vendor) is task:
                self._inflight_vendor_reads.pop(vendor, None)

    async def _run_ensure_fresh(self, vendor: Vendor, now: datetime) -> None:
        await self._read(vendor, None, now)

    async def _run_refresh_now(self, now: datetime) -> None:
        await asyncio.gather(*(self._read(vendor, None, now) for vendor in Vendor))
        self._last_refresh_at = self._clock.now()

    async def _read(self, vendor: Vendor, cause: EventId | None, now: datetime) -> Event | None:
        """Read ``vendor`` and commit the snapshot; a failed read commits an estimate."""
        if self._reader is None:
            return None
        reading = None
        failure = ""
        try:
            async with asyncio.timeout(READ_TIMEOUT_SECONDS):
                reading = await self._reader.read(vendor)
        except QuotaUnavailable as exc:
            log.info("Not reading %s quota: %s", vendor, exc)
            return None
        except Exception as exc:  # noqa: BLE001 - any failed read falls back to an estimate
            log.warning("Reading %s quota failed: %s", vendor, exc)
            failure = (
                f"The {vendor} quota read failed ({exc}). The numbers are estimates until a "
                f"read succeeds; check that the {vendor} CLI is installed and signed in."
            )
        current = self._sink.state.vendors.get(vendor)
        snapshot = build_snapshot(
            vendor, reading, current, self._configs.global_config.quota, now, failure=failure
        )
        if reading is not None:
            snapshot = snapshot.model_copy(update={"read_at": self._clock.now()})
        if (
            snapshot.estimated
            and current is not None
            and current.estimated
            and current.windows == snapshot.windows
        ):
            return None  # the same estimate again adds nothing to the log
        return await self._commit(typed_draft(snapshot, actor=KernelActor(), causation=cause))

    async def _read_after_task(self, event: Event, vendor: Vendor) -> None:
        await self._read(vendor, event.id, event.ts)

    async def _read_all(self, event: Event, observed: datetime) -> None:
        try:
            for vendor in Vendor:
                if vendor is Vendor.AGY:
                    continue
                await self._read(vendor, event.id, observed)
        finally:
            if self._timers is not None and not self._closed:
                self._timers.arm(QUOTA_READ_TIMER, observed + self._interval)

    async def _pause(self, event: Event, interrupted: TaskInterrupted) -> None:
        state = self._sink.state
        record = state.tasks.get(interrupted.task)
        if record is None or record.vendor is None or record.status is not TaskStatus.PAUSED_QUOTA:
            return
        paused = plan_pause(
            record.vendor,
            state.vendors.get(record.vendor),
            interrupted.until,
            event.ts,
            self._configs.global_config.quota,
            detail=interrupted.detail,
        )
        if paused is not None:
            await self._commit(typed_draft(paused, actor=KernelActor(), causation=event.id))

    async def _resume(self, vendor: Vendor, timer: Event, observed: datetime) -> None:
        current = self._sink.state.vendors.get(vendor)
        if current is None or current.resume_at is None or current.resume_at > observed:
            return  # resumed already, or paused again for longer: this timer is stale
        try:
            refreshed = await self._read(vendor, timer.id, observed)
            decision = decide_resume(
                vendor,
                self._sink.state.vendors.get(vendor),
                self._configs.global_config.quota,
                observed,
            )
            await self._commit(
                typed_draft(
                    decision,
                    actor=KernelActor(),
                    causation=refreshed.id if refreshed is not None else timer.id,
                )
            )
        except InvalidEventError as exc:
            log.debug("Discarding a stale resume of %s: %s", vendor, exc)
        except Exception:
            # Keep the vendor from staying paused with no timer: try again after an interval.
            log.exception("Resuming %s failed. Retrying after the next read interval.", vendor)
            if self._timers is not None and not self._closed:
                self._timers.arm(resume_timer(vendor), observed + self._interval)

    async def _ready_tasks(self, event: Event, vendor: Vendor) -> None:
        current = self._sink.state.vendors.get(vendor)
        if current is not None and current.paused_until is not None:
            return  # paused again since: those tasks wait for the new resume
        waiting = sorted(
            (
                record
                for record in self._sink.state.tasks.values()
                if record.vendor is vendor and record.status is TaskStatus.PAUSED_QUOTA
            ),
            key=lambda record: record.submitted_seq,
        )
        for record in waiting:
            spec = record.spec
            reason = (
                f"Quota restored (额度已恢复): the {vendor} quota was refreshed after its "
                f"reset. The task is ready to run again."
            )
            try:
                await self._commit(
                    typed_draft(
                        TaskReady(task=spec.id, reason=reason),
                        actor=KernelActor(),
                        mission=spec.mission,
                        branch=spec.branch,
                        causation=event.id,
                    )
                )
            except InvalidEventError as exc:
                log.debug("Skipping %s: it left paused_quota meanwhile (%s)", spec.id, exc)

    # ------------------------------------------------------------------ lifecycle

    def pending(self) -> Iterable[asyncio.Task[None]]:
        return [job for job in self._jobs.values() if not job.done()]

    async def close(self) -> None:
        self._closed = True
        jobs = list(self._jobs.values())
        jobs.extend(self._inflight_vendor_reads.values())
        if self._inflight_refresh is not None:
            jobs.append(self._inflight_refresh)
        for job in jobs:
            if not job.cancelling():
                job.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
