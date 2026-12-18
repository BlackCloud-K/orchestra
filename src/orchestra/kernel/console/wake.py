"""Hand a finished delegation back to the console member that asked for it (T-181).

A member's ``ask`` that ended while the member was not waiting for it leaves a result nobody
carries to the member. This module is the effect that does: it watches the committed events and
writes ``console.delegation_noticed`` (one event, one message of the service) addressed to that
member, then lets the usual machinery run it: a steer into the running turn, or a round of its
own that :meth:`SessionHost.deliver` starts. When the member's cursor has passed the notice, it
records ``ask.delivered``. Nothing here reads a clock or a model's text: the decisions are the
pure functions of :mod:`orchestra.kernel.reducers.console` over the state.

Replay never wakes anyone: the listener only sees events committed after it was attached, and
the restart records the service writes at start (interrupted turns and requests) are ignored.
A result that finished before the restart, or while the user's stop holds the member, waits for
the next user message to that member (:meth:`DelegationWake.hand_over_locked`) or for the next
event that wakes it.
"""

import asyncio
import contextlib
import logging
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from orchestra.kernel.clock import Clock
from orchestra.kernel.console.ports import ConsoleBodies, SessionHost
from orchestra.kernel.personal_asks import (
    INTERRUPTED_REASON,
    NoticeEntry,
    build_receipt,
    notice_text,
    read_request,
    read_result,
)
from orchestra.kernel.ports import EventSink
from orchestra.kernel.reducers.console import (
    handed_notices,
    next_id,
    notice_placement,
    wake_blocker,
    wakeable_asks,
)
from orchestra.kernel.reducers.errors import InvalidEventError
from orchestra.kernel.reducers.state import AskRecord, KernelState
from orchestra.schemas.console import (
    MemberId,
    MessageId,
    StoredMessage,
    TurnOutcome,
    conversation_of,
)
from orchestra.schemas.events import Event, EventType, KernelActor
from orchestra.schemas.payloads import AskDelivered, ConsoleDelegationNoticed, typed_draft

logger = logging.getLogger(__name__)

KERNEL_ACTOR = KernelActor()

DEFAULT_SETTLE_SECONDS = 1.0
"""How long a finished request waits before the console hands it back: results that end together
become one notice, and a caller still inside ``ask`` / ``ask_get`` gets the result there."""

_WATCHED = frozenset(
    {
        EventType.ASK_FINISHED,
        EventType.CONSOLE_TURN_STARTED,
        EventType.CONSOLE_INTERJECTED,
        EventType.CONSOLE_TURN_ENDED,
        EventType.CONSOLE_APPROVAL_CLOSED,
    }
)


Placed = tuple[MessageId, int, str | None]
"""A written notice: its message, its round and the turn it joined (``None``: none)."""


class DelegationWake:
    """Writes and runs the delegation notices of one console. ``awaited`` says whether a caller
    is inside ``ask`` / ``ask_get`` for a request (then the notice is left out)."""

    def __init__(
        self,
        sink: EventSink,
        bodies: ConsoleBodies,
        clock: Clock,
        *,
        lock: asyncio.Lock,
        host: SessionHost | None,
        state_dir: Path | None,
        spawn: Callable[[Coroutine[Any, Any, Any], str], asyncio.Task[Any]],
        settle_seconds: float = DEFAULT_SETTLE_SECONDS,
    ) -> None:
        self._sink = sink
        self._bodies = bodies
        self._clock = clock
        self._lock = lock
        self._host = host
        self._state_dir = state_dir
        self._spawn = spawn
        self._settle = settle_seconds
        self._scheduled: set[MemberId] = set()
        self.awaited: Callable[[str], bool] = lambda _ask_id: False

    # ------------------------------------------------------------------ events

    async def on_event(self, event: Event, state: KernelState) -> None:
        """The kernel listener: schedule a look at the member an event may concern."""
        if event.type not in _WATCHED:
            return
        member = self._member_of(event, state)
        if member is not None:
            self._schedule(member)

    def _member_of(  # noqa: PLR0911 - one answer per watched event
        self, event: Event, state: KernelState
    ) -> MemberId | None:
        payload = event.payload
        match event.type:
            case EventType.ASK_FINISHED:
                record = state.asks.get(str(payload.get("id")))
                if record is None or not record.wake or record.parent is None:
                    return None
                if payload.get("reason") == INTERRUPTED_REASON:
                    return None  # the service's own restart record: nobody is woken by it
                return record.parent.member
            case EventType.CONSOLE_TURN_ENDED:
                if payload.get("outcome") != TurnOutcome.COMPLETED.value:
                    return None  # restarts, stops and failures wake no one
                return str(payload.get("member"))
            case EventType.CONSOLE_APPROVAL_CLOSED:
                approval = state.console.approvals.get(str(payload.get("approval")))
                return approval.member if approval is not None else None
            case _:
                turn = state.console.turns.get(str(payload.get("turn")))
                return turn.member if turn is not None else None

    def _schedule(self, member: MemberId) -> None:
        if self._host is None or member in self._scheduled:
            return
        self._scheduled.add(member)
        self._spawn(self._look(member), f"delegation-wake {member}")

    async def _look(self, member: MemberId) -> None:
        try:
            await asyncio.sleep(self._settle)
        finally:
            self._scheduled.discard(member)
        again = await self.scan(member)
        if again:
            self._schedule(member)

    # ------------------------------------------------------------------ scan

    async def scan(self, member: MemberId) -> bool:
        """Record what reached ``member`` and hand back what finished. ``True`` when a result was
        left out because a caller is still waiting for it (look again later)."""
        async with self._lock:
            await self._record_handed(member)
            if wake_blocker(self._sink.state, member) is not None:
                return False
            placed, skipped = await self._notice_locked(member)
        await self.run_placed(member, placed)
        return skipped

    async def hand_over_locked(self, member: MemberId) -> Placed | None:
        """With the user's own message to ``member`` just committed (the caller holds the write
        lock): put every finished result into the same package, whatever held it back. The
        caller runs a notice that joined a turn with :meth:`run_placed` once it let go of the
        lock; one that joined the user's round is delivered with it."""
        placed, _ = await self._notice_locked(member)
        return placed

    async def _notice_locked(self, member: MemberId) -> tuple[Placed | None, bool]:
        state = self._sink.state
        waiting = [r for r in wakeable_asks(state, member) if self.awaited(r.id)]
        records = [r for r in wakeable_asks(state, member) if not self.awaited(r.id)]
        if not records:
            return None, bool(waiting)
        entries = await asyncio.to_thread(self._entries, records, state)
        text = notice_text(entries, "turn_end")
        conversation = conversation_of(member)
        message = next_id(state, conversation, "n")
        round_number, joins = notice_placement(state, member)
        self._bodies.write_message(message, StoredMessage(text=text))
        payload = ConsoleDelegationNoticed(
            message=message,
            round=round_number,
            member=member,
            asks=tuple(r.id for r in records),
            chars=len(text),
            joins_turn=joins,
            at=self._clock.now(),
        )
        try:
            await self._sink.emit(typed_draft(payload, actor=KERNEL_ACTOR))
        except InvalidEventError as exc:
            logger.warning("delegation notice for %s was refused: %s", member, exc.reason)
            return None, False
        return (message, round_number, joins), bool(waiting)

    def _entries(self, records: list[AskRecord], state: KernelState) -> list[NoticeEntry]:
        entries: list[NoticeEntry] = []
        for record in records:
            request = read_request(self._state_dir, record.id) if self._state_dir else None
            result = read_result(self._state_dir, record.id) if self._state_dir else None
            receipt = build_receipt(record, result, state=state, now=self._clock.now())
            entries.append(NoticeEntry(record, request, result, receipt))
        return entries

    async def run_placed(self, member: MemberId, placed: Placed | None) -> None:
        """Start what a written notice needs: the steer into the running turn, or the round."""
        if placed is None or self._host is None:
            return
        message, round_number, joins = placed
        if joins is not None:
            await self._host.steer(joins, message)
        else:
            await self._host.deliver(member, round_number)

    # ------------------------------------------------------------------ delivered

    async def _record_handed(self, member: MemberId) -> None:
        """``ask.delivered`` for the requests whose notice the member's cursor has passed."""
        records = handed_notices(self._sink.state, member)
        by_source: dict[str, list[AskRecord]] = {}
        for record in records:
            by_source.setdefault(record.source.model_dump_json(), []).append(record)
        for group in by_source.values():
            payload = AskDelivered(
                ids=tuple(r.id for r in group),
                level="delivered",
                source=group[0].source,
                at=self._clock.now(),
            )
            with contextlib.suppress(InvalidEventError):
                # Already delivered by the member's own ask_get meanwhile: nothing to record.
                await self._sink.emit(typed_draft(payload, actor=KERNEL_ACTOR))
