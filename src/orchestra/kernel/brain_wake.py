"""When a chat brain that holds a command seat is woken, and what it is told (CHT-10).

A native session learns about events through ``orchestra wait``. A brain the kernel hosts for
the group chat sits idle between turns, so the host wakes it with a turn of its own. The rule is
relevance as for ``orchestra wait`` (:func:`~orchestra.kernel.pending.relevant_events`), but the
timing is its own (T-045): only events in ``WAKE_TYPES`` wake the brain, and they do so once the
newest has gone ``settle`` without company (at most ``max_hold`` after the oldest), so a burst is
one wake. Informational events never wake it alone; they ride along with the next wake or, with
``force``, with a user message. The functions here are pure: the host reads the log and the clock
and hands them in.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta

from orchestra.kernel.pending import (
    Viewer,
    describe_event,
    is_grant,
    is_unclaimed_proposal,
    is_wake_event,
    relevant_events,
)
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.api import CHAT_BRAIN_ENTRY
from orchestra.schemas.common import MissionId, Vendor
from orchestra.schemas.events import BrainActor, Event, EventType

MAX_WAKE_LINES = 20
_SEAT_EVENTS = frozenset({EventType.SEAT_CLAIMED, EventType.SEAT_TRANSFERRED})
_KEPT_EVENTS = _SEAT_EVENTS | {EventType.MISSION_CREATED}


@dataclass(frozen=True, slots=True)
class WakeBatch:
    """The events a woken brain is told about, and where each mission's cursor moves to."""

    missions: tuple[MissionId, ...]
    events: tuple[Event, ...]
    cursors: Mapping[MissionId, int]
    """Every mission's cursor after this decision (a mission seen for the first time starts at
    the log's end, so history from before the brain took the seat is not replayed to it)."""


def held_missions(state: KernelState, vendor: Vendor, session_id: str) -> tuple[MissionId, ...]:
    """The missions whose command seat is held by this hosted chat brain's session."""
    return tuple(
        mission_id
        for mission_id, mission in state.missions.items()
        if mission.seat is not None
        and mission.seat.holder.entry == CHAT_BRAIN_ENTRY
        and mission.seat.holder.harness is vendor
        and mission.seat.holder.session_key == session_id
    )


def plan_wake(
    state: KernelState,
    events: Sequence[Event],
    *,
    vendor: Vendor,
    session_id: str,
    now: datetime,
    settle: timedelta,
    max_hold: timedelta,
    cursors: Mapping[MissionId, int],
    floor: int = 0,
    force: bool = False,
    own_sessions: frozenset[str] = frozenset(),
) -> tuple[WakeBatch | None, Mapping[MissionId, int]]:
    """Decide whether the brain is woken now.

    ``events`` must cover everything after the lowest cursor and after ``floor``. A mission seen
    for the first time starts at its latest seat event, but not before ``floor`` (the log's end
    when the host started: what happened before was told to the brain by its previous run, or
    never concerned it). Returns the batch to deliver (or ``None``) and the cursors to keep; they
    only move for a mission that wakes the brain (to the last event read, so nothing in this
    batch comes again), or that is seen for the first time.

    Events the brain already saw in its own turn do not count as news (T-070): what it did
    itself, what the kernel wrote in direct answer to a command of its own (the event whose
    ``causation`` is the brain's own event: the receipt in its tool result; not what follows
    later down the chain, such as the result of a work order it submitted, T-072), and what
    its earlier sessions did (``own_sessions``: the ids of the sessions a
    new one replaced). Pure.
    """
    held = held_missions(state, vendor, session_id)
    viewer = Viewer(brain=(vendor, session_id))
    everything = events
    events = _without_own_consequences(events, vendor, {session_id, *own_sessions})
    # The log may have grown past ``state`` while it was read: a wake covers what was read.
    seen = max([state.seq, *(e.seq for e in everything)])
    kept = {mission: seq for mission, seq in cursors.items() if mission in held}
    ready: list[Event] = []
    woken: list[MissionId] = []
    for mission in held:
        after = kept.get(mission)
        if after is None:
            # The seat handed to its proposer on approval is part of its first wake (T-047).
            grants = [
                e.seq
                for e in events
                if e.mission == mission and is_grant(e) and _is_for(e, vendor, session_id)
            ]
            seats = [
                e.seq
                for e in events
                if e.mission == mission and e.type in _SEAT_EVENTS and e.seq not in grants
            ]
            after = kept[mission] = max([floor, *seats, *(seq - 1 for seq in grants)])
        relevant = relevant_events((e for e in events if e.seq > after), state, viewer, mission)
        # What became of the missions this session proposed but cannot command (T-049).
        relevant.extend(
            e
            for e in events
            if e.seq > after and is_unclaimed_proposal(e, state, vendor, session_id)
        )
        relevant.sort(key=lambda e: e.seq)
        if relevant and (force or _wake_due(relevant, now, settle, max_hold)):
            ready.extend(relevant)
            woken.append(mission)
            kept[mission] = seen
    if not ready:
        return None, kept
    unique = {event.seq: event for event in ready}
    batch = WakeBatch(
        missions=tuple(woken),
        events=tuple(unique[seq] for seq in sorted(unique)),
        cursors=kept,
    )
    return batch, kept


def _without_own_consequences(
    events: Sequence[Event], vendor: Vendor, sessions: set[str]
) -> list[Event]:
    """``events`` without those the brain's own turns caused: its own events (or those of its
    earlier sessions) and the receipts the kernel wrote for them (``causation`` is one of the
    brain's own events). The chain is not followed further: a work order's results lead back to
    the ``task.submitted`` the brain wrote, yet they arrive after its turn (T-072). Seat events
    and ``mission.created`` stay: the seat lookups and the proposal rule read them."""
    own_ids: set[str] = set()
    kept: list[Event] = []
    for event in events:
        actor = event.actor
        mine = (
            isinstance(actor, BrainActor) and actor.vendor is vendor and actor.session in sessions
        )
        receipt = event.causation is not None and event.causation in own_ids
        if mine:
            own_ids.add(event.id)
        if (mine or receipt) and event.type not in _KEPT_EVENTS:
            continue
        kept.append(event)
    return kept


def _is_for(event: Event, vendor: Vendor, session_id: str) -> bool:
    to = event.payload.get("to")
    return (
        isinstance(to, dict)
        and to.get("harness") == vendor.value
        and to.get("session_key") == session_id
    )


def _wake_due(
    relevant: Sequence[Event], now: datetime, settle: timedelta, max_hold: timedelta
) -> bool:
    wakers = [e.ts for e in relevant if is_wake_event(e)]
    if not wakers:
        return False
    return now >= max(wakers) + settle or now >= min(wakers) + max_hold


def wake_text(batch: WakeBatch) -> str:
    """The turn that wakes a brain: what happened, marked as a system event, not a user."""
    lines = [describe_event(event) for event in batch.events]
    if len(lines) > MAX_WAKE_LINES:
        extra = len(lines) - (MAX_WAKE_LINES - 1)
        lines = [*lines[: MAX_WAKE_LINES - 1], f"... 另有 {extra} 个事件"]
    missions = ", ".join(batch.missions)
    body = "\n".join(f"- {line}" for line in lines)
    return (
        "[系统事件 · 来自 Orchestra 内核, 不是用户的消息]\n"
        f"你是任务 {missions} 的总指挥(持有指挥席位). 自你上次查看以来发生了:\n{body}\n\n"
        "请按需处理(用 orchestra 工具查看、派发或答复); 需要告诉用户的话直接回答, "
        "没有要说的就简短说明已处理."
    )
