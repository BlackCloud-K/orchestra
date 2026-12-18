"""The single writer lets user commands overtake queued kernel events (INT-04)."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import (
    BACKGROUND_PRIORITY,
    USER_PRIORITY,
    Kernel,
    PriorityLock,
    priority_of,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import (
    BrainActor,
    EventDraft,
    EventType,
    KernelActor,
    UserActor,
    WorkerActor,
)
from orchestra.schemas.payloads import MissionAbandoned, MissionCreated, typed_draft

from support import mission_spec


def test_commands_rank_before_kernel_and_worker_events() -> None:
    assert priority_of(UserActor(entry="cli")) == USER_PRIORITY
    assert priority_of(BrainActor(vendor=Vendor.CLAUDE, session="s")) == USER_PRIORITY
    assert priority_of(KernelActor()) == BACKGROUND_PRIORITY
    assert priority_of(WorkerActor(task="T-0001")) == BACKGROUND_PRIORITY
    assert USER_PRIORITY < BACKGROUND_PRIORITY


async def test_waiters_are_served_by_priority_then_arrival() -> None:
    lock = PriorityLock()
    await lock.acquire(BACKGROUND_PRIORITY)
    served: list[str] = []

    async def take(name: str, priority: int) -> None:
        await lock.acquire(priority)
        served.append(name)
        lock.release()

    tasks = [
        asyncio.create_task(take("kernel-1", BACKGROUND_PRIORITY)),
        asyncio.create_task(take("kernel-2", BACKGROUND_PRIORITY)),
        asyncio.create_task(take("user-1", USER_PRIORITY)),
        asyncio.create_task(take("user-2", USER_PRIORITY)),
    ]
    await asyncio.sleep(0)
    assert lock.waiting == 4
    lock.release()
    await asyncio.gather(*tasks)
    assert served == ["user-1", "user-2", "kernel-1", "kernel-2"]
    assert lock.waiting == 0
    await lock.acquire(USER_PRIORITY)  # free again after everyone is done
    lock.release()


async def test_a_cancelled_waiter_leaves_the_queue_and_does_not_block_the_rest() -> None:
    lock = PriorityLock()
    await lock.acquire(USER_PRIORITY)
    gone = asyncio.create_task(lock.acquire(BACKGROUND_PRIORITY))
    stays = asyncio.create_task(lock.acquire(BACKGROUND_PRIORITY))
    await asyncio.sleep(0)
    gone.cancel()
    with pytest.raises(asyncio.CancelledError):
        await gone
    assert lock.waiting == 1
    lock.release()
    await asyncio.wait_for(stays, 1)
    lock.release()


async def test_a_waiter_cancelled_after_it_was_handed_the_lock_passes_it_on() -> None:
    lock = PriorityLock()
    await lock.acquire(USER_PRIORITY)
    first = asyncio.create_task(lock.acquire(BACKGROUND_PRIORITY))
    second = asyncio.create_task(lock.acquire(BACKGROUND_PRIORITY))
    await asyncio.sleep(0)
    lock.release()  # ownership moves to `first`...
    first.cancel()  # ...which is cancelled before it ran
    with pytest.raises(asyncio.CancelledError):
        await first
    await asyncio.wait_for(second, 1)  # so `second` still gets its turn
    lock.release()


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


async def test_a_user_command_is_written_before_queued_kernel_events(kernel: Kernel) -> None:
    await kernel.emit(
        typed_draft(
            MissionCreated(spec=mission_spec()), actor=UserActor(entry="cli"), mission="M-0001"
        )
    )
    kernel_draft = EventDraft(
        type=EventType.TIMER_FIRED, actor=KernelActor(), payload={"timer": "tick"}
    )
    user_draft = typed_draft(
        MissionAbandoned(reason="direction dropped"), actor=UserActor(entry="cli"), mission="M-0001"
    )
    # hold the writer so that every emit below has to queue
    await kernel._lock.acquire(BACKGROUND_PRIORITY)  # pyright: ignore[reportPrivateUsage]
    queued = [asyncio.create_task(kernel.emit(kernel_draft)) for _ in range(3)]
    command = asyncio.create_task(kernel.emit(user_draft))
    await asyncio.sleep(0)
    kernel._lock.release()  # pyright: ignore[reportPrivateUsage]
    events = await asyncio.gather(command, *queued)
    order = sorted(events, key=lambda e: e.seq)
    assert order[0].type is EventType.MISSION_ABANDONED
    assert [e.actor.kind for e in order] == ["user", "kernel", "kernel", "kernel"]
