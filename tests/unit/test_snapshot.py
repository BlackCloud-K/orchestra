"""Snapshots (WP1.3, architecture.md 3.1): a cache of the state that is never trusted blindly."""

import json
import logging
from datetime import timedelta
from pathlib import Path

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.reducers import (
    STATE_VERSION,
    KernelState,
    initial_state,
    reduce,
    replay,
)
from orchestra.kernel.store import (
    SNAPSHOT_FORMAT,
    EventStore,
    Restored,
    SnapshotPolicy,
    read_snapshot,
    restore,
    write_snapshot,
)

from support import as_draft, sample_run


@pytest.fixture
def snap_path(tmp_path: Path) -> Path:
    return tmp_path / ".orchestra" / "snapshot.json"


def _restore(store: EventStore, path: Path) -> Restored[KernelState]:
    return restore(
        store,
        path,
        model=KernelState,
        state_version=STATE_VERSION,
        initial=initial_state(),
        reduce=reduce,
    )


async def _fill(store: EventStore) -> KernelState:
    run = sample_run()
    for event in run.events:
        await store.append(as_draft(event))
    return run.state


def test_write_then_read_round_trips(snap_path: Path) -> None:
    state = sample_run().state
    write_snapshot(snap_path, seq=state.seq, state=state, state_version=STATE_VERSION)
    found = read_snapshot(snap_path, KernelState, state_version=STATE_VERSION)
    assert found == (state, state.seq)
    data = json.loads(snap_path.read_text(encoding="utf-8"))
    assert (data["format"], data["state_version"], data["seq"]) == (
        SNAPSHOT_FORMAT,
        STATE_VERSION,
        state.seq,
    )
    assert not snap_path.with_name("snapshot.json.tmp").exists()


def test_rewriting_replaces_the_old_snapshot(snap_path: Path) -> None:
    write_snapshot(snap_path, seq=0, state=initial_state(), state_version=STATE_VERSION)
    state = sample_run().state
    write_snapshot(snap_path, seq=state.seq, state=state, state_version=STATE_VERSION)
    assert read_snapshot(snap_path, KernelState, state_version=STATE_VERSION) == (
        state,
        state.seq,
    )


def test_missing_snapshot_reads_as_none(snap_path: Path) -> None:
    assert read_snapshot(snap_path, KernelState, state_version=STATE_VERSION) is None


@pytest.mark.parametrize(
    "content",
    [
        b"\x00\xff garbage",
        b'{"format": 1, "state_version": 1, "seq": 3',  # torn write
        b'{"format": 1, "state_version": 1, "seq": 3, "state": {"tasks": 5}}',
        b'{"format": 1, "state_version": 1, "seq": -1, "state": {}}',
        b"[]",
    ],
)
def test_damaged_snapshot_is_ignored(
    snap_path: Path, content: bytes, caplog: pytest.LogCaptureFixture
) -> None:
    snap_path.parent.mkdir(parents=True)
    snap_path.write_bytes(content)
    with caplog.at_level(logging.WARNING):
        assert read_snapshot(snap_path, KernelState, state_version=STATE_VERSION) is None
    assert "damaged" in caplog.text


@pytest.mark.parametrize(("fmt", "version"), [(SNAPSHOT_FORMAT + 1, 1), (SNAPSHOT_FORMAT, 99)])
def test_other_versions_are_ignored(
    snap_path: Path, fmt: int, version: int, caplog: pytest.LogCaptureFixture
) -> None:
    snap_path.parent.mkdir(parents=True)
    body: dict[str, object] = {"format": fmt, "state_version": version, "seq": 0, "state": {}}
    snap_path.write_text(json.dumps(body), encoding="utf-8")
    with caplog.at_level(logging.WARNING):
        assert read_snapshot(snap_path, KernelState, state_version=1) is None
    assert "does not match" in caplog.text


async def test_restore_without_snapshot_replays_everything(
    store: EventStore, snap_path: Path
) -> None:
    expected = await _fill(store)
    restored = _restore(store, snap_path)
    assert restored == Restored(
        state=expected, seq=expected.seq, from_snapshot=False, replayed=expected.seq
    )


@pytest.mark.parametrize("cut", [0, 1, 7, -1])
async def test_snapshot_plus_tail_equals_full_replay(
    store: EventStore, snap_path: Path, cut: int
) -> None:
    expected = await _fill(store)
    events = list(store.iter_events())
    cut = len(events) if cut == -1 else cut
    partial = replay(events[:cut])
    write_snapshot(snap_path, seq=cut, state=partial, state_version=STATE_VERSION)

    restored = _restore(store, snap_path)
    assert restored.from_snapshot
    assert restored.replayed == len(events) - cut
    assert restored.state == expected
    assert restored.state.model_dump_json() == expected.model_dump_json()


async def test_corrupt_snapshot_falls_back_to_full_replay(
    store: EventStore, snap_path: Path
) -> None:
    expected = await _fill(store)
    snap_path.write_bytes(b"{not json")
    restored = _restore(store, snap_path)
    assert (restored.state, restored.from_snapshot) == (expected, False)


async def test_version_mismatch_falls_back_to_full_replay(
    store: EventStore, snap_path: Path
) -> None:
    expected = await _fill(store)
    write_snapshot(snap_path, seq=3, state=initial_state(), state_version=STATE_VERSION + 1)
    restored = _restore(store, snap_path)
    assert (restored.state, restored.from_snapshot) == (expected, False)


async def test_snapshot_ahead_of_the_log_is_ignored(
    store: EventStore, snap_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    expected = await _fill(store)
    write_snapshot(snap_path, seq=10_000, state=initial_state(), state_version=STATE_VERSION)
    with caplog.at_level(logging.WARNING):
        restored = _restore(store, snap_path)
    assert (restored.state, restored.from_snapshot) == (expected, False)
    assert "ignoring the snapshot" in caplog.text


async def test_deleting_the_snapshot_changes_nothing(store: EventStore, snap_path: Path) -> None:
    expected = await _fill(store)
    write_snapshot(snap_path, seq=expected.seq, state=expected, state_version=STATE_VERSION)
    snap_path.unlink()
    assert _restore(store, snap_path).state == expected


def test_policy_counts_events_and_time() -> None:
    clock = ManualClock()
    policy = SnapshotPolicy(every_events=3, every=timedelta(minutes=10))
    start = clock.now()
    assert not policy.due(events_since=0, last_written=None, now=clock.now())
    assert policy.due(events_since=1, last_written=None, now=clock.now())
    assert not policy.due(events_since=2, last_written=start, now=clock.now())
    assert policy.due(events_since=3, last_written=start, now=clock.now())
    clock.advance(timedelta(minutes=10))
    assert policy.due(events_since=1, last_written=start, now=clock.now())
    assert SnapshotPolicy().every_events == 1000
