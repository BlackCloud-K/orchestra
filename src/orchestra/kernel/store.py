"""Append-only JSONL event log with a single writer (architecture.md 3.1).

Guarantees:

* ``append`` returns only after the event's line has been written and fsync'ed (NFR-01).
* Sequence numbers start at 1 and have no gaps; file order is sequence order.
* A crash can leave at most one incomplete line at the end. ``open`` removes it and reports
  how many bytes it removed (NFR-04). Damage anywhere else is never repaired silently:
  ``open`` raises :class:`CorruptLogError` so a person looks at it.
* Only one ``EventStore`` (in any process) can have a given log open; a lock file enforces it.
* If a write fails, the log is rolled back to its previous size. If even that fails, the store
  refuses all further writes (architecture.md 9: disk write failure).

Snapshots (``snapshot.json``) are a cache of the state at some sequence number. They are
written atomically and carry a format and a state version; a missing, damaged or outdated
snapshot is ignored and the log is replayed from the start, because the log is the truth.
"""

import asyncio
import logging
import os
import sys
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import TracebackType
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from orchestra.kernel.clock import Clock, SystemClock
from orchestra.kernel.ids import UlidFactory
from orchestra.schemas.events import Event, EventDraft

log = logging.getLogger(__name__)

_O_BINARY = os.O_BINARY if sys.platform == "win32" else 0


# ---------------------------------------------------------------------------- errors


class EventStoreError(Exception):
    """Base class for event store failures."""


class CorruptLogError(EventStoreError):
    """The log is damaged somewhere other than an incomplete last line."""

    def __init__(self, path: Path, line_no: int, reason: str) -> None:
        super().__init__(
            f"{path}: line {line_no} is damaged ({reason}). The kernel will not start on a "
            f"damaged log. Back up the file, then inspect that line; do not renumber events."
        )
        self.path = path
        self.line_no = line_no
        self.reason = reason


class StoreLockedError(EventStoreError):
    """Another store instance already has this log open."""


class StoreClosedError(EventStoreError):
    """The store was used after ``close``."""


class StoreFailedError(EventStoreError):
    """A write failed and could not be rolled back; the store accepts no more writes."""


# ---------------------------------------------------------------------------- lock


class _FileLock:
    """Exclusive, non-blocking lock on a side file, released when the process exits."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd: int | None = None

    def acquire(self) -> None:
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | _O_BINARY, 0o600)
        try:
            if sys.platform == "win32":
                import msvcrt  # noqa: PLC0415

                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl  # noqa: PLC0415

                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise StoreLockedError(
                f"{self._path} is held by another Orchestra kernel. Stop that kernel first; "
                f"if none is running, the lock is released automatically when it exits."
            ) from exc
        self._fd = fd

    def release(self) -> None:
        if self._fd is None:
            return
        try:
            if sys.platform == "win32":
                import msvcrt  # noqa: PLC0415

                os.lseek(self._fd, 0, os.SEEK_SET)
                msvcrt.locking(self._fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(self._fd)
            self._fd = None


# ---------------------------------------------------------------------------- store


@dataclass(frozen=True, slots=True)
class OpenReport:
    """What ``EventStore.open`` found."""

    events: int
    last_seq: int
    truncated_bytes: int
    """Bytes of an incomplete last line that were removed (0 if the log was clean)."""


@dataclass(frozen=True, slots=True)
class _ScanResult:
    events: int
    last_seq: int
    good_size: int
    torn_bytes: int


def _scan(path: Path) -> _ScanResult:
    """Validate every line; locate an incomplete tail. Raises CorruptLogError on real damage."""
    events = 0
    last_seq = 0
    offset = 0
    with path.open("rb") as f:
        for line_no, raw in enumerate(f, start=1):
            if not raw.endswith(b"\n"):
                # Iteration only yields a line without "\n" at end of file: a torn write.
                return _ScanResult(events, last_seq, offset, len(raw))
            try:
                event = Event.model_validate_json(raw)
            except ValidationError as exc:
                raise CorruptLogError(
                    path, line_no, f"not a valid event: {exc.errors()[0]['msg']}"
                ) from exc
            if event.seq != last_seq + 1:
                raise CorruptLogError(path, line_no, f"seq {event.seq} follows {last_seq}")
            last_seq = event.seq
            events += 1
            offset += len(raw)
    return _ScanResult(events, last_seq, offset, 0)


_SEQ_PREFIX = b'{"v":1,"seq":'


def _quick_seq(raw: bytes) -> int | None:
    """The seq of a log line read from its fixed prefix, or None if the line looks different.

    Lines are written by ``Event.model_dump_json``, which puts ``v`` and ``seq`` first. Callers
    fall back to a full parse for any line this cannot read, so the shortcut is only a speedup.
    """
    if not raw.startswith(_SEQ_PREFIX):
        return None
    end = raw.find(b",", len(_SEQ_PREFIX))
    digits = raw[len(_SEQ_PREFIX) : end] if end != -1 else b""
    return int(digits) if digits.isdigit() else None


class EventStore:
    """The event log of one project (``.orchestra/events.jsonl``) or the global log."""

    def __init__(
        self,
        path: Path,
        *,
        fd: int,
        lock: _FileLock,
        scan: _ScanResult,
        truncated: int,
        clock: Clock,
        ids: Callable[[], str],
    ) -> None:
        """Use :meth:`open`."""
        self._path = path
        self._fd: int | None = fd
        self._file_lock = lock
        self._clock = clock
        self._ids = ids
        self._last_seq = scan.last_seq
        self._size = scan.good_size
        self._failed = False
        self._write_lock = asyncio.Lock()
        self._report = OpenReport(scan.events, scan.last_seq, truncated)

    @classmethod
    def open(
        cls,
        path: Path,
        *,
        clock: Clock | None = None,
        ids: Callable[[], str] | None = None,
    ) -> Self:
        """Open (creating if needed) the log at ``path``, after locking and checking it."""
        clock = clock or SystemClock()
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = _FileLock(path.with_name(path.name + ".lock"))
        lock.acquire()
        try:
            path.touch(exist_ok=True)
            scan = _scan(path)
            if scan.torn_bytes:
                with path.open("r+b") as f:
                    f.truncate(scan.good_size)
                    f.flush()
                    os.fsync(f.fileno())
                log.warning(
                    "%s: removed an incomplete last line (%d bytes) left by an interrupted write",
                    path,
                    scan.torn_bytes,
                )
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | _O_BINARY)
        except BaseException:
            lock.release()
            raise
        return cls(
            path,
            fd=fd,
            lock=lock,
            scan=scan,
            truncated=scan.torn_bytes,
            clock=clock,
            ids=ids or UlidFactory(clock),
        )

    # ------------------------------------------------------------------ properties

    @property
    def path(self) -> Path:
        return self._path

    @property
    def last_seq(self) -> int:
        """Sequence number of the last committed event (0 for an empty log)."""
        return self._last_seq

    @property
    def report(self) -> OpenReport:
        return self._report

    @property
    def closed(self) -> bool:
        return self._fd is None

    # ------------------------------------------------------------------ writing

    async def append(self, draft: EventDraft) -> Event:
        """Commit one event and return it once it is durable on disk.

        If the calling task is cancelled while the write is in flight, the write still
        finishes (a half-known state is worse than a late one); the event is committed and
        ``CancelledError`` is raised afterwards.
        """
        async with self._write_lock:
            fd = self._writable_fd()
            event = Event.commit(
                draft, seq=self._last_seq + 1, id=self._ids(), ts=self._clock.now()
            )
            data = (event.model_dump_json() + "\n").encode("utf-8")
            write = asyncio.ensure_future(asyncio.to_thread(self._commit, fd, data))
            cancelled: asyncio.CancelledError | None = None
            while not write.done():
                try:
                    await asyncio.shield(write)
                except asyncio.CancelledError as exc:
                    if write.done():
                        break
                    cancelled = exc
            write.result()  # re-raises a write failure
            self._last_seq = event.seq
            self._size += len(data)
            if cancelled is not None:
                raise cancelled
            return event

    def _writable_fd(self) -> int:
        if self._fd is None:
            raise StoreClosedError(f"{self._path}: the event store is closed")
        if self._failed:
            raise StoreFailedError(
                f"{self._path}: an earlier write failed and could not be undone, so no more "
                f"events are accepted. Check disk space and permissions, then restart the kernel."
            )
        return self._fd

    def _commit(self, fd: int, data: bytes) -> None:
        """Runs in a worker thread, under the write lock."""
        try:
            self._write_all(fd, data)
            os.fsync(fd)
        except OSError as exc:
            try:
                os.ftruncate(fd, self._size)
                os.fsync(fd)
            except OSError:
                self._failed = True
                log.exception("%s: rollback after a failed write also failed", self._path)
            raise EventStoreError(f"{self._path}: writing event failed: {exc}") from exc

    def _write_all(self, fd: int, data: bytes) -> None:
        view = memoryview(data)
        while view:
            written = os.write(fd, view)
            view = view[written:]

    # ------------------------------------------------------------------ reading

    def iter_events(self, after_seq: int = 0) -> Iterator[Event]:
        """Committed events with ``seq > after_seq``, in order.

        Safe to use while appends continue: it stops at the log size known when called.
        """
        if self._fd is None:
            raise StoreClosedError(f"{self._path}: the event store is closed")
        limit = self._size
        offset = 0
        with self._path.open("rb") as f:
            for raw in f:
                offset += len(raw)
                if offset > limit:
                    return
                # The whole log was validated by ``open`` and every append since; a line that
                # is not after the cursor only needs its seq, not a full parse.
                seq = _quick_seq(raw)
                if seq is not None and seq <= after_seq:
                    continue
                event = Event.model_validate_json(raw)
                if event.seq > after_seq:
                    yield event

    # ------------------------------------------------------------------ lifecycle

    async def close(self) -> None:
        """Wait for an in-flight append, then release the file and the lock. Idempotent."""
        async with self._write_lock:
            self.close_sync()

    def close_sync(self) -> None:
        """Release the file and the lock without waiting. Idempotent.

        Only for when no append can be in flight, e.g. when giving up right after ``open``.
        """
        if self._fd is None:
            return
        try:
            os.close(self._fd)
        finally:
            self._fd = None
            self._file_lock.release()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()


# ---------------------------------------------------------------------------- snapshots

SNAPSHOT_FORMAT = 1
"""Shape of the snapshot file wrapper. The state inside has its own version."""


class _SnapshotFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    format: int
    state_version: int
    seq: Annotated[int, Field(ge=0)]
    state: dict[str, JsonValue]


@dataclass(frozen=True, slots=True)
class SnapshotPolicy:
    """When to write a snapshot: every ``every_events`` events or every ``every`` (3.1).

    Writing a snapshot is I/O, so it may read the injected clock; the state never does.
    """

    every_events: int = 1000
    every: timedelta = timedelta(minutes=10)

    def due(self, *, events_since: int, last_written: datetime | None, now: datetime) -> bool:
        if events_since <= 0:
            return False
        if events_since >= self.every_events or last_written is None:
            return True
        return now - last_written >= self.every


def write_snapshot(path: Path, *, seq: int, state: BaseModel, state_version: int) -> None:
    """Atomically replace ``path`` with ``state`` as of event ``seq``.

    The data goes to a temporary file in the same directory, is fsync'ed, and then renamed
    over the old snapshot, so a crash leaves either the old snapshot or the new one.
    """
    body = (
        f'{{"format":{SNAPSHOT_FORMAT},"state_version":{state_version},"seq":{seq},'
        f'"state":{state.model_dump_json()}}}\n'
    ).encode()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("wb") as f:
        f.write(body)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def read_snapshot[M: BaseModel](
    path: Path, model: type[M], *, state_version: int
) -> tuple[M, int] | None:
    """The state and sequence number stored in ``path``, or ``None`` if there is no usable
    snapshot (missing, damaged, or written by another format or state version)."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    try:
        snap = _SnapshotFile.model_validate_json(raw)
        if snap.format != SNAPSHOT_FORMAT or snap.state_version != state_version:
            log.warning(
                "%s: snapshot format %d / state version %d does not match %d / %d; "
                "ignoring it and replaying the log",
                path,
                snap.format,
                snap.state_version,
                SNAPSHOT_FORMAT,
                state_version,
            )
            return None
        return model.model_validate(snap.state), snap.seq
    except ValidationError as exc:
        log.warning("%s: snapshot is damaged (%s); ignoring it and replaying the log", path, exc)
        return None


@dataclass(frozen=True, slots=True)
class Restored[S]:
    """Result of :func:`restore`."""

    state: S
    seq: int
    """Sequence number of the last event reflected in ``state``."""
    from_snapshot: bool
    replayed: int
    """How many events were applied on top of the snapshot (or of the initial state)."""


def restore[S: BaseModel](
    store: EventStore,
    snapshot_path: Path,
    *,
    model: type[S],
    state_version: int,
    initial: S,
    reduce: Callable[[S, Event], S],
) -> Restored[S]:
    """Rebuild the state: the snapshot if usable, plus every event after it (3.1, 5.7).

    The result is the same as replaying the whole log from ``initial``.
    """
    found = read_snapshot(snapshot_path, model, state_version=state_version)
    if found is not None and found[1] > store.last_seq:
        log.warning(
            "%s: snapshot is at event %d but the log ends at %d; ignoring the snapshot",
            snapshot_path,
            found[1],
            store.last_seq,
        )
        found = None
    state, seq = found if found is not None else (initial, 0)
    replayed = 0
    for event in store.iter_events(after_seq=seq):
        state = reduce(state, event)
        seq = event.seq
        replayed += 1
    return Restored(state=state, seq=seq, from_snapshot=found is not None, replayed=replayed)
