"""Seams between the kernel core and the components that react to events.

The kernel core (event store + reducer + command layer) implements these protocols; the
scheduler, the timers and the effect handlers depend only on them, so each side can be built
and tested on its own (architecture.md 3.3-3.5).
"""

from collections.abc import Awaitable, Callable
from typing import Protocol

from orchestra.kernel.reducers import KernelState
from orchestra.schemas.events import Event, EventDraft

EventListener = Callable[[Event, KernelState], Awaitable[None]]
"""Called once per committed event, in sequence order, with the state after that event.

The kernel awaits each listener before delivering the next event, so a listener must return
quickly: anything slow (a git command, a CLI turn, a check run) goes into its own task, whose
results come back through :meth:`EventSink.emit`.
"""


class EventSink(Protocol):
    """Writes events on behalf of a kernel component (the actor is the draft's own actor)."""

    @property
    def state(self) -> KernelState:
        """The state after the last committed event."""
        ...

    async def emit(self, draft: EventDraft) -> Event:
        """Validate ``draft`` against the current state, commit it and return the event.

        Raises :class:`orchestra.kernel.reducers.InvalidEventError` when the draft cannot be
        applied; then no state change happened (the kernel may record a ``command.rejected``).
        """
        ...


class EventSource(Protocol):
    """Delivers committed events to listeners."""

    def subscribe(self, listener: EventListener) -> None:
        """Register ``listener`` for every event committed from now on."""
        ...
