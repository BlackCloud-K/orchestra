"""Translate deadline observations into committed timer.fired events (ADR-08)."""

import asyncio
from datetime import datetime

from orchestra.kernel.clock import Clock
from orchestra.kernel.ports import EventSink
from orchestra.schemas.events import Event, EventDraft, EventType, KernelActor

UNATTENDED_END_TIMER = "unattended-end:"


def unattended_end_timer(approval: str) -> str:
    """Name of the timer that ends the unattended run of plan ``approval`` (T-054a)."""
    return f"{UNATTENDED_END_TIMER}{approval}"


class Timers:
    """One-shot deadlines. Drive explicitly with fire_due or run as a background task."""

    def __init__(self, sink: EventSink, *, clock: Clock) -> None:
        self._sink = sink
        self._clock = clock
        self._pending: dict[str, datetime] = {}
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._stopped = False

    def arm(self, name: str, deadline: datetime) -> None:
        """Set or replace a named deadline on the kernel's event loop."""
        if not name.strip() or deadline.utcoffset() is None:
            raise ValueError("Invalid timer. Supply a name and a timezone-aware deadline.")
        self._pending[name] = deadline
        self._wake.set()

    def cancel(self, name: str) -> None:
        """Cancel a deadline whose event has not started committing."""
        self._pending.pop(name, None)
        self._wake.set()

    async def fire_due(self) -> tuple[Event, ...]:
        """Commit due events in deadline and name order using one clock observation."""
        async with self._lock:
            observed = self._clock.now()
            fired: list[Event] = []
            for name, due in sorted(self._pending.items(), key=lambda item: (item[1], item[0])):
                if self._stopped or due > observed:
                    break
                if self._pending.get(name) != due:
                    continue
                fired.append(
                    await self._sink.emit(
                        EventDraft(
                            type=EventType.TIMER_FIRED,
                            actor=KernelActor(),
                            payload={
                                "name": name,
                                "deadline": due.isoformat(),
                                "observed_at": observed.isoformat(),
                            },
                        )
                    )
                )
                if self._pending.get(name) == due:
                    del self._pending[name]
            return tuple(fired)

    def stop(self) -> None:
        """Wake the timer loop and let a commit in progress finish before it exits."""
        self._stopped = True
        self._wake.set()

    async def run(self) -> None:
        """Wait for new or due deadlines until stopped."""
        while not self._stopped:
            self._wake.clear()
            await self.fire_due()
            if self._stopped:
                return
            deadline = min(self._pending.values(), default=None)
            delay = (
                None if deadline is None else max(0, (deadline - self._clock.now()).total_seconds())
            )
            try:
                await asyncio.wait_for(self._wake.wait(), delay)
            except TimeoutError:
                continue
