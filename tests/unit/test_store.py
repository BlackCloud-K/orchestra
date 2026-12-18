import asyncio
import json
import os
from datetime import timedelta
from pathlib import Path

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.store import (
    CorruptLogError,
    EventStore,
    EventStoreError,
    StoreClosedError,
    StoreFailedError,
    StoreLockedError,
)

from support import make_draft


async def reopen(path: Path, clock: ManualClock) -> list[int]:
    s = EventStore.open(path, clock=clock)
    try:
        return [e.payload["n"] for e in s.iter_events()]  # type: ignore[misc]
    finally:
        await s.close()


# ------------------------------------------------------------------ basics


async def test_new_log_is_empty(store: EventStore, log_path: Path) -> None:
    assert store.last_seq == 0
    assert list(store.iter_events()) == []
    assert log_path.exists()
    assert store.report.events == 0


async def test_append_assigns_consecutive_seq_ids_and_clock_time(
    store: EventStore, clock: ManualClock
) -> None:
    first = await store.append(make_draft(1))
    clock.advance(timedelta(seconds=5))
    second = await store.append(make_draft(2))
    assert (first.seq, second.seq) == (1, 2)
    assert first.id < second.id
    assert second.ts - first.ts == timedelta(seconds=5)
    assert store.last_seq == 2


async def test_events_survive_reopen(log_path: Path, clock: ManualClock) -> None:
    async with EventStore.open(log_path, clock=clock) as s:
        written = [await s.append(make_draft(i)) for i in range(5)]
    async with EventStore.open(log_path, clock=clock) as s:
        assert list(s.iter_events()) == written
        assert s.last_seq == 5
        assert s.report.events == 5
        assert s.report.truncated_bytes == 0
        assert (await s.append(make_draft(5))).seq == 6


async def test_iter_events_after_seq(store: EventStore) -> None:
    for i in range(5):
        await store.append(make_draft(i))
    assert [e.seq for e in store.iter_events(after_seq=3)] == [4, 5]
    assert list(store.iter_events(after_seq=5)) == []


async def test_lines_are_utf8_json_with_lf(store: EventStore, log_path: Path) -> None:
    await store.append(make_draft(0).model_copy(update={"payload": {"text": "中文 ✓"}}))
    raw = log_path.read_bytes()
    assert raw.endswith(b"\n")
    assert b"\r\n" not in raw
    assert json.loads(raw.decode("utf-8"))["payload"]["text"] == "中文 ✓"


async def test_concurrent_appends_get_unique_contiguous_seqs(store: EventStore) -> None:
    events = await asyncio.gather(*(store.append(make_draft(i)) for i in range(50)))
    assert sorted(e.seq for e in events) == list(range(1, 51))
    assert [e.seq for e in store.iter_events()] == list(range(1, 51))


# ------------------------------------------------------------------ recovery (NFR-04)


async def test_torn_tail_is_removed_and_reported(log_path: Path, clock: ManualClock) -> None:
    async with EventStore.open(log_path, clock=clock) as s:
        for i in range(3):
            await s.append(make_draft(i))
    good = log_path.read_bytes()
    log_path.write_bytes(good + b'{"v":1,"seq":4,"id":"01J')
    async with EventStore.open(log_path, clock=clock) as s:
        assert s.report.truncated_bytes == len(b'{"v":1,"seq":4,"id":"01J')
        assert s.last_seq == 3
        assert log_path.read_bytes() == good
        assert (await s.append(make_draft(3))).seq == 4
    assert await reopen(log_path, clock) == [0, 1, 2, 3]


async def test_nul_filled_tail_is_treated_as_torn(log_path: Path, clock: ManualClock) -> None:
    async with EventStore.open(log_path, clock=clock) as s:
        await s.append(make_draft(0))
    good = log_path.read_bytes()
    log_path.write_bytes(good + b"\x00" * 512)
    async with EventStore.open(log_path, clock=clock) as s:
        assert s.report.truncated_bytes == 512
    assert log_path.read_bytes() == good


async def test_damaged_middle_line_refuses_to_open(log_path: Path, clock: ManualClock) -> None:
    async with EventStore.open(log_path, clock=clock) as s:
        for i in range(3):
            await s.append(make_draft(i))
    lines = log_path.read_bytes().splitlines(keepends=True)
    lines[1] = b"garbage\n"
    log_path.write_bytes(b"".join(lines))
    with pytest.raises(CorruptLogError) as info:
        EventStore.open(log_path, clock=clock)
    assert info.value.line_no == 2
    assert "do not renumber" in str(info.value)


async def test_complete_but_invalid_last_line_is_corruption_not_torn(
    log_path: Path, clock: ManualClock
) -> None:
    log_path.parent.mkdir(parents=True)
    log_path.write_bytes(b"{}\n")
    with pytest.raises(CorruptLogError):
        EventStore.open(log_path, clock=clock)


async def test_sequence_gap_refuses_to_open(log_path: Path, clock: ManualClock) -> None:
    async with EventStore.open(log_path, clock=clock) as s:
        for i in range(3):
            await s.append(make_draft(i))
    lines = log_path.read_bytes().splitlines(keepends=True)
    log_path.write_bytes(lines[0] + lines[2])
    with pytest.raises(CorruptLogError, match="seq 3 follows 1"):
        EventStore.open(log_path, clock=clock)


async def test_failed_open_releases_the_lock(log_path: Path, clock: ManualClock) -> None:
    log_path.parent.mkdir(parents=True)
    log_path.write_bytes(b"garbage\n")
    with pytest.raises(CorruptLogError):
        EventStore.open(log_path, clock=clock)
    log_path.write_bytes(b"")
    async with EventStore.open(log_path, clock=clock):
        pass


# ------------------------------------------------------------------ single writer


async def test_second_open_is_refused_until_first_closes(
    store: EventStore, log_path: Path, clock: ManualClock
) -> None:
    with pytest.raises(StoreLockedError, match="another Orchestra kernel"):
        EventStore.open(log_path, clock=clock)
    await store.close()
    async with EventStore.open(log_path, clock=clock):
        pass


async def test_use_after_close_is_refused(store: EventStore) -> None:
    await store.close()
    await store.close()  # idempotent
    assert store.closed
    with pytest.raises(StoreClosedError):
        await store.append(make_draft())
    with pytest.raises(StoreClosedError):
        list(store.iter_events())


# ------------------------------------------------------------------ write failures


async def test_failed_write_is_rolled_back(
    store: EventStore, log_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    await store.append(make_draft(0))
    before = log_path.read_bytes()

    def half_then_fail(fd: int, data: bytes) -> None:
        os.write(fd, data[: len(data) // 2])
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "_write_all", half_then_fail)
    with pytest.raises(EventStoreError, match="No space left"):
        await store.append(make_draft(1))
    assert log_path.read_bytes() == before
    assert store.last_seq == 1

    monkeypatch.undo()
    assert (await store.append(make_draft(1))).seq == 2


async def test_failed_rollback_stops_all_writes(
    store: EventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(fd: int, data: bytes) -> None:
        raise OSError(5, "I/O error")

    def fail_truncate(fd: int, size: int) -> None:
        raise OSError(5, "I/O error")

    monkeypatch.setattr(store, "_write_all", fail)
    monkeypatch.setattr("orchestra.kernel.store.os.ftruncate", fail_truncate)
    with pytest.raises(EventStoreError):
        await store.append(make_draft())
    monkeypatch.undo()
    with pytest.raises(StoreFailedError, match="restart the kernel"):
        await store.append(make_draft())


async def test_cancelled_append_still_commits(
    store: EventStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    loop = asyncio.get_running_loop()
    real_write = store._write_all  # pyright: ignore[reportPrivateUsage]

    def slow_write(fd: int, data: bytes) -> None:
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result()
        real_write(fd, data)

    monkeypatch.setattr(store, "_write_all", slow_write)
    task = asyncio.create_task(store.append(make_draft(7)))
    await started.wait()
    task.cancel()
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert store.last_seq == 1
    assert [e.payload["n"] for e in store.iter_events()] == [7]
    assert (await store.append(make_draft(8))).seq == 2
