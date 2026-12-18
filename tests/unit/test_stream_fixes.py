"""Event stream and log reading fixes from the M4 review (T-039): items 1, 13."""

import asyncio
from datetime import timedelta
from pathlib import Path

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.store import EventStore
from orchestra.kernel.stream import EventBroadcaster
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor
from orchestra.schemas.payloads import ChatMember, ChatProgress, typed_draft

from support import make_draft, poll_until


def _ids(frames: list[bytes]) -> list[int]:
    return [int(f.split(b"\n", 1)[0].removeprefix(b"id: ")) for f in frames if f.startswith(b"id:")]


async def _emit(kernel: Kernel, i: int) -> None:
    draft = typed_draft(
        ChatProgress(round=0, author=ChatMember.CLAUDE, text=f"p{i}"),
        actor=BrainActor(vendor=Vendor.CLAUDE, session="s"),
    )
    await kernel.emit(draft)


async def test_a_client_cut_off_for_falling_behind_resumes_without_a_gap(
    tmp_path: Path, clock: ManualClock
) -> None:
    kernel = Kernel.open(tmp_path, clock=clock)
    hub = EventBroadcaster(queue_size=3)
    kernel.subscribe(hub.on_event)
    try:
        stream = hub.frames(kernel, 0, ping_seconds=60)
        first = asyncio.create_task(anext(stream))
        await poll_until(lambda: hub.subscribers == 1)
        await asyncio.sleep(0.2)  # the (empty) backlog read is done; now waiting for live events
        await _emit(kernel, 1)
        got = [await first]  # the client now stops reading (slow / suspended page)
        for i in range(2, 6):  # 2,3,4 fill the queue, 5 overflows it
            await _emit(kernel, i)
        async for frame in stream:  # the client catches up and sees the end of the stream
            got.append(frame)
        received = _ids(got)
        # it reconnects with Last-Event-ID = received[-1]; everything before must have arrived
        assert received == list(range(1, received[-1] + 1)), received
        # and the reconnect delivers the rest
        stream = hub.frames(kernel, received[-1], ping_seconds=60)
        resumed = [await asyncio.wait_for(anext(stream), 5) for _ in range(5 - received[-1])]
        await stream.aclose()
        assert _ids(resumed) == list(range(received[-1] + 1, 6))
    finally:
        await kernel.close()


async def test_close_ends_every_open_stream_and_later_ones(
    tmp_path: Path, clock: ManualClock
) -> None:
    kernel = Kernel.open(tmp_path, clock=clock)
    hub = EventBroadcaster()
    kernel.subscribe(hub.on_event)
    try:
        stream = hub.frames(kernel, 0, ping_seconds=60)
        waiting = asyncio.create_task(anext(stream))
        await poll_until(lambda: hub.subscribers == 1)
        await asyncio.sleep(0.2)
        hub.close()
        assert hub.subscribers == 0
        try:
            await asyncio.wait_for(waiting, 5)
        except StopAsyncIteration:
            pass
        else:
            raise AssertionError("the stream should have ended")
        late = [f async for f in hub.frames(kernel, 0, ping_seconds=60)]
        assert late == []
    finally:
        await kernel.close()


async def test_iter_events_does_not_parse_lines_before_the_cursor(
    tmp_path: Path, clock: ManualClock
) -> None:
    """Item 13: a line at or before ``after`` is skipped by its seq, never parsed."""
    path = tmp_path / "events.jsonl"
    store = EventStore.open(path, clock=clock)
    try:
        for n in range(1, 6):
            clock.advance(timedelta(seconds=1))
            await store.append(make_draft(n))
        data = path.read_bytes().split(b"\n")
        # Break the body of line 2 (same length, seq prefix intact): a full parse would raise.
        assert data[1].startswith(b'{"v":1,"seq":2,')
        damaged = data[1].replace(b'"type"', b'"tyyy"', 1)
        assert len(damaged) == len(data[1])
        data[1] = damaged
        path.write_bytes(b"\n".join(data))
        assert [e.seq for e in store.iter_events(after_seq=3)] == [4, 5]
        assert [e.seq for e in store.iter_events(after_seq=5)] == []
    finally:
        await store.close()


async def test_iter_events_still_yields_everything_after_the_cursor(
    tmp_path: Path, clock: ManualClock
) -> None:
    store = EventStore.open(tmp_path / "events.jsonl", clock=clock)
    try:
        for n in range(1, 8):
            await store.append(make_draft(n))
        assert [e.seq for e in store.iter_events()] == list(range(1, 8))
        assert [e.seq for e in store.iter_events(after_seq=4)] == [5, 6, 7]
    finally:
        await store.close()
