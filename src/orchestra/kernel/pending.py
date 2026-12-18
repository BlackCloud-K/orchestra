"""What a brain has not seen yet, and when to wake it (MCP-04, MCP-05, CHT-10).

The functions here are pure: events, the state, the viewer and a point in time go in, a decision
or a summary comes out. :class:`WakeHub` is the one piece of async plumbing: it tells a waiting
long poll that a new event was committed. The coalescing window is
``config.yaml: wake_batch_seconds``.

**Relevant events** (architecture.md 6.1): an event is relevant to a viewer when it is one of the
notable types below, belongs to the asked mission (or the mission filter is off), was not caused by
the viewer's own session, and, for ``relay.forwarded``, was forwarded to a branch the viewer owns
(the seat holder owns every branch not handed over). A viewer that is not a brain session (the
user's CLI or console) sees every relay.

**Urgent** events wake the brain at once; **ordinary** ones are held until the oldest of them is
older than the window, so that five work orders finishing within a minute wake the commander once.
"""

import asyncio
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, cast

from orchestra.kernel.identity import describe_actor
from orchestra.kernel.morning_report import morning_report
from orchestra.kernel.reducers.context import same_session
from orchestra.kernel.reducers.state import (
    IntegrationStatus,
    KernelState,
    MissionStatus,
    TaskStatus,
)
from orchestra.schemas.api import PendingSummary
from orchestra.schemas.common import MissionId, Vendor
from orchestra.schemas.events import BrainActor, Event, EventType
from orchestra.schemas.payloads import ApprovalKind, UnattendedEnded
from orchestra.schemas.review import ReviewFinding

URGENT_TYPES = frozenset(
    {
        EventType.TASK_FAILED,
        EventType.TASK_BLOCKED,
        EventType.TASK_INTERRUPTED,
        EventType.APPROVAL_REQUESTED,
        EventType.INTEGRATION_CONFLICT,
        EventType.RELAY_FORWARDED,
        EventType.VENDOR_PAUSED,
    }
)
"""Events that wake the brain at once (6.1)."""

ORDINARY_TYPES = frozenset(
    {
        EventType.TASK_VERIFIED,
        EventType.TASK_DEFERRED,
        EventType.REVIEW_COMPLETED,
        EventType.INTEGRATION_MERGED,
        EventType.MAINLINE_MERGED,
        EventType.MAINLINE_MERGE_FAILED,
        EventType.JOB_FINISHED,
        EventType.PROPOSAL_MADE,
        EventType.APPROVAL_RESOLVED,
        EventType.BRANCH_HANDED_OVER,
        EventType.SEAT_TRANSFERRED,
        EventType.DECISION_SUPERSEDED,
        EventType.MISSION_COMPLETED,
        EventType.MISSION_ABANDONED,
        EventType.MISSION_WORK_FINISHED,
        EventType.UNATTENDED_DEFERRED,
        EventType.UNATTENDED_ENDED,
    }
)
"""Events worth telling the brain about, but not worth waking it for one by one."""

INFORMATIONAL_TYPES = frozenset(
    {
        EventType.BRANCH_HANDED_OVER,
        EventType.SEAT_TRANSFERRED,
        EventType.DECISION_SUPERSEDED,
        EventType.MISSION_COMPLETED,
        EventType.MISSION_ABANDONED,
    }
)
"""Relevant events that never wake a hosted brain on their own (T-045): they mostly follow what
the commander or the user just did. They ride along with the next wake or user message."""

WAKE_TYPES = (URGENT_TYPES | ORDINARY_TYPES) - INFORMATIONAL_TYPES
"""Relevant events that make a hosted brain act: it wakes once they have settled."""

MAX_LINES = 20
GLOBAL_TYPES = frozenset({EventType.VENDOR_PAUSED})
"""Events without a mission that every viewer sees."""

PROJECT_TYPES = frozenset({EventType.UNATTENDED_DEFERRED, EventType.UNATTENDED_ENDED})
"""Events of the project's unattended run: no mission, so a mission filter does not apply. A
hosted brain hears of them through the chat report instead (``chat.describe_source``), so only
a native session's ``orchestra wait`` counts them (T-061)."""


@dataclass(frozen=True, slots=True)
class Viewer:
    """Who asks. ``brain`` is ``None`` for the user's own entry (CLI, console)."""

    brain: tuple[Vendor, str] | None = None


def _is_own(event: Event, viewer: Viewer) -> bool:
    actor = event.actor
    return (
        viewer.brain is not None
        and isinstance(actor, BrainActor)
        and (actor.vendor, actor.session) == viewer.brain
    )


def _owns_branch(state: KernelState, event: Event, viewer: Viewer) -> bool:
    """Whether the viewer is the one a relay on the event's branch was forwarded to."""
    if viewer.brain is None:
        return True
    mission = state.missions.get(event.mission or "")
    if mission is None or event.branch is None:
        return False
    branch = mission.branches.get(event.branch)
    if branch is None:
        return False
    vendor, session = viewer.brain
    probe = BrainActor(vendor=vendor, session=session)
    if branch.owner is not None:
        return same_session(probe, branch.owner)
    return mission.seat is not None and same_session(probe, mission.seat.holder)


def is_grant(event: Event) -> bool:
    """A ``seat.transferred`` that hands a proposer the mission it proposed (T-047)."""
    return event.type is EventType.SEAT_TRANSFERRED and event.payload.get("approval") is not None


def is_unclaimed_proposal(
    event: Event, state: KernelState, vendor: Vendor, session_id: str
) -> bool:
    """A ``mission.created`` that this session proposed and that has no commander: the session
    commands another mission already, so it is told how the new one can be taken over (T-049)."""
    proposer = event.payload.get("proposer")
    if event.type is not EventType.MISSION_CREATED or not isinstance(proposer, dict):
        return False
    if proposer.get("harness") != vendor.value or proposer.get("session_key") != session_id:
        return False
    mission = state.missions.get(event.mission or "")
    if mission is None or mission.status is not MissionStatus.ACTIVE:
        return False
    me = BrainActor(vendor=vendor, session=session_id)
    return mission.seat is None or not same_session(me, mission.seat.holder)


def _is_project_approval(event: Event, state: KernelState) -> bool:
    """An approval of no mission (a night plan, a mission proposal): whoever waits on a mission
    still wants to hear that the user answered it (T-064). The questions a chat brain's CLI
    asks about a tool are not news to anyone else (T-079)."""
    if event.type not in (EventType.APPROVAL_REQUESTED, EventType.APPROVAL_RESOLVED):
        return False
    if event.mission is not None:
        return False
    found = state.approvals.get(str(event.payload.get("approval")))
    return not (found is not None and found.kind is ApprovalKind.TOOL_PERMISSION)


def is_self_start(event: Event) -> bool:
    """A self-run work order's workspace is ready (T-071): ``task.started`` that names it. It
    reaches the commander like any event of the others', but only when the commander did not
    just learn of it from its own ``task_dispatch`` (the wake drops what its own commands
    caused)."""
    return event.type is EventType.TASK_STARTED and bool(event.payload.get("worktree"))


def _is_tool_permission_card(event: Event, state: KernelState) -> bool:
    """An approval event of a ``tool_permission`` card: a chat brain's question about a tool."""
    if event.type not in (EventType.APPROVAL_REQUESTED, EventType.APPROVAL_RESOLVED):
        return False
    found = state.approvals.get(str(event.payload.get("approval")))
    return found is not None and found.kind is ApprovalKind.TOOL_PERMISSION


def is_relevant(
    event: Event, state: KernelState, viewer: Viewer, mission: MissionId | None
) -> bool:
    if (
        event.type not in URGENT_TYPES
        and event.type not in ORDINARY_TYPES
        and not is_self_start(event)
    ):
        return False
    if event.type is EventType.TASK_DEFERRED and event.payload.get("repeat"):
        return False  # the commander was told about this reason already
    if mission is not None and event.mission != mission and event.type not in GLOBAL_TYPES:
        return False
    if _is_own(event, viewer) or (
        # Only the user decides a chat brain's tool question (T-082): a model is not shown it.
        viewer.brain is not None and _is_tool_permission_card(event, state)
    ):
        return False
    if event.type is EventType.RELAY_FORWARDED:
        return _owns_branch(state, event, viewer)
    return True


def relevant_events(
    events: Iterable[Event], state: KernelState, viewer: Viewer, mission: MissionId | None
) -> list[Event]:
    return [e for e in events if is_relevant(e, state, viewer, mission)]


def is_wake_event(event: Event) -> bool:
    """Whether a relevant event makes a commander act (the rule of a hosted brain's wake and of
    a native session's ``orchestra wait``, T-061): a wake type, the grant of a proposed mission's
    seat, or a mission this session proposed and cannot command."""
    return (
        event.type in WAKE_TYPES
        or is_grant(event)
        or event.type is EventType.MISSION_CREATED
        or is_self_start(event)
    )


def native_relevant_events(
    events: Sequence[Event], state: KernelState, viewer: Viewer, mission: MissionId | None
) -> list[Event]:
    """What ``orchestra wait`` may return on: the relevant events plus the project-wide ones of
    the unattended run, whatever mission is asked for."""
    found = relevant_events(events, state, viewer, mission)
    if mission is None:
        return found
    seen = {e.seq for e in found}
    found.extend(
        e
        for e in events
        if e.seq not in seen
        and not _is_own(e, viewer)
        and (e.type in PROJECT_TYPES or _is_project_approval(e, state))
    )
    found.sort(key=lambda e: e.seq)
    return found


@dataclass(frozen=True, slots=True)
class WakeDecision:
    ready: bool
    """Return to the caller now."""
    wait: timedelta | None = None
    """When not ready: how long until the oldest ordinary event leaves the window; ``None`` if
    nothing is pending."""


# A task in one of these states will still produce events without anyone acting on it.
IN_FLIGHT = frozenset(
    {
        TaskStatus.SUBMITTED,
        TaskStatus.QUEUED,
        TaskStatus.WAITING_DEPS,
        TaskStatus.READY,
        TaskStatus.DISPATCHED,
        TaskStatus.ACCEPTED,
        TaskStatus.RUNNING,
        TaskStatus.REPORTED,
        TaskStatus.VERIFYING,
    }
)


def is_quiet(state: KernelState, mission: MissionId | None) -> bool:
    """Whether no task of ``mission`` (all missions when ``None``) is still on its way: none in
    flight and no requested merge outstanding. Then nothing more is coming without the
    commander, so batching ordinary events would only make it wait (CHT-10)."""
    for task in state.tasks.values():
        if mission is not None and task.spec.mission != mission:
            continue
        if task.status in IN_FLIGHT or task.integration is IntegrationStatus.REQUESTED:
            return False
    return True


def decide_wake(
    relevant: Sequence[Event], now: datetime, window: timedelta, *, quiet: bool = False
) -> WakeDecision:
    """Whether a long poll returns now (CHT-10).

    Any urgent event: yes. Otherwise yes when the oldest unseen ordinary event is at least
    ``window`` old, or when the mission is ``quiet`` (no task still on its way), and no (with
    the time left) before that.
    """
    if not relevant:
        return WakeDecision(ready=False)
    if quiet or any(e.type in URGENT_TYPES for e in relevant):
        return WakeDecision(ready=True)
    due = min(e.ts for e in relevant) + window
    if now >= due:
        return WakeDecision(ready=True)
    return WakeDecision(ready=False, wait=due - now)


def _completion_note(payload: dict[str, Any]) -> str:
    note = ""
    for key, label in (("withdrawn", "撤回的工单"), ("closed_approvals", "已关闭的审批")):
        found = payload.get(key)
        if found:
            note += f"; {label}: {', '.join(str(item) for item in found)}"
    return note


_FINDING_CHARS = 300
_MAX_FINDINGS = 8


def _review_line(event: Event, subject: str) -> str:
    """The conclusion of an advisory review, with what it found (REV-02, T-063)."""
    payload = event.payload
    verdict = payload.get("verdict")
    head = (
        f"#{event.seq} 参考评审(由 {payload.get('review_task')} 完成)对{subject or ' 工单'}的意见: "
        + ("没有发现问题" if verdict == "approve" else "认为有问题")
        + "; 这只是意见, 工单状态不变, 由你决定是否处理"
    )
    found = payload.get("findings")
    if not isinstance(found, list) or not found:
        return head
    lines: list[str] = []
    for item in cast("list[Any]", found)[:_MAX_FINDINGS]:
        try:
            text = ReviewFinding.model_validate(item).render()
        except ValueError:
            text = str(item)
        lines.append(text if len(text) <= _FINDING_CHARS else text[: _FINDING_CHARS - 3] + "...")
    more = len(cast("list[Any]", found)) - len(lines)
    tail = f" (另有 {more} 条)" if more > 0 else ""
    return head + ". 发现: " + " | ".join(lines) + tail


def describe_event(event: Event) -> str:  # noqa: PLR0911, PLR0912 - one line per event type
    """One short line for an event; a relayed text is never shortened (AUT-06)."""
    payload = event.payload
    where = event.branch or event.mission or ""
    task = payload.get("task")
    subject = f" {task}" if isinstance(task, str) else ""
    match event.type:
        case EventType.RELAY_FORWARDED:
            return (
                f"#{event.seq} relay for {where} from {payload.get('source_entry')}: "
                f"{payload.get('text')}"
            )
        case EventType.PROPOSAL_MADE:
            text = " ".join(str(payload.get("text")).split())
            excerpt = text if len(text) <= 200 else text[:197] + "..."
            return f"#{event.seq} proposal from {describe_actor(event.actor)}: {excerpt}"
        case EventType.APPROVAL_REQUESTED:
            return (
                f"#{event.seq} approval {payload.get('approval')} wanted: {payload.get('question')}"
            )
        case EventType.MAINLINE_MERGED:
            return (
                f"#{event.seq} {payload.get('mission')} 的集成分支已合入主线 "
                f"{payload.get('mainline')} ({str(payload.get('commit'))[:8]}), 审批 "
                f"{payload.get('approval')} 已用掉; 现在可以派发依赖它的新工单"
            )
        case EventType.MAINLINE_MERGE_FAILED:
            return (
                f"#{event.seq} 合并 {payload.get('mission')} 到主线没有完成, 主线保持原样 "
                f"(审批 {payload.get('approval')} 仍可再用): {payload.get('reason')}"
            )
        case EventType.TASK_BLOCKED:
            questions = payload.get("questions")
            asked = "; ".join(str(q) for q in questions) if isinstance(questions, list) else ""
            return f"#{event.seq}{subject} is blocked and asks: {asked}"
        case EventType.TASK_FAILED | EventType.INTEGRATION_CONFLICT:
            detail = payload.get("reason") or payload.get("files") or ""
            return f"#{event.seq} {event.type}{subject}: {detail}"
        case EventType.TASK_INTERRUPTED:
            detail = payload.get("detail")
            suffix = f": {detail}" if isinstance(detail, str) and detail else ""
            return f"#{event.seq}{subject} was interrupted ({payload.get('reason')}){suffix}"
        case EventType.REVIEW_COMPLETED:
            return _review_line(event, subject)
        case EventType.MISSION_COMPLETED:
            return f"#{event.seq} {event.type} {where}{_completion_note(payload)}"
        case EventType.TASK_STARTED:
            return (
                f"#{event.seq}{subject} 轮到你自己动手: 工作区 {payload.get('worktree')} 已备好, "
                "在里面用 Edit/Write 改文件(用绝对路径), 改完调用 task_deliver 交付"
            )
        case EventType.TASK_DEFERRED:
            return f"#{event.seq}{subject} was deferred and is not running: {payload.get('reason')}"
        case EventType.MISSION_WORK_FINISHED:
            return f"#{event.seq} {event.mission} 的工单全部结束, 向用户汇报结果"
        case EventType.MISSION_CREATED:
            return (
                f"#{event.seq} 你提议的任务 {event.mission} 已建好, 现在没有总指挥(本对话已在"
                f"指挥其他任务); 新开一个对话说'接手 {event.mission}'即可"
            )
        case EventType.SEAT_TRANSFERRED if is_grant(event):
            return (
                f"#{event.seq} 你的提议已批准 ({payload.get('approval')}), 你现在是 "
                f"{event.mission} 的总指挥, 席位已交给你"
            )
        case EventType.UNATTENDED_ENDED:
            return f"#{event.seq} 无人值守运行已结束 ({payload.get('reason')}), 早报见下"
        case EventType.UNATTENDED_DEFERRED:
            return f"#{event.seq} 无人值守运行搁置了一件事到早上 ({payload.get('kind')})"
        case EventType.VENDOR_PAUSED:
            return (
                f"#{event.seq} {payload.get('vendor')} hit its usage limit until "
                f"{payload.get('until')}"
            )
        case _:
            return f"#{event.seq} {event.type}{subject}"


def _morning_report(relevant: Sequence[Event], state: KernelState | None) -> str | None:
    """The morning report of the run whose end is the last ``unattended.ended`` in ``relevant``."""
    ends = [e for e in relevant if e.type is EventType.UNATTENDED_ENDED]
    if state is None or not ends:
        return None
    ended = UnattendedEnded.model_validate(ends[-1].payload)
    run = state.unattended
    if run is None or run.approval != ended.approval:
        return None
    return morning_report(run, ended, state)


def summarize(
    after: int, latest_seq: int, relevant: Sequence[Event], state: KernelState | None = None
) -> PendingSummary:
    """The :class:`PendingSummary` of ``relevant`` events, all of them up to ``latest_seq``.

    With ``state``, the end of an unattended run brings its morning report along.
    """
    lines = [describe_event(e) for e in relevant]
    if len(lines) > MAX_LINES:
        extra = len(lines) - (MAX_LINES - 1)
        lines = [*lines[: MAX_LINES - 1], f"... and {extra} more events"]
    tasks = _unique(
        str(e.payload["task"]) for e in relevant if isinstance(e.payload.get("task"), str)
    )
    missions = _unique(e.mission for e in relevant if e.mission)
    return PendingSummary(
        after=after,
        latest_seq=latest_seq,
        count=len(relevant),
        urgent=any(e.type in URGENT_TYPES for e in relevant),
        lines=tuple(lines),
        tasks=tasks,
        missions=missions,
        kinds=_unique(e.type.value for e in relevant),
        morning_report=_morning_report(relevant, state),
    )


def _unique(items: Iterable[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(items))


class WakeHub:
    """Wakes long polls when the kernel commits an event.

    A waiter takes :meth:`current` *before* it reads the log and waits on it afterwards, so an
    event committed in between is never missed.
    """

    def __init__(self) -> None:
        self._changed = asyncio.Event()

    def current(self) -> asyncio.Event:
        return self._changed

    async def on_event(self, _event: Event, _state: KernelState) -> None:
        """Kernel listener."""
        previous, self._changed = self._changed, asyncio.Event()
        previous.set()
