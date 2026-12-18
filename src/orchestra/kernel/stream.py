"""Server-sent event stream of the kernel log (architecture.md 3.17, CON-09).

A client first receives every stored event after its cursor, then each new one as it is
committed. The client subscribes *before* it reads the backlog and drops events it already sent
by sequence number, so nothing is lost or repeated at the boundary. Each client has a bounded
queue: one that cannot keep up is cut off and reconnects with ``Last-Event-ID``.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator

from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.payloads import DEFAULT_THREAD_ID

log = logging.getLogger(__name__)

DEFAULT_PING_SECONDS = 15.0
DEFAULT_QUEUE_SIZE = 1000
BACKLOG_CHUNK = 500


class _Subscriber:
    def __init__(self, size: int) -> None:
        self.queue: asyncio.Queue[Event | None] = asyncio.Queue(maxsize=size)
        self.overflowed = False


def _end(sub: _Subscriber) -> None:
    """Discard the queued events of ``sub`` and leave only the end marker."""
    while True:
        try:
            sub.queue.get_nowait()
        except asyncio.QueueEmpty:
            break
    sub.queue.put_nowait(None)


_THREADED_EVENTS = frozenset(
    {EventType.CHAT_MESSAGE, EventType.CHAT_PROGRESS, EventType.CHAT_REVEALED}
)


def _matches_thread(event: Event, thread: str | None) -> bool:
    if thread is None or event.type not in _THREADED_EVENTS:
        return True
    event_thread = event.payload.get("thread") or DEFAULT_THREAD_ID
    return event_thread == thread


class EventBroadcaster:
    """Fans committed events out to the open streams. Register :meth:`on_event` on the kernel."""

    def __init__(self, queue_size: int = DEFAULT_QUEUE_SIZE) -> None:
        self._queue_size = queue_size
        self._subscribers: set[_Subscriber] = set()
        self._closed = False

    @property
    def subscribers(self) -> int:
        return len(self._subscribers)

    def _add(self) -> _Subscriber:
        sub = _Subscriber(self._queue_size)
        if self._closed:
            _end(sub)
        else:
            self._subscribers.add(sub)
        return sub

    def _remove(self, sub: _Subscriber) -> None:
        self._subscribers.discard(sub)

    async def on_event(self, event: Event, _state: KernelState) -> None:
        """Kernel listener; never blocks on a slow client."""
        for sub in tuple(self._subscribers):
            try:
                sub.queue.put_nowait(event)
            except asyncio.QueueFull:
                sub.overflowed = True
                self._subscribers.discard(sub)
                # Drop everything still queued, then mark the end. Keeping any queued event would
                # leave a gap: the client resumes from the last seq it *receives*, so what it
                # receives must be a gap-free prefix of the log.
                _end(sub)

    def close(self) -> None:
        """End every open stream (kernel shutdown); streams opened later end at once."""
        self._closed = True
        for sub in tuple(self._subscribers):
            self._subscribers.discard(sub)
            _end(sub)

    async def frames(
        self,
        kernel: Kernel,
        after: int,
        ping_seconds: float = DEFAULT_PING_SECONDS,
        *,
        thread: str | None = None,
    ) -> AsyncGenerator[bytes]:
        """SSE frames for one client: backlog after ``after``, then live events, then pings."""
        sub = self._add()
        last = after
        try:
            while True:
                chunk = await asyncio.to_thread(_read, kernel, last)
                if not chunk:
                    break
                for event in chunk:
                    last = event.seq
                    if _matches_thread(event, thread):
                        yield frame(event)
            while True:
                try:
                    event = await asyncio.wait_for(sub.queue.get(), ping_seconds)
                except TimeoutError:
                    yield b": ping\n\n"
                    continue
                if event is None:
                    return
                if event.seq <= last:
                    continue
                last = event.seq
                if _matches_thread(event, thread):
                    yield frame(event)
        finally:
            self._remove(sub)
            if sub.overflowed:
                log.warning("an event stream client fell behind and was cut off at seq %d", last)


def _read(kernel: Kernel, after: int) -> list[Event]:
    return list(kernel.events(after, BACKLOG_CHUNK))


def frame(event: Event) -> bytes:
    """One SSE frame; ``data`` is the same JSON envelope ``GET /events`` returns."""
    text = f"id: {event.seq}\nevent: {event.type.value}\ndata: {event.model_dump_json()}\n\n"
    return text.encode("utf-8")


def resume_cursor(after: int, last_event_id: str | None) -> int:
    """``Last-Event-ID`` wins over ``after`` when it is a valid sequence number."""
    if last_event_id is not None:
        text = last_event_id.strip()
        if text.isascii() and text.isdigit():
            return int(text)
    return after
