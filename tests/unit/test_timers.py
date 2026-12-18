import asyncio
from datetime import datetime, timedelta

import pytest

from effects_support import MemoryKernel
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.timers import Timers
from orchestra.schemas.events import EventType, KernelActor


async def test_timers_emit_once_in_deadline_order_without_sleep(clock: ManualClock) -> None:
    kernel = MemoryKernel(clock)
    timers = Timers(kernel, clock=clock)
    at = clock.now() + timedelta(minutes=1)
    timers.arm("b", at)
    timers.arm("a", at)
    timers.arm("c", at + timedelta(minutes=1))
    timers.arm("cancelled", at)
    timers.cancel("cancelled")
    assert await timers.fire_due() == ()
    clock.advance(timedelta(minutes=1))
    batches = await asyncio.gather(timers.fire_due(), timers.fire_due())
    assert len(batches[0]) == 2 and batches[1] == ()
    assert [event.payload["name"] for event in kernel.events] == ["a", "b"]
    for event in kernel.events:
        assert event.type is EventType.TIMER_FIRED
        assert event.actor == KernelActor()
        assert event.payload["deadline"] == at.isoformat()
        assert event.payload["observed_at"] == clock.now().isoformat()
    clock.advance(timedelta(minutes=1))
    (late,) = await timers.fire_due()
    assert late.payload["name"] == "c"


async def test_timer_runner_wakes_for_a_new_due_deadline(clock: ManualClock) -> None:
    kernel = MemoryKernel(clock)
    timers = Timers(kernel, clock=clock)
    with pytest.raises(ValueError, match="timezone-aware"):
        timers.arm("bad", datetime(2026, 1, 1))  # noqa: DTZ001 - test the invalid input
    runner = asyncio.create_task(timers.run())
    try:
        timers.arm("now", clock.now())
        await kernel.until(lambda state: state.seq == 1)
        assert kernel.events[0].payload["name"] == "now"
    finally:
        runner.cancel()
        with pytest.raises(asyncio.CancelledError):
            await runner
