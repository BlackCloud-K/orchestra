"""What the project used, read from the event log (QTA-09, T-044).

Two events carry tokens: ``task.cost_attributed`` (a work order's turn) and ``brain.turn_usage``
(a chat brain's turn). :class:`UsageLedger` keeps one :class:`UsageEntry` per such event,
reading the log once and then only what is new. :func:`aggregate_usage` is pure: entries, the
kernel state and a time in, a :class:`~orchestra.schemas.usage.UsageView` out. Nothing here
invents a number: a vendor without enough quota readings to convert tokens to percent gets
``None`` for the percentage, and tokens that were never recorded are not counted.
"""

import asyncio
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal

from orchestra.drivers.base import TokenUsage
from orchestra.kernel.core import Kernel
from orchestra.kernel.quota import WEEKLY_WINDOW, coefficient, weighted_tokens
from orchestra.kernel.reducers.chat import brain_vendor
from orchestra.kernel.reducers.state import KernelState, TokenTally, VendorState
from orchestra.schemas.common import MissionId, TaskId, Vendor
from orchestra.schemas.config import QuotaConfig
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.payloads import (
    BrainTurnUsage,
    ChatAuthor,
    ChatMember,
    TaskCostAttributed,
    ThreadId,
    current_member_value,
)
from orchestra.schemas.usage import (
    SegmentKind,
    UsageRange,
    UsageSegment,
    UsageTask,
    UsageView,
    VendorUsage,
    WindowSource,
)

WEEK = timedelta(days=7)
TOP_TASKS = 5
CHAT_KEY = "chat"
COMMANDER_KEY = "commander"
TITLE_KEY = "title"


@dataclass(frozen=True, slots=True)
class UsageEntry:
    """One recorded use of tokens."""

    vendor: Vendor
    at: datetime
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    task: TaskId | None = None
    """The work order, for a task cost."""
    member: ChatMember | None = None
    thread: ThreadId | None = None
    missions: tuple[MissionId, ...] = ()
    """For a brain turn: the missions whose command seat the session held."""
    naming: bool = False
    """A brain turn that named a conversation rather than took part in one."""


def chat_usage_event(
    *,
    member: ChatMember,
    thread: ThreadId,
    round_: int,
    usage: TokenUsage,
    missions: tuple[MissionId, ...],
    at: datetime,
    purpose: Literal["chat", "title"] = "chat",
) -> BrainTurnUsage | None:
    """The ``brain.turn_usage`` for a finished turn; ``None`` if the driver reported nothing."""
    if not (usage.input_tokens or usage.cached_input_tokens or usage.output_tokens):
        return None
    return BrainTurnUsage(
        member=member,
        thread=thread,
        round=round_,
        input_tokens=usage.input_tokens,
        cached_tokens=usage.cached_input_tokens,
        output_tokens=usage.output_tokens,
        missions=missions,
        at=at,
        purpose=purpose,
    )


def entry_of(event: Event) -> UsageEntry | None:
    """The usage an event records, or ``None`` for any other event."""
    if event.type is EventType.TASK_COST_ATTRIBUTED:
        cost = TaskCostAttributed.model_validate(event.payload)
        return UsageEntry(
            vendor=cost.vendor,
            at=cost.at or event.ts,
            input_tokens=cost.input_tokens,
            cached_tokens=cost.cached_tokens,
            output_tokens=cost.output_tokens,
            task=cost.task,
        )
    if event.type is EventType.BRAIN_TURN_USAGE:
        turn = BrainTurnUsage.model_validate(event.payload)
        return UsageEntry(
            vendor=brain_vendor(turn.member),
            at=turn.at or event.ts,
            input_tokens=turn.input_tokens,
            cached_tokens=turn.cached_tokens,
            output_tokens=turn.output_tokens,
            member=turn.member,
            thread=turn.thread,
            missions=turn.missions,
            naming=turn.purpose == "title",
        )
    return None


class UsageLedger:
    """The usage entries of a kernel's log, read incrementally."""

    def __init__(self, kernel: Kernel) -> None:
        self._kernel = kernel
        self._seq = 0
        self._lock = asyncio.Lock()
        self.entries: list[UsageEntry] = []
        self.first_usage: datetime | None = None
        """When the first ``brain.turn_usage`` was written."""
        self.first_brain_message: datetime | None = None
        """When a brain first spoke in the chat (the earliest turn that could have used tokens)."""

    def _read(self) -> None:
        upto = self._kernel.state.seq
        for event in self._kernel.events(self._seq):
            if event.seq > upto:
                break
            self._seq = event.seq
            found = entry_of(event)
            if found is not None:
                self.entries.append(found)
                if found.member is not None and self.first_usage is None:
                    self.first_usage = found.at
            elif (
                event.type is EventType.CHAT_MESSAGE
                and self.first_brain_message is None
                and current_member_value(event.payload.get("author"))
                in (ChatAuthor.CLAUDE, ChatAuthor.GEMINI, ChatAuthor.CODEX)
                and event.payload.get("kind", "message") == "message"
            ):
                self.first_brain_message = event.ts

    async def sync(self) -> None:
        """Take in the events written since the last call."""
        async with self._lock:
            await asyncio.to_thread(self._read)


def range_start(
    key: UsageRange, vendor: VendorState | None, now: datetime
) -> tuple[datetime | None, WindowSource]:
    """Where ``key`` begins for one vendor. ``week`` follows the vendor's weekly quota window:
    its reset time minus seven days; without one, the last seven days."""
    match key:
        case UsageRange.ALL:
            return None, WindowSource.ALL
        case UsageRange.DAY:
            return now - timedelta(days=1), WindowSource.FIXED
        case UsageRange.THREE_DAYS:
            return now - timedelta(days=3), WindowSource.FIXED
        case UsageRange.WEEK:
            if vendor is not None:
                for window in vendor.windows:
                    if window.name == WEEKLY_WINDOW and window.resets_at is not None:
                        start = window.resets_at - WEEK
                        if start <= now:
                            return start, WindowSource.QUOTA_WINDOW
            return now - WEEK, WindowSource.LAST_7_DAYS


class _Sum:
    __slots__ = ("cached", "input", "output")

    def __init__(self) -> None:
        self.input = self.cached = self.output = 0

    def add(self, entry: UsageEntry) -> None:
        self.input += entry.input_tokens
        self.cached += entry.cached_tokens
        self.output += entry.output_tokens

    @property
    def tokens(self) -> int:
        return self.input + self.output


def _pct(total: _Sum, factor: float | None, config: QuotaConfig) -> float | None:
    if factor is None:
        return None
    tally = TokenTally(
        input_tokens=total.input, cached_tokens=total.cached, output_tokens=total.output
    )
    return round(factor * weighted_tokens(tally, config.cached_token_weight), 4)


def _segment(
    *,
    key: str,
    label: str,
    kind: SegmentKind,
    total: _Sum,
    factor: float | None,
    config: QuotaConfig,
) -> UsageSegment:
    return UsageSegment(
        key=key,
        label=label,
        kind=kind,
        input_tokens=total.input,
        cached_tokens=total.cached,
        output_tokens=total.output,
        tokens=total.tokens,
        quota_pct=_pct(total, factor, config),
    )


def aggregate_usage(
    entries: Sequence[UsageEntry],
    state: KernelState,
    *,
    mission: MissionId | None,
    key: UsageRange,
    now: datetime,
    config: QuotaConfig,
    chat_measured_from: datetime | None = None,
    first_brain_message: datetime | None = None,
) -> UsageView:
    """The usage of every vendor in ``key``, for all missions or just ``mission``.

    All missions: one segment per mission plus one for the chat. One mission: one segment per
    work order, a segment for the turns its commander took, and the work orders
    that used the most.
    """
    vendors: list[VendorUsage] = []
    for vendor in Vendor:
        pool = state.vendors.get(vendor)
        since, source = range_start(key, pool, now)
        factor = coefficient(pool.samples.get(WEEKLY_WINDOW, ())) if pool is not None else None
        mine = [e for e in entries if e.vendor is vendor and (since is None or e.at >= since)]
        vendors.append(
            _vendor_usage(
                vendor=vendor,
                entries=mine,
                state=state,
                mission=mission,
                since=since,
                source=source,
                factor=factor,
                config=config,
            )
        )
    gap = first_brain_message is not None and (
        chat_measured_from is None or first_brain_message < chat_measured_from
    )
    return UsageView(
        range=key,
        mission=mission,
        now=now,
        vendors=tuple(vendors),
        chat_measured_from=chat_measured_from,
        chat_gap=gap,
    )


def _vendor_usage(
    *,
    vendor: Vendor,
    entries: Iterable[UsageEntry],
    state: KernelState,
    mission: MissionId | None,
    since: datetime | None,
    source: WindowSource,
    factor: float | None,
    config: QuotaConfig,
) -> VendorUsage:
    total = _Sum()
    groups: dict[tuple[SegmentKind, str], _Sum] = defaultdict(_Sum)
    per_task: dict[TaskId, _Sum] = defaultdict(_Sum)
    for entry in entries:
        if entry.task is not None:
            record = state.tasks.get(entry.task)
            if record is None or (mission is not None and record.spec.mission != mission):
                continue
            if mission is None:
                groups[(SegmentKind.MISSION, record.spec.mission)].add(entry)
            else:
                groups[(SegmentKind.TASK, entry.task)].add(entry)
                per_task[entry.task].add(entry)
        elif mission is None:
            kind, name = (
                (SegmentKind.TITLE, TITLE_KEY) if entry.naming else (SegmentKind.CHAT, CHAT_KEY)
            )
            groups[(kind, name)].add(entry)
        elif entry.missions == (mission,):
            groups[(SegmentKind.COMMANDER, COMMANDER_KEY)].add(entry)
        else:
            continue
        total.add(entry)
    segments = [
        _segment(
            key=name,
            label=_label(state, kind, name, mission),
            kind=kind,
            total=amount,
            factor=factor,
            config=config,
        )
        for (kind, name), amount in sorted(
            groups.items(), key=lambda kv: (kv[0][0].value, kv[0][1])
        )
    ]
    tasks = sorted(per_task.items(), key=lambda kv: (-kv[1].tokens, kv[0]))[:TOP_TASKS]
    return VendorUsage(
        vendor=vendor,
        since=since,
        window_source=source,
        quota_pct_known=factor is not None,
        total_tokens=total.tokens,
        total_quota_pct=_pct(total, factor, config),
        segments=tuple(segments),
        top_tasks=tuple(
            UsageTask(
                task=task_id,
                title=state.tasks[task_id].spec.title,
                branch=state.tasks[task_id].spec.branch,
                tokens=amount.tokens,
                quota_pct=_pct(amount, factor, config),
            )
            for task_id, amount in tasks
        ),
    )


def _label(state: KernelState, kind: SegmentKind, name: str, mission: MissionId | None) -> str:
    match kind:
        case SegmentKind.MISSION:
            found = state.missions.get(name)
            return f"{name} {found.spec.title}" if found is not None else name
        case SegmentKind.TASK:
            task = state.tasks.get(name)
            return f"{name} {task.spec.title if task is not None else ''}".strip()
        case SegmentKind.BRANCH:
            found_mission = state.missions.get(mission) if mission is not None else None
            branch = found_mission.branches.get(name) if found_mission is not None else None
            return f"{name} {branch.title if branch is not None else ''}".strip()
        case SegmentKind.CHAT:
            return "群聊"
        case SegmentKind.COMMANDER:
            return "指挥对话"
        case SegmentKind.TITLE:
            return "起名"
