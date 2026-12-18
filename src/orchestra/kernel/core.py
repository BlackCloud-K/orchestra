"""The running kernel: event store + reducer + subscribers (architecture.md 3.1-3.3).

:class:`Kernel` is the only writer of a project's event log. It implements the
:class:`~orchestra.kernel.ports.EventSink` and :class:`~orchestra.kernel.ports.EventSource`
ports that the scheduler, timers and effect handlers use.

Write path (one event at a time, under a lock): ``check`` the draft against the current state
(the same ``apply`` that replay runs), append it to the log, adopt the checked state, maybe
write a snapshot. Delivery path: committed events go into a queue that is drained in sequence
order; each listener is awaited in turn and a failing listener is logged and skipped.

A listener may itself call :meth:`Kernel.emit` (for example the scheduler reacting to
``task.submitted``): the nested event is committed at once and delivered after the current
one, so listeners always see events in sequence order and nothing deadlocks.
"""

import asyncio
import heapq
import itertools
import logging
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from typing import Self

from orchestra.kernel.clock import Clock
from orchestra.kernel.ports import EventListener
from orchestra.kernel.reducers import (
    STATE_VERSION,
    InvalidEventError,
    KernelState,
    check,
    initial_state,
    reduce,
)
from orchestra.kernel.reducers.errors import RejectCode
from orchestra.kernel.requirements import (
    REVIEW_HINT,
    needs_review,
    requirements_digest,
    review_block,
)
from orchestra.kernel.store import (
    EventStore,
    Restored,
    SnapshotPolicy,
    restore,
    write_snapshot,
)
from orchestra.schemas.events import Actor, Event, EventDraft, EventType, KernelActor, WorkerActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    TaskDispatched,
    TaskSubmitted,
    parse_payload,
)

log = logging.getLogger(__name__)

ORCHESTRA_DIR = ".orchestra"
EVENTS_FILE = "events.jsonl"
SNAPSHOT_FILE = "snapshot.json"


USER_PRIORITY = 0
"""Priority of commands (the user, or a brain acting for the user)."""
BACKGROUND_PRIORITY = 1
"""Priority of what the kernel and its workers write on their own."""


def priority_of(actor: Actor) -> int:
    """Commands from the user and from brain sessions go before queued kernel and worker events
    (INT-04)."""
    return BACKGROUND_PRIORITY if isinstance(actor, KernelActor | WorkerActor) else USER_PRIORITY


class PriorityLock:
    """A lock that hands itself to the waiter with the lowest priority number first, and to
    waiters of the same priority in arrival order.

    This is how the single writer lets a user command overtake events that are already queued
    (INT-04): the write in progress finishes, then the next write is the user's.
    """

    def __init__(self) -> None:
        self._locked = False
        self._waiters: list[tuple[int, int, asyncio.Future[None]]] = []
        self._counter = itertools.count()

    @property
    def waiting(self) -> int:
        return len(self._waiters)

    async def acquire(self, priority: int) -> None:
        if not self._locked and not self._waiters:
            self._locked = True
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        entry = (priority, next(self._counter), future)
        heapq.heappush(self._waiters, entry)
        try:
            await future
        except asyncio.CancelledError:
            if future.done() and not future.cancelled():
                self.release()  # the lock was handed to us just as we were cancelled
            elif entry in self._waiters:
                self._waiters.remove(entry)
                heapq.heapify(self._waiters)
            raise

    def release(self) -> None:
        while self._waiters:
            _, _, future = heapq.heappop(self._waiters)
            if not future.done():
                future.set_result(None)  # stays locked: ownership passes to the waiter
                return
        self._locked = False


class KernelError(Exception):
    """Base class for kernel core failures."""


class RecoveryError(KernelError):
    """The log could not be replayed into a state."""


@dataclass(frozen=True, slots=True)
class KernelPaths:
    """Where a project's kernel files live (architecture.md 4.1)."""

    events: Path
    snapshot: Path

    @classmethod
    def for_project(cls, project: Path) -> Self:
        base = project / ORCHESTRA_DIR
        return cls(events=base / EVENTS_FILE, snapshot=base / SNAPSHOT_FILE)


class Kernel:
    """Holds the event store and the current state of one project."""

    def __init__(
        self,
        store: EventStore,
        restored: Restored[KernelState],
        *,
        paths: KernelPaths,
        clock: Clock,
        snapshot_policy: SnapshotPolicy,
    ) -> None:
        """Use :meth:`open`."""
        self._store = store
        self._state = restored.state
        self._restored = restored
        self._paths = paths
        self._clock = clock
        self._policy = snapshot_policy
        self._snapshot_seq = restored.seq if restored.from_snapshot else 0
        self._snapshot_at = clock.now()
        self._lock = PriorityLock()
        self._listeners: list[EventListener] = []
        self._pending: deque[tuple[Event, KernelState]] = deque()
        self._delivering = False

    @classmethod
    def open(
        cls,
        project: Path,
        *,
        clock: Clock,
        snapshot_policy: SnapshotPolicy | None = None,
        ids: Callable[[], str] | None = None,
    ) -> Self:
        """Open the project's log and rebuild the state from the snapshot plus later events.

        Raises :class:`~orchestra.kernel.store.StoreLockedError` if another kernel has the log
        open, :class:`~orchestra.kernel.store.CorruptLogError` if the log is damaged, and
        :class:`RecoveryError` if a logged event no longer applies.
        """
        paths = KernelPaths.for_project(project)
        store = EventStore.open(paths.events, clock=clock, ids=ids)
        try:
            restored = restore(
                store,
                paths.snapshot,
                model=KernelState,
                state_version=STATE_VERSION,
                initial=initial_state(),
                reduce=reduce,
            )
        except InvalidEventError as exc:
            store.close_sync()
            raise RecoveryError(
                f"{paths.events}: replaying the log failed ({exc.reason}). The log is the "
                f"source of truth, so the kernel will not start on a state it cannot rebuild. "
                f"Back up the file and report the failing event; do not edit it by hand."
            ) from exc
        except BaseException:
            store.close_sync()
            raise
        log.info(
            "kernel state restored at event %d (%s, %d event(s) replayed)",
            restored.seq,
            "from snapshot" if restored.from_snapshot else "from the start of the log",
            restored.replayed,
        )
        policy = snapshot_policy or SnapshotPolicy()
        return cls(store, restored, paths=paths, clock=clock, snapshot_policy=policy)

    # ------------------------------------------------------------------ reading

    @property
    def state(self) -> KernelState:
        """The state after the last committed event."""
        return self._state

    @property
    def restored(self) -> Restored[KernelState]:
        """How the state was rebuilt at :meth:`open`."""
        return self._restored

    @property
    def paths(self) -> KernelPaths:
        return self._paths

    @property
    def clock(self) -> Clock:
        return self._clock

    @property
    def closed(self) -> bool:
        return self._store.closed

    def events(self, after: int = 0, limit: int | None = None) -> Iterator[Event]:
        """Committed events with ``seq > after``, in order, at most ``limit`` of them."""
        for count, event in enumerate(self._store.iter_events(after_seq=after)):
            if limit is not None and count >= limit:
                return
            yield event

    # ------------------------------------------------------------------ EventSource

    def subscribe(self, listener: EventListener) -> None:
        """Register ``listener`` for every event committed from now on."""
        self._listeners.append(listener)

    # ------------------------------------------------------------------ EventSink

    async def _check_requirements(self, draft: EventDraft) -> None:
        """Check live file state under the writer lock before committing a guarded draft."""
        if draft.type not in (
            EventType.TASK_SUBMITTED,
            EventType.TASK_DISPATCHED,
            EventType.APPROVAL_REQUESTED,
            EventType.APPROVAL_RESOLVED,
        ):
            return
        state = self._state
        root = self._paths.events.parent
        match parse_payload(draft.type, draft.payload):
            case TaskSubmitted(spec=spec) if not isinstance(
                draft.actor, KernelActor
            ) and needs_review(state, spec):
                mission = spec.mission
            case TaskDispatched(task=task) if needs_review(state, state.tasks[task].spec):
                mission = state.tasks[task].spec.mission
            case ApprovalRequested(kind=ApprovalKind.REQUIREMENTS_REVIEW) as request:
                if request.task is not None or request.requirements_sha256 is None:
                    raise InvalidEventError(
                        RejectCode.REQUIREMENTS_REVIEW,
                        "a requirements review needs a readable, non-empty file and mission scope",
                        REVIEW_HINT,
                    )
                return
            case ApprovalResolved(approved=True, approval=approval_id):
                approval = state.approvals[approval_id]
                if (
                    approval.kind is ApprovalKind.REQUIREMENTS_REVIEW
                    and approval.mission is not None
                ):
                    digest = await requirements_digest(root, approval.mission)
                    if digest is None or digest != approval.requirements_sha256:
                        raise InvalidEventError(
                            RejectCode.REQUIREMENTS_REVIEW,
                            "the requirements file changed or became unavailable "
                            "since review was requested",
                            REVIEW_HINT,
                        )
                return
            case _:
                return
        reason = review_block(state, mission, await requirements_digest(root, mission))
        if reason is not None:
            raise InvalidEventError(RejectCode.REQUIREMENTS_REVIEW, reason, REVIEW_HINT)

    async def emit(self, draft: EventDraft) -> Event:
        """Validate ``draft``, commit it, deliver it to listeners and return the event.

        Raises :class:`InvalidEventError` if the reducer rejects the draft; then nothing was
        written. (Recording a ``command.rejected`` is the command layer's job.)
        """
        await self._lock.acquire(priority_of(draft.actor))
        try:
            after = check(self._state, draft)
            await self._check_requirements(draft)
            event = await self._store.append(draft)
            if event.seq != after.seq:  # pragma: no cover - the store and state share one writer
                raise KernelError(
                    f"event {event.seq} was committed but the state expected {after.seq}; "
                    f"restart the kernel so it rebuilds the state from the log"
                )
            self._state = after
            self._pending.append((event, after))
            await self._maybe_snapshot()
        finally:
            self._lock.release()
        await self._deliver()
        return event

    async def _maybe_snapshot(self) -> None:
        now = self._clock.now()
        since = self._state.seq - self._snapshot_seq
        if not self._policy.due(events_since=since, last_written=self._snapshot_at, now=now):
            return
        state = self._state
        try:
            await asyncio.to_thread(
                write_snapshot,
                self._paths.snapshot,
                seq=state.seq,
                state=state,
                state_version=STATE_VERSION,
            )
        except OSError:
            # The log is the truth; a missing snapshot only makes the next start slower.
            log.exception("writing snapshot at event %d failed; will retry later", state.seq)
            return
        self._snapshot_seq = state.seq
        self._snapshot_at = now

    async def _deliver(self) -> None:
        """Drain the pending queue in sequence order, unless a drain is already running."""
        if self._delivering:
            return
        self._delivering = True
        try:
            while self._pending:
                event, state = self._pending.popleft()
                for listener in tuple(self._listeners):
                    try:
                        await listener(event, state)
                    except Exception:
                        log.exception(
                            "listener %r failed on event %d (%s); continuing with the others",
                            listener,
                            event.seq,
                            event.type,
                        )
        finally:
            self._delivering = False

    # ------------------------------------------------------------------ lifecycle

    async def close(self) -> None:
        """Wait for an in-flight write, then release the log. Idempotent."""
        await self._lock.acquire(USER_PRIORITY)
        try:
            await self._store.close()
        finally:
            self._lock.release()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()
