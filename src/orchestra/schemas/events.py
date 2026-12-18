"""Event envelope and event type catalog (architecture.md 4.2 and 4.3).

The event log is the single source of truth (ADR-03). One command produces exactly one event
(ADR-04), so anything a command changes must fit in that event's payload.

``payload`` stays a plain JSON object in the envelope; typed payload models live in
:mod:`orchestra.schemas.payloads` and are checked by the reducer.
"""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import AwareDatetime, Field, JsonValue

from orchestra.schemas.common import (
    BranchId,
    EventId,
    FrozenModel,
    MissionId,
    TaskId,
    Vendor,
)

ENVELOPE_VERSION = 1
"""Bump when the envelope itself changes shape; readers must handle every older version."""


class EventType(StrEnum):
    """Every event the kernel may write. Adding one is a design change (architecture.md 4.3)."""

    # Missions
    MISSION_CREATED = "mission.created"
    MISSION_UPDATED = "mission.updated"
    MISSION_ACTIVATED = "mission.activated"
    MISSION_PAUSED = "mission.paused"
    MISSION_COMPLETED = "mission.completed"
    MISSION_REOPENED = "mission.reopened"
    MISSION_ABANDONED = "mission.abandoned"
    MISSION_WORK_FINISHED = "mission.work_finished"
    # Seats and branches
    SEAT_CLAIMED = "seat.claimed"
    SEAT_RELEASED = "seat.released"
    SEAT_TRANSFERRED = "seat.transferred"
    BRANCH_CREATED = "branch.created"
    BRANCH_COMPLETED = "branch.completed"
    BRANCH_REOPENED = "branch.reopened"
    BRANCH_HANDED_OVER = "branch.handed_over"
    RELAY_FORWARDED = "relay.forwarded"
    PROPOSAL_MADE = "proposal.made"
    # Tasks (work orders)
    TASK_SUBMITTED = "task.submitted"
    TASK_REJECTED = "task.rejected"
    TASK_QUEUED = "task.queued"
    TASK_READY = "task.ready"
    TASK_DEFERRED = "task.deferred"
    TASK_DISPATCHED = "task.dispatched"
    TASK_ACCEPTED = "task.accepted"
    TASK_STARTED = "task.started"
    TASK_DELIVERED = "task.delivered"
    TASK_PROGRESS = "task.progress"
    TASK_REPORTED = "task.reported"
    TASK_CHECKS_COMPLETED = "task.checks_completed"
    TASK_VERIFIED = "task.verified"
    TASK_FAILED = "task.failed"
    TASK_BLOCKED = "task.blocked"
    TASK_ANSWERED = "task.answered"
    TASK_STEERED = "task.steered"
    TASK_INTERRUPTED = "task.interrupted"
    TASK_CANCELLED = "task.cancelled"
    TASK_COST_ATTRIBUTED = "task.cost_attributed"
    TASK_REWORK_FLAGGED = "task.rework_flagged"
    # Review and integration
    REVIEW_REQUESTED = "review.requested"
    REVIEW_COMPLETED = "review.completed"
    INTEGRATION_REQUESTED = "integration.requested"
    INTEGRATION_MERGED = "integration.merged"
    INTEGRATION_CONFLICT = "integration.conflict"
    MAINLINE_MERGE_REQUESTED = "mainline.merge_requested"
    MAINLINE_MERGED = "mainline.merged"
    MAINLINE_MERGE_FAILED = "mainline.merge_failed"
    # Background jobs
    JOB_STARTED = "job.started"
    JOB_FINISHED = "job.finished"
    JOB_REATTACHED = "job.reattached"
    # Decisions and approvals
    DECISION_RECORDED = "decision.recorded"
    DECISION_SUPERSEDED = "decision.superseded"
    APPROVAL_REQUESTED = "approval.requested"
    APPROVAL_RESOLVED = "approval.resolved"
    USER_UTTERANCE = "user.utterance"
    # Quota
    QUOTA_SNAPSHOT = "quota.snapshot"
    VENDOR_PAUSED = "vendor.paused"
    VENDOR_RESUMED = "vendor.resumed"
    # Group chat
    CHAT_THREAD_CREATED = "chat.thread_created"
    CHAT_THREAD_RENAMED = "chat.thread_renamed"
    CHAT_THREAD_HIDDEN = "chat.thread_hidden"
    CHAT_MESSAGE = "chat.message"
    CHAT_DELIVERED = "chat.delivered"
    CHAT_PROGRESS = "chat.progress"
    CHAT_REVEALED = "chat.revealed"
    BRAIN_CONFIGURED = "brain.configured"
    BRAIN_SESSION_STARTED = "brain.session_started"
    BRAIN_WAKE_MOVED = "brain.wake_moved"
    BRAIN_TURN_USAGE = "brain.turn_usage"
    BRAIN_TURN_STOPPED = "brain.turn_stopped"
    # System
    KERNEL_STARTED = "kernel.started"
    KERNEL_RECOVERED = "kernel.recovered"
    TIMER_FIRED = "timer.fired"
    COMMAND_REJECTED = "command.rejected"
    CONFIG_CHANGED = "config.changed"
    NOTIFY_SENT = "notify.sent"
    PLAN_UPDATED = "plan.updated"
    PLAN_MODIFIED_OUTSIDE = "plan.modified_outside"
    KNOWLEDGE_WRITTEN = "knowledge.written"
    MISSION_DOC_WRITTEN = "mission.doc_written"
    PROJECT_AUTONOMY_SET = "project.autonomy_set"
    PROJECT_RESERVE_SET = "project.reserve_set"
    SCOREBOARD_ITEM_ADDED = "scoreboard.item_added"
    SCOREBOARD_ITEM_UPDATED = "scoreboard.item_updated"
    SCOREBOARD_ITEM_REMOVED = "scoreboard.item_removed"
    UNATTENDED_PLANNED = "unattended.planned"
    UNATTENDED_STARTED = "unattended.started"
    UNATTENDED_BUDGET_CHANGED = "unattended.budget_changed"
    UNATTENDED_DEFERRED = "unattended.deferred"
    UNATTENDED_DRAFT_DROPPED = "unattended.draft_dropped"
    UNATTENDED_ENDED = "unattended.ended"
    PRESENCE_SET = "presence.set"
    TOOL_PERMISSION_DEFERRED = "tool_permission.deferred"
    TOOL_PERMISSION_NOTIFIED = "tool_permission.notified"
    TOOL_PERMISSION_REUSE_GRANTED = "tool_permission.reuse_granted"
    TOOL_PERMISSION_REUSED = "tool_permission.reused"
    # Personal requests (T-093): ids, statuses and lengths only, never the text
    ASK_ACCEPTED = "ask.accepted"
    ASK_STARTED = "ask.started"
    ASK_PROGRESS = "ask.progress"
    ASK_CANCEL_REQUESTED = "ask.cancel_requested"
    ASK_FINISHED = "ask.finished"
    ASK_DELIVERED = "ask.delivered"
    # Personal Console V2 (architecture 13.4): ids, enums, counts, times and native session
    # ids only; texts, titles, paths and approval details stay in the private store
    CONSOLE_PROJECT_SAVED = "console.project_saved"
    CONSOLE_CONVERSATION_SAVED = "console.conversation_saved"
    CONSOLE_MEMBER_SAVED = "console.member_saved"
    CONSOLE_MEMBER_REMOVED = "console.member_removed"
    CONSOLE_MESSAGE_POSTED = "console.message_posted"
    CONSOLE_DELEGATION_NOTICED = "console.delegation_noticed"
    CONSOLE_SESSION_BOUND = "console.session_bound"
    CONSOLE_SESSION_RELEASED = "console.session_released"
    CONSOLE_TURN_DISPATCHED = "console.turn_dispatched"
    CONSOLE_TURN_STARTED = "console.turn_started"
    CONSOLE_TURN_PROGRESS = "console.turn_progress"
    CONSOLE_INTERJECTED = "console.interjected"
    CONSOLE_STOP_REQUESTED = "console.stop_requested"
    CONSOLE_TURN_ENDED = "console.turn_ended"
    CONSOLE_HISTORY_RESET = "console.history_reset"
    CONSOLE_ROUND_REVEALED = "console.round_revealed"
    CONSOLE_APPROVAL_OPENED = "console.approval_opened"
    CONSOLE_APPROVAL_CLOSED = "console.approval_closed"
    CONSOLE_APPROVAL_MODE_SET = "console.approval_mode_set"


# ---------------------------------------------------------------------------- actors


class UserActor(FrozenModel):
    """The user, through one entry (``console``, or a native session such as ``claude-code``)."""

    kind: Literal["user"] = "user"
    entry: Annotated[str, Field(min_length=1)]


class BrainActor(FrozenModel):
    """A brain (Claude or Gemini) acting through a session, possibly holding a seat."""

    kind: Literal["brain"] = "brain"
    vendor: Vendor
    session: Annotated[str, Field(min_length=1)]
    seat: str | None = None


class WorkerActor(FrozenModel):
    """An executor working on one task."""

    kind: Literal["worker"] = "worker"
    task: TaskId


class KernelActor(FrozenModel):
    """The kernel itself: scheduler, effects, timers, recovery."""

    kind: Literal["kernel"] = "kernel"


Actor = Annotated[
    UserActor | BrainActor | WorkerActor | KernelActor,
    Field(discriminator="kind"),
]


# ---------------------------------------------------------------------------- envelope


class EventDraft(FrozenModel):
    """What a command hands to the store. The store adds ``seq``, ``id`` and ``ts``."""

    type: EventType
    actor: Actor
    mission: MissionId | None = None
    branch: BranchId | None = None
    causation: EventId | None = None
    """The event that led to this one, if any (for tracing cascades)."""
    payload: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])


class Event(FrozenModel):
    """One committed line of ``events.jsonl``.

    ``ts`` is for records and display only. Scheduling never reads it: time enters the system
    as ``timer.fired`` events, so replay is deterministic (ADR-08).
    """

    v: Literal[1] = ENVELOPE_VERSION
    seq: Annotated[int, Field(ge=1)]
    id: EventId
    ts: AwareDatetime
    type: EventType
    actor: Actor
    mission: MissionId | None = None
    branch: BranchId | None = None
    causation: EventId | None = None
    payload: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])

    @classmethod
    def commit(cls, draft: EventDraft, *, seq: int, id: str, ts: AwareDatetime) -> "Event":  # noqa: A002
        """Build the committed form of ``draft``."""
        return cls(
            seq=seq,
            id=id,
            ts=ts,
            type=draft.type,
            actor=draft.actor,
            mission=draft.mission,
            branch=draft.branch,
            causation=draft.causation,
            payload=draft.payload,
        )
