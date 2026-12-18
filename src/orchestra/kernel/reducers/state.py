"""The kernel's state: projections of the event log (architecture.md 3.2).

Every model is frozen. The reducer never mutates a state; it builds a new one, copying the
tables it changes and sharing the rest. Tables are plain dicts so the whole state serializes
to JSON for snapshots; treat them as read-only.
"""

from enum import StrEnum
from typing import Literal

from pydantic import AwareDatetime, Field

from orchestra.schemas.checks import ChecksReport
from orchestra.schemas.common import (
    ApprovalId,
    BranchId,
    DecisionId,
    FrozenModel,
    JobId,
    MissionId,
    TaskId,
    Vendor,
)
from orchestra.schemas.config import ReservePctConfig
from orchestra.schemas.console import (
    DEFAULT_APPROVAL_MODE,
    ApprovalMode,
    ApprovalOutcome,
    ApprovalRef,
    AskParent,
    ConversationId,
    MemberId,
    MessageId,
    ProjectId,
    RoundMode,
    SteerResult,
    TurnEndReason,
    TurnId,
    TurnOutcome,
    TurnPhase,
)
from orchestra.schemas.console import ApprovalKind as ConsoleApprovalKind
from orchestra.schemas.decision import DecisionRecord
from orchestra.schemas.events import BrainActor
from orchestra.schemas.mission import MissionProposalSpec, MissionSpec, ScoreboardItem
from orchestra.schemas.payloads import (
    DEFAULT_THREAD_ID,
    DEFAULT_THREAD_TITLE,
    ApprovalKind,
    AutonomyLevel,
    BothMode,
    ChatMember,
    ConversionSample,
    InterruptReason,
    MissionLifecycleProposal,
    NightBudgetProposal,
    QuotaWindowReading,
    RepoInitProposal,
    SeatTransferProposal,
    SessionIdentity,
    ThreadId,
    ToolPermissionDeferredReason,
    ToolPermissionRequest,
    UnattendedDeferralKind,
    UnattendedEndReason,
    UnattendedStatus,
    UserConsent,
)
from orchestra.schemas.personal import (
    AskId,
    AskSource,
    AskStatus,
    DeniedAction,
    ModelReport,
)
from orchestra.schemas.report import DeliveryAudit, WorkerReport
from orchestra.schemas.review import ReviewFinding
from orchestra.schemas.spec import DecisionRef, TaskSpec, TaskSubmission

STATE_VERSION = 46
"""Shape of :class:`KernelState`. Bump on any change to these models; snapshots written with
another version are discarded and the log is replayed from the start.

Version 2 adds ``TaskRecord.attempt_log`` (WP2.7). It is bumped, not merely defaulted: the log
holds what the new field needs, so one replay fills it for tasks that were already running and
a snapshot of version 1 would leave their history empty.

Version 3 adds ``TaskRecord.review_task``, ``review_round`` and ``review_findings`` (WP2.8). A
replay rebuilds them from ``review.requested`` and ``review.completed``; a version 2 snapshot
would show tasks that were mid-review with no round count, so the review limit would restart.

Version 4 adds ``TaskRecord.auto_retries`` and ``retry_note`` and ``AttemptRecord.retry``
(WP2.10). A replay rebuilds them from ``task.ready``; a version 3 snapshot would let a task that
was already retried automatically be retried again.

Version 5 adds ``TaskRecord.integration``, ``merge_commit``, ``conflict_files``,
``conflict_task`` and ``integration_note`` (WP2.13). A replay rebuilds them from the
``integration.*`` events; a version 4 snapshot would show every merged task as never merged, so
downstream tasks would wait for a merge that already happened.

Version 6 adds ``TaskRecord.pending_steers`` and ``ApprovalState.mission_update`` (WP3.3, WP3.5).
A replay rebuilds them from ``task.steered`` and ``approval.requested``; a version 5 snapshot
would lose steering notes that were waiting for the next turn.

Version 7 adds ``KernelState.chat`` (WP4.5): the group chat's rounds, delivery cursors, message
counter and the source events already reported. A replay rebuilds it from the ``chat.*`` events;
a version 6 snapshot would have no cursors, so every brain would be sent the whole chat again,
and would report events a second time.

Version 8 adds ``ChatState.brains`` (WP4.4): each chat brain's chosen model and effort and the
session id the kernel resumes. A replay rebuilds it from ``brain.configured`` and
``brain.session_started``; a version 7 snapshot would forget the session ids, and a restarted
kernel would open fresh sessions instead of resuming the brains' own.

Version 9 adds ``ChatRound.interjections`` and ``BrainRecord.wake_cursors`` (T-038), and a brain
session that replaces another now takes over the seats the old one held. A replay rebuilds them
from ``chat.message``, ``brain.wake_moved`` and ``brain.session_started``; a version 8 snapshot
would let a brain answer a round without the messages the user added to it, would forget where
the wakes stopped, and would leave a seat with a session that no longer exists.

Version 10 adds mission proposal approvals (PRJ-02a): ``ApprovalState.mission`` is nullable,
and ``ApprovalState.proposed_mission`` and ``budget_warnings`` are added. A replay rebuilds them
from ``approval.requested``.

Version 11 adds multi-thread group chat (CHT-11) and seat transfer approvals (CHT-12):
``ChatState.threads``, per-thread ``BrainRecord.sessions``, and ``ApprovalState.seat_transfer``.
A replay rebuilds them from ``chat.*``, ``brain.*``, and ``approval.requested``.

Version 12 removes ``MissionStatus.ABANDONED`` and adds ``BranchState.status`` (PRJ-05, PRJ-08):
legacy ``mission.abandoned`` replays as ``completed`` and existing branches replay as ``active``.

Version 13 adds ``ChatThreadRecord.hidden`` (T-044, CHT-11): ``chat.thread_hidden`` hides a
conversation and ``chat.thread_renamed`` changes its title. A replay rebuilds both; a version 12
snapshot would show every deleted conversation again.

Version 14 adds ``TaskRecord.effort`` (T-044): the thinking effort of the latest dispatch, shown
on the work-order card. A replay rebuilds it from ``task.dispatched``; a version 13 snapshot
would show dispatched work orders without it.

Version 16 adds ``BranchState.closed_with_mission``, ``ApprovalState.proposer`` and
``TaskRecord.last_deferred_reason`` (T-047), and ``KernelState.autonomy`` and
``ApprovalState.mission_lifecycle`` (T-048). A replay rebuilds them from ``mission.completed``,
``approval.requested``, ``task.deferred`` and ``project.autonomy_set``; a version 15 snapshot
would not restore the branches that completing a mission closed when it is reopened, would
not know who proposed a mission, would wake the commander again for a deferral it had been
told about, and would lose the autonomy mode and lifecycle approvals.

Version 18 adds ``BrainSessionRecord.session_instructions`` (T-050). A replay rebuilds it from
``brain.session_started``; a version 17 snapshot would resume a brain's old session although
its instructions had changed.

Version 19 adds ``KernelState.reserve`` and ``TaskRecord.reserve`` (T-051). A replay rebuilds
them from ``project.reserve_set`` and ``task.submitted``; a version 18 snapshot would forget the
reserve the user set and would judge existing work orders by the wrong one.

Version 20 adds ``MissionState.scoreboard`` and ``scoreboard_counter`` (T-052). A replay rebuilds
them from the ``scoreboard.*`` events; a version 19 snapshot has no checklist to restore and an
empty one is what it would resume with, so it is replaced like any other old snapshot.

Version 21 adds ``KernelState.unattended`` (T-054a). A replay rebuilds it from the
``unattended.*`` events and the resolution of the night-plan approval; a version 20 snapshot
has no run to restore, so it is replaced like any other old snapshot.

Version 22 adds ``UnattendedRun.baseline`` and ``ApprovalState.night_budget`` (T-054b). A replay
rebuilds them from ``unattended.started``, ``unattended.budget_changed`` and the night-budget
cards; a version 21 snapshot would not know what a run began with, so it is replaced.

Version 23 adds ``UnattendedRun.deferred`` (T-055). A replay rebuilds it from the
``unattended.deferred`` events; a version 22 snapshot has no list of what was put off until
morning, so it is replaced.

Version 24 adds ``UnattendedRun.end_reason`` (T-056b). A replay rebuilds it from the
``unattended.ended`` event; a version 23 snapshot of an ended run would lack it, so it is
replaced.

Version 25 adds ``TaskRecord.first_verified`` (T-058). A replay rebuilds it from the first
``task.checks_completed`` of each task; a version 24 snapshot would show every task as never
verified, so the per-task statistics would be wrong, and it is replaced.

Version 26 adds ``UnattendedRun.budget_changes`` (T-059). A replay rebuilds it from the
``unattended.budget_changed`` events of an active run; a version 25 snapshot would leave the
morning report without the changes, so it is replaced.

Version 27 adds ``TaskRecord.failures`` (T-059). A replay rebuilds it from ``task.failed``,
``task.interrupted`` and ``task.submitted``; a version 26 snapshot would escalate by dispatches
again, so it is replaced.

Version 28 adds ``UnattendedRun.drafts``, ``selected``, ``submitted`` and ``dropped`` (T-060):
the work order drafts of a plan, the ones the user approved, and what became of each. A replay
rebuilds them from ``unattended.planned``, ``approval.resolved``, ``task.submitted`` and
``unattended.draft_dropped``; a version 27 snapshot would not know a plan's drafts, so a restart
could submit them again or never.

Version 29 adds ``UnattendedRun.thread`` (T-062): the conversation that proposed the plan. A
replay rebuilds it from ``unattended.planned``; a version 28 snapshot would send the morning
report to the default conversation, so it is replaced.

Version 30 adds ``UnattendedRun.duration_minutes`` (T-064): a plan written as a duration runs that
long from the user's approval. A replay rebuilds it from ``unattended.planned`` and the end time
from ``approval.resolved``; a version 29 snapshot would keep the end time of the moment the plan
was made, so it is replaced.

Version 31 adds ``JobState.cwd`` (T-066): the directory a background job runs in, told to the
work order that its end releases. A replay rebuilds it from ``job.started``; a version 30 snapshot
would give that work order no place to read the output from, so it is replaced.

Version 32 adds ``ApprovalState.merge_mission``, ``merge_status``, ``merge_commit`` and
``merge_note`` (T-069): which integration branch a ``merge_main`` approval is for and whether it
was used. A replay rebuilds them from ``approval.requested`` and the ``mainline.*`` events; a
version 31 snapshot would let an approval that was already used merge a second time, so it is
replaced.

Version 34 adds ``TaskRecord.escalations`` (T-072) and ``DeliveryAudit.discarded`` (T-072). A
replay rebuilds the first from the ``task.ready`` events of user retries that asked to escalate
(model choice no longer follows ``failures``) and the second from ``task.checks_completed``; a
version 33 snapshot would dispatch retries one rung too low and lose the discarded files, so it
is replaced.

Version 35 adds ``BrainRecord.overrides`` (T-075): a brain's model and effort chosen for one
conversation. A replay rebuilds it from the ``brain.configured`` events that carry a ``thread``
(``reset`` removes the entry); events written before T-075 have none and replay as the project
default, as they always did. It also fills ``ApprovalState.proposer`` for the requests to reopen
or activate a mission, from ``approval.requested``. A version 34 snapshot would show every
conversation on the default and start its sessions under it, and would not know who to make the
commander when such a request is approved, so it is replaced.

Version 36 adds ``KernelState.away``, ``ApprovalState.tool_permission``, ``deferred`` and
``notified`` (T-079). A replay rebuilds them from ``presence.set`` and the user's chat messages,
``approval.requested`` of a ``tool_permission`` and the ``tool_permission.*`` events; a version
35 snapshot would forget that the user was away and which questions about a tool were left
unanswered, so it is replaced.

Version 38 adds ``UnattendedRun.end_spent`` and ``end_started`` (T-082). A replay rebuilds them
from ``unattended.ended`` so that the morning report of an ended run can be written again from
the state, for ``mission_status`` and ``orchestra status``. A version 37 snapshot would have lost
what the run spent, so it is replaced.

Version 39 adds ``TaskCost.quota_by_vendor`` and ``TaskRecord.ran_on`` (T-096): what a work
order spent of each vendor's weekly quota, and every vendor it was dispatched to. A replay
rebuilds them from ``task.cost_attributed``, which always named its vendor, and
``task.dispatched``. A version 38 snapshot only had the total, which the budget then counted
against the vendor of the latest dispatch, so a reroute moved the spending; it is replaced.

``KernelState.asks`` and ``ask_keys`` (T-093, the personal requests) came without a bump: no log
written before them holds an ``ask.*`` event, so the empty default of an older snapshot is exact
and a replay is not needed. ``AskRecord.continue_from`` (T-106) came the same way: no request
accepted before it continued a session, so its ``None`` default is exact. ``notified_at`` and
``delivered_at`` (T-121) too: no log written before them holds an ``ask.delivered`` event.

Version 41 adds ``KernelState.console`` and ``AskRecord.parent`` (Console V2, T-127). No older
log holds a ``console.*`` event or a ``parent``, so the defaults would be exact; the version is
bumped anyway (architecture 13.4) so that a snapshot written by this version is never read by an
older one as if it knew the console, and so that one full replay proves the console state is
rebuilt from the log alone.

Version 42 adds ``ConsoleState.approval_default`` and ``ConsoleConversation.approval`` (T-158).
No older log holds a ``console.approval_mode_set`` event, so the defaults (global ``auto``, every
conversation following it) are exact; the version is bumped so that an older reader never takes
a snapshot of this one as if it knew the setting.

Version 43 adds ``ConsoleMember.removed`` (T-179). No older log holds a
``console.member_removed`` event, so the ``False`` default is exact; the version is bumped so
that an older reader never takes a removed member of a newer snapshot for a live one.

Version 45 adds ``AskRecord.wake`` and ``AskRecord.notice``, ``ConsoleMember.wake_held`` and
``ConsoleMessage.asks`` (T-181). Replaying an older log leaves ``wake`` false, so no request
accepted before the upgrade is handed back by the console; the version is bumped so that an
older reader never takes a newer snapshot for one that knew delegation notices."""


# ---------------------------------------------------------------------------- missions


class MissionStatus(StrEnum):
    """PRJ-05: a mission is ``active`` until the user completes it. ``draft`` and ``paused`` are
    legacy: no command makes them since T-049, but old logs hold them and replay unchanged."""

    DRAFT = "draft"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"


class BranchStatus(StrEnum):
    """PRJ-08: active -> completed (reopenable to active)."""

    ACTIVE = "active"
    COMPLETED = "completed"


class Seat(FrozenModel):
    """The mission's command seat (AUT-01, 3.8)."""

    holder: SessionIdentity
    token_sha256: str
    since_seq: int


class BranchState(FrozenModel):
    id: BranchId
    title: str
    status: BranchStatus = BranchStatus.ACTIVE
    owner: SessionIdentity | None = None
    """``None``: the branch belongs to whoever holds the seat (AUT-04)."""
    handover_quote: str | None = None
    closed_with_mission: bool = False
    """Completing the mission closed this branch (it was still open); reopening the mission
    opens it again. A branch the commander completed itself stays completed (T-047)."""


class MissionState(FrozenModel):
    spec: MissionSpec
    status: MissionStatus
    seat: Seat | None = None
    branches: dict[BranchId, BranchState] = Field(default_factory=dict[BranchId, BranchState])
    activated_seq: int = 0
    """Sequence number of the event that made the mission active (0: never activated). Active
    missions are listed in this order (T-049)."""
    scoreboard: tuple[ScoreboardItem, ...] = ()
    """The progress checklist the commander keeps (T-052)."""
    scoreboard_counter: int = 0
    """Entries ever added; the next id is ``s<counter + 1>``, so a removed id is never reused."""


# ---------------------------------------------------------------------------- tasks


class TaskStatus(StrEnum):
    """Work order states, exactly those of architecture.md 4.6."""

    SUBMITTED = "submitted"
    REJECTED = "rejected"
    QUEUED = "queued"
    WAITING_DEPS = "waiting_deps"
    READY = "ready"
    DISPATCHED = "dispatched"
    ACCEPTED = "accepted"
    RUNNING = "running"
    PAUSED_QUOTA = "paused_quota"
    INTERRUPTED = "interrupted"
    REPORTED = "reported"
    BLOCKED = "blocked"
    VERIFYING = "verifying"
    VERIFIED = "verified"
    FAILED = "failed"
    CANCELLED = "cancelled"


class IntegrationStatus(StrEnum):
    """Where a verified task stands on its way into the integration branch (REV-03, REV-04)."""

    REQUESTED = "requested"
    MERGED = "merged"
    CONFLICT = "conflict"


class AttemptOutcome(StrEnum):
    """How one dispatch of a task went."""

    RUNNING = "running"
    REPORTED = "reported"
    FAILED = "failed"
    INTERRUPTED = "interrupted"


class AttemptRecord(FrozenModel):
    """One dispatch of a task, built from its events (TSK-09).

    Times come from fields the kernel stamps from its injected clock, never from the reducer.
    Anything the log did not carry stays ``None``, and the session reuse rule then opens a new
    session instead of guessing.
    """

    number: int
    """The task's attempt counter at dispatch (1 for the first)."""
    vendor: Vendor
    model: str
    started_at: AwareDatetime | None = None
    ended_at: AwareDatetime | None = None
    """When the executor's turn ended; set by the first ending event only."""
    session: str | None = None
    """The conversation id the driver confirmed; ``None`` if it never did."""
    context_tokens: int | None = None
    """Approximate context size: the input tokens (cache included) the driver reported."""
    outcome: AttemptOutcome = AttemptOutcome.RUNNING
    detail: str = ""
    """Why the attempt failed or was interrupted."""
    note: str | None = None
    """Excerpt of the attempt's ``attempt.md``."""
    questions: tuple[str, ...] = ()
    answer: str | None = None
    """The answer given after this attempt's questions (TSK-08)."""
    retry: str | None = None
    """Why this attempt was started as a retry; ``None`` for a first attempt."""


MAX_ATTEMPTS_KEPT = 5
"""Older attempts fall off the record; the log keeps them all."""


class TaskCost(FrozenModel):
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    quota_pct: float = 0.0
    """The share of a weekly quota attributed to the task, all vendors together."""
    quota_by_vendor: dict[Vendor, float] = Field(default_factory=dict[Vendor, float])
    """The attributed share per vendor that did the work (T-096). A vendor is listed once an
    attribution with a known share named it, so ``0.0`` means it spent nothing; a vendor that
    ran the task and is not listed spent an unknown amount."""
    attributed_attempt_by_vendor: dict[Vendor, int] = Field(default_factory=dict[Vendor, int])
    """The latest attempt number that recorded a known quota share for each vendor (T-109)."""


class TaskRecord(FrozenModel):
    spec: TaskSpec
    status: TaskStatus
    submitted_seq: int
    """Sequence number of ``task.submitted``: the scheduler's final tie-breaker (3.5)."""
    superseded: bool = False
    """Marker, not a state: the task's source decision version was superseded."""
    rework: bool = False
    """Marker, not a state: the task's result is being redone."""
    blocked_by_approval: ApprovalId | None = None
    questions: tuple[str, ...] = ()
    deferred_reason: str | None = None
    last_deferred_reason: str | None = None
    """The reason of the latest deferral; kept when the task is made ready or dispatched, so a
    deferral for the same reason is not announced again (T-047)."""
    vendor: Vendor | None = None
    model: str | None = None
    effort: str | None = None
    """The thinking effort of the latest dispatch."""
    reserve: ReservePctConfig | None = None
    """The project reserve in force when the task was submitted (T-051); dispatch judges the
    task by it. ``None``: none was set then (or an old log), so the configuration file's
    value applies."""
    attempts: int = 0
    """How many times the task was dispatched."""
    ran_on: tuple[Vendor, ...] = ()
    """Every vendor the task was dispatched to, in the order of the first dispatch to each
    (T-096). Unlike ``attempt_log`` it is never cut short."""
    failures: int = 0
    """How many attempts really failed (T-059): ``task.failed`` and an interruption by timeout,
    stall, crash or transient error. A pause for quota, a user stop, a restart, a missing
    repository, an answered question and review rework are not failures. Escalation up the model
    ladder counts these, not ``attempts``. A statistic since T-072: a retry does not climb by
    itself."""
    escalations: int = 0
    """How many rungs up the model ladder the commander asked for (T-072: a ``task_retry`` with
    ``escalate``). The scheduler adds them to the start rung. A fix task starts with those of the
    work it continues, so it runs on the rung that work ended on and no higher."""
    interrupt_reason: InterruptReason | None = None
    report: WorkerReport | None = None
    checks: ChecksReport | None = None
    delivery: DeliveryAudit | None = None
    """Actual-versus-reported changes recorded with the checks (absent in older logs)."""
    review_pending: bool = False
    review_verdict: Literal["approve", "request_changes"] | None = None
    review_task: TaskId | None = None
    """The review task that gave the latest verdict (absent in older snapshots)."""
    review_round: int = 0
    """How many reviews of this task's chain were requested, this one included (REV-02): a
    fix task counts on from the work it fixes."""
    review_findings: tuple[ReviewFinding, ...] = ()
    """What the latest review found."""
    end_reason: str | None = None
    """Why the task was rejected, failed or cancelled."""
    auto_retries: int = 0
    """How many times the kernel retried the task by itself (TSK-10, NFR-02)."""
    retry_note: str | None = None
    """The reason of a retry that no attempt has started yet; the next dispatch moves it into
    that attempt's ``retry``."""
    integration: IntegrationStatus | None = None
    """``None``: no merge was asked for. A task is merged once, by its own branch or, after a
    conflict, by the conflict task that resolved it."""
    merge_commit: str | None = None
    conflict_files: tuple[str, ...] = ()
    conflict_task: TaskId | None = None
    """The conflict task that resolves this task's merge conflict."""
    integration_note: str | None = None
    """Why the latest merge did not complete, when it failed without a conflict."""
    pending_steers: tuple[str, ...] = ()
    """Steering notes that could not join a turn in progress; the next turn starts with them
    (INT-05). ``task.accepted`` drops the ones it carried."""
    cost: TaskCost = TaskCost()
    first_verified: bool | None = None
    """Whether the first ``task.checks_completed`` of the task passed; ``None`` until checks
    ran. Set once, never changed by a retry (T-058)."""
    attempt_log: tuple[AttemptRecord, ...] = ()
    """The latest dispatches, oldest first; the last is the current attempt (absent in older
    snapshots, which :data:`STATE_VERSION` replaces)."""
    worktree: str | None = None
    """The workspace of a self-run task (T-071) while its attempt runs: where the commander
    edits."""
    self_delivered: bool = False
    """The commander said its self-run attempt is done; the kernel is delivering it (T-071)."""

    @property
    def let_finish(self) -> bool:
        """The task ran and was let finish when its source decision was superseded (INT-02): its
        decision no longer decides whether it is dispatched again after a question or an
        interruption. A superseded task that never ran is not dispatched at all."""
        return self.superseded and self.attempts > 0


# ---------------------------------------------------------------------------- decisions


class DecisionVersion(FrozenModel):
    record: DecisionRecord
    superseded_by: DecisionRef | None = None

    @property
    def active(self) -> bool:
        return self.superseded_by is None


class DecisionState(FrozenModel):
    versions: tuple[DecisionVersion, ...]
    """Index ``i`` holds version ``i + 1``."""

    def get(self, version: int) -> DecisionVersion | None:
        if 1 <= version <= len(self.versions):
            return self.versions[version - 1]
        return None


# ---------------------------------------------------------------------------- approvals, jobs


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"


class MainlineMergeStatus(StrEnum):
    """Where the one merge a ``merge_main`` approval allows stands (T-069)."""

    NONE = "none"
    """Not used, or the last try failed and left the mainline as it was."""
    REQUESTED = "requested"
    MERGED = "merged"
    """Used: the approval allows no further merge."""


class ApprovalState(FrozenModel):
    mission: MissionId | None = None
    kind: ApprovalKind
    question: str
    task: TaskId | None = None
    decision: DecisionRef | None = None
    mission_update: MissionSpec | None = None
    """The mission description that takes effect when the approval is granted."""
    proposed_mission: MissionProposalSpec | None = None
    """For ``mission_proposal`` (PRJ-02a): the proposed mission spec without an id."""
    budget_warnings: tuple[str, ...] = ()
    """For ``mission_proposal`` (PRJ-02a): warnings when budget exceeds available weekly quota."""
    seat_transfer: SeatTransferProposal | None = None
    """For ``seat_transfer`` (CHT-12): pending transfer between two hosted chat threads."""
    repo_init: RepoInitProposal | None = None
    """For ``repo_init``: pending repository initialization and first commit."""
    proposer: BrainActor | None = None
    """For ``mission_proposal``: the brain session that proposed it, who takes the seat of the
    mission when it is approved (T-047); for a request to reopen or activate a mission, the brain
    that asked (T-075)."""
    mission_lifecycle: MissionLifecycleProposal | None = None
    """For ``mission_lifecycle``: requested transition and optional pause reason."""
    night_budget: NightBudgetProposal | None = None
    """For ``night_budget`` (T-054b): the budget a commander proposes for the run."""
    merge_mission: MissionId | None = None
    """For ``merge_main`` (T-069): the mission whose integration branch is merged."""
    merge_status: MainlineMergeStatus = MainlineMergeStatus.NONE
    merge_commit: str | None = None
    """The mainline tip after the merge this approval allowed."""
    merge_note: str | None = None
    """Why the last try did not merge, so the next one knows."""
    tool_permission: ToolPermissionRequest | None = None
    """For ``tool_permission`` (T-079): the call a brain's CLI wants to make."""
    deferred: ToolPermissionDeferredReason | None = None
    """For ``tool_permission``: why the CLI was told no without the user's answer."""
    notified: bool = False
    """For ``tool_permission``: the brain was told how the user answered later."""
    reuse_until: AwareDatetime | None = None
    """For an allowed ``tool_permission`` (T-080): until when the identical call may run once
    more without a card."""
    reused: bool = False
    """For ``tool_permission``: that one repeat has been used."""
    status: ApprovalStatus = ApprovalStatus.PENDING
    closed_reason: str | None = None
    """Why the kernel rejected the approval itself: its mission was completed (T-047)."""
    consent: UserConsent | None = None
    requirements_sha256: str | None = None
    utterance_seq: int | None = None


class Deferral(FrozenModel):
    """One thing put off until the user is back (T-055): when, why, which work order."""

    at: AwareDatetime | None = None
    kind: UnattendedDeferralKind
    task: TaskId | None = None
    subject: str
    reason: str


class BudgetChange(FrozenModel):
    """One change of the budget while the run was active (T-059): when, from, to, and why."""

    at: AwareDatetime | None = None
    previous_pct: float
    budget_pct: float
    reason: str


class UnattendedRun(FrozenModel):
    """The project's unattended run: planned, started, or over (T-054a). The record of an ended
    run stays until the next plan replaces it."""

    status: UnattendedStatus
    approval: ApprovalId
    """The night-plan approval card; the run may start only when it is approved."""
    tickets: tuple[TaskId, ...]
    budget_pct: float
    """Share of each pool's weekly quota the run may spend; dispatch stops at it (T-054b)."""
    ends_at: AwareDatetime
    duration_minutes: int | None = None
    """Set while a plan written as a duration waits for the user (T-064): the run lasts this long
    from the approval, and ``ends_at`` is only provisional until then."""
    baseline: dict[Vendor, float] = Field(default_factory=dict[Vendor, float])
    """What each pool's work orders had spent when the run started (T-054b)."""
    deferred: tuple[Deferral, ...] = ()
    """What the run put off until morning, in the order it happened (T-055)."""
    end_reason: UnattendedEndReason | None = None
    """Why the run ended, from ``unattended.ended``; ``None`` until then (T-056b)."""
    end_spent: dict[Vendor, float] = Field(default_factory=dict[Vendor, float])
    """What the run used of each pool's weekly quota, from ``unattended.ended`` (T-082)."""
    end_started: bool = True
    """``False``: the plan was withdrawn before the run began, from ``unattended.ended``."""
    budget_changes: tuple[BudgetChange, ...] = ()
    """Budget changes made while the run was active, in order; the morning report lists them
    (T-059)."""
    drafts: tuple[TaskSubmission, ...] = ()
    """The work orders the plan proposes, not yet submitted (T-060). Nothing here is in
    ``KernelState.tasks``, so nothing is dispatched until the user approves."""
    selected: tuple[int, ...] | None = None
    """The drafts the user approved, by position; ``None`` until the card is approved."""
    submitted: tuple[tuple[int, TaskId], ...] = ()
    """Drafts already submitted, with the work order each became (T-060)."""
    dropped: tuple[int, ...] = ()
    """Approved drafts the kernel gave up on (``unattended.draft_dropped``)."""
    thread: ThreadId | None = None
    """The conversation that proposed the plan (T-062); ``None``: unknown."""


class JobStatus(StrEnum):
    RUNNING = "running"
    FINISHED = "finished"


class JobState(FrozenModel):
    mission: MissionId
    task: TaskId
    name: str
    cmd: str
    log_path: str
    cwd: str | None = None
    """The directory the job runs in (absent in older logs): where its output is."""
    pid: int | None = None
    status: JobStatus = JobStatus.RUNNING
    exit_code: int | None = None


# ---------------------------------------------------------------------------- vendors


class TokenTally(FrozenModel):
    """Tokens booked for a vendor, as the drivers reported them."""

    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0


class TallyBucket(FrozenModel):
    """Tokens booked in one 15-minute bucket (QTA-09)."""

    start: AwareDatetime
    tally: TokenTally = TokenTally()


class VendorState(FrozenModel):
    """What the kernel knows about one vendor's quota pool (3.7, 5.3)."""

    windows: tuple[QuotaWindowReading, ...] = ()
    """The latest snapshot: a reading, or an estimate if ``estimated``."""
    estimated: bool = False
    read_at: AwareDatetime | None = None
    read_seq: int = 0
    real_windows: tuple[QuotaWindowReading, ...] = ()
    """The latest real reading: the base of every estimate and of the next sample."""
    paused_until: AwareDatetime | None = None
    """Set from ``vendor.paused`` until ``vendor.resumed``: no new dispatches meanwhile."""
    resume_at: AwareDatetime | None = None
    samples: dict[str, tuple[ConversionSample, ...]] = Field(
        default_factory=dict[str, tuple[ConversionSample, ...]]
    )
    """Per window name, the latest conversion observations (sliding)."""
    folded: TokenTally = TokenTally()
    buckets: tuple[TallyBucket, ...] = ()
    """Tokens booked since the latest real reading, oldest first. ``folded`` holds what no
    longer fits or carries no timestamp."""


# ---------------------------------------------------------------------------- group chat


class ChatRound(FrozenModel):
    """One round of the group chat: a user message and the answers it asks for (CHT-03)."""

    number: int
    opener_seq: int
    """Sequence number of the user message that opened the round."""
    receivers: tuple[ChatMember, ...]
    """The brains asked to answer, in the order they answer when ``both`` is sequential."""
    both: BothMode | None = None
    delivered: tuple[ChatMember, ...] = ()
    """Receivers whose package, with the opening message, was confirmed delivered."""
    done: tuple[ChatMember, ...] = ()
    """Receivers whose answer is written."""
    revealed: bool = False
    """A blind round whose answers were made public."""
    interjections: tuple[int, ...] = ()
    """Sequence numbers of the user messages that joined the round after it opened (CHT-08)."""

    def busy(self, member: ChatMember) -> bool:
        """``member`` was sent the round and has not answered yet."""
        return member in self.delivered and member not in self.done


class BrainSessionRecord(FrozenModel):
    """Per-(member, thread) session and wake state (CHT-11)."""

    session_id: str | None = None
    """The harness session the kernel resumes after a restart."""
    session_model: str | None = None
    session_effort: str | None = None
    """The model and effort the session last ran with (a change takes effect at the next turn)."""
    session_instructions: str | None = None
    """Version of the instructions, skill and tools the session was started with (T-050)."""
    wake_cursors: dict[MissionId, int] = Field(default_factory=dict[MissionId, int])
    """Per mission whose seat the session holds, the last event it was woken for (CHT-10)."""


class BrainOverride(FrozenModel):
    """The model and effort the user chose for one conversation (T-075)."""

    model: str
    effort: str


class BrainRecord(FrozenModel):
    """What the log says about one chat brain (CON-06, CHT-01, CHT-11)."""

    model: str | None = None
    effort: str | None = None
    """The project default the user chose (``brain.configured`` without a thread); ``None``:
    the configuration file's."""
    overrides: dict[ThreadId, BrainOverride] = Field(default_factory=dict[ThreadId, BrainOverride])
    """Per conversation, the choice that applies there instead of the default (T-075)."""
    sessions: dict[ThreadId, BrainSessionRecord] = Field(
        default_factory=dict[ThreadId, BrainSessionRecord]
    )

    def session_for(self, thread: ThreadId = DEFAULT_THREAD_ID) -> BrainSessionRecord:
        return self.sessions.get(thread, BrainSessionRecord())

    def thread_of_session(self, session_id: str) -> ThreadId | None:
        for tid, rec in self.sessions.items():
            if rec.session_id == session_id:
                return tid
        return None

    @property
    def session_id(self) -> str | None:
        return self.session_for(DEFAULT_THREAD_ID).session_id

    @property
    def session_model(self) -> str | None:
        return self.session_for(DEFAULT_THREAD_ID).session_model

    @property
    def session_effort(self) -> str | None:
        return self.session_for(DEFAULT_THREAD_ID).session_effort

    @property
    def wake_cursors(self) -> dict[MissionId, int]:
        return self.session_for(DEFAULT_THREAD_ID).wake_cursors


class ChatThreadRecord(FrozenModel):
    """One conversation thread's rounds and per-brain delivery cursors (CHT-11)."""

    id: ThreadId
    title: str
    last_round: int = 0
    rounds: dict[int, ChatRound] = Field(default_factory=dict[int, ChatRound])
    cursors: dict[ChatMember, int] = Field(default_factory=dict[ChatMember, int])
    hidden: bool = False
    """The user deleted the conversation: it is not listed and takes no new messages, while
    its messages stay in the log (T-044)."""

    def cursor(self, member: ChatMember) -> int:
        return self.cursors.get(member, 0)

    def busy_round(self, member: ChatMember) -> ChatRound | None:
        """The oldest round ``member`` is answering."""
        for number in sorted(self.rounds):
            if self.rounds[number].busy(member):
                return self.rounds[number]
        return None

    def next_opener(self, member: ChatMember, after_round: int) -> int | None:
        """Where the next round that asks ``member`` after ``after_round`` begins."""
        later = [
            r.opener_seq
            for n, r in self.rounds.items()
            if n > after_round and member in r.receivers
        ]
        return min(later) if later else None

    def unsent_interjection(self, member: ChatMember, round_: ChatRound) -> bool:
        """The user added a message to ``round_`` that ``member`` has not been sent yet."""
        cursor = self.cursor(member)
        bound = self.next_opener(member, round_.number)
        return any(cursor < seq and (bound is None or seq < bound) for seq in round_.interjections)


def _default_threads() -> dict[ThreadId, ChatThreadRecord]:
    return {
        DEFAULT_THREAD_ID: ChatThreadRecord(id=DEFAULT_THREAD_ID, title=DEFAULT_THREAD_TITLE),
    }


class ChatState(FrozenModel):
    """The group chat as far as the kernel decides on it; the texts stay in the log, which is
    the chat's history (CHT-09, CHT-11)."""

    messages: int = 0
    """How many messages were written; the next one is ``C-<messages + 1>``."""
    threads: dict[ThreadId, ChatThreadRecord] = Field(default_factory=_default_threads)
    reported: tuple[int, ...] = ()
    """Source events a system report was written for (CHT-07)."""
    brains: dict[ChatMember, BrainRecord] = Field(default_factory=dict[ChatMember, BrainRecord])
    """Per brain, the chosen model and effort and per-thread sessions (WP4.4, CHT-11)."""

    def thread(self, thread_id: ThreadId = DEFAULT_THREAD_ID) -> ChatThreadRecord:
        return self.threads.get(thread_id, ChatThreadRecord(id=thread_id, title=thread_id))

    @property
    def last_round(self) -> int:
        return self.thread(DEFAULT_THREAD_ID).last_round

    @property
    def rounds(self) -> dict[int, ChatRound]:
        return self.thread(DEFAULT_THREAD_ID).rounds

    @property
    def cursors(self) -> dict[ChatMember, int]:
        return self.thread(DEFAULT_THREAD_ID).cursors

    def cursor(self, member: ChatMember, thread: ThreadId = DEFAULT_THREAD_ID) -> int:
        return self.thread(thread).cursor(member)

    def busy_round(
        self, member: ChatMember, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> ChatRound | None:
        return self.thread(thread).busy_round(member)

    def next_opener(
        self, member: ChatMember, after_round: int, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> int | None:
        return self.thread(thread).next_opener(member, after_round)

    def unsent_interjection(
        self, member: ChatMember, round_: ChatRound, thread: ThreadId = DEFAULT_THREAD_ID
    ) -> bool:
        return self.thread(thread).unsent_interjection(member, round_)


# ---------------------------------------------------------------------------- root


# ---------------------------------------------------------------------------- personal requests


class AskRecord(FrozenModel):
    """One personal request (T-093). Ids, statuses, models and lengths only: the prompt, the
    working directory and the answer are in the private store of the state directory."""

    id: AskId
    target: Vendor
    status: AskStatus = AskStatus.QUEUED
    source: AskSource
    request_key: str
    model: ModelReport = ModelReport()
    effort: str | None = None
    prompt_chars: int = 0
    accepted_seq: int
    accepted_at: AwareDatetime
    started_at: AwareDatetime | None = None
    finished_at: AwareDatetime | None = None
    cancel_requested: bool = False
    session: str | None = None
    pid: int | None = None
    pid_token: int | None = None
    chars: int = 0
    steps: int = 0
    denied: tuple[DeniedAction, ...] = ()
    answer_chars: int = 0
    reason: str | None = None
    hint: str | None = None
    resumes_at: AwareDatetime | None = None
    """T-186: the quota reset time the driver reported when this request ended on a rate limit
    (``ask.finished.resumes_at``); unset in older records."""
    continue_from: AskId | None = None
    """The earlier request whose session this one continues (COOP-24, T-106). Its ``session``
    is that request's, set at acceptance."""
    notified_at: AwareDatetime | None = None
    """When a notify hook gave the asking session a short notice of the final result
    (``ask.delivered`` at ``notified``, COOP-26, T-121)."""
    delivered_at: AwareDatetime | None = None
    """When the asking session was handed the final result: ``ask`` or ``ask_get`` returned it,
    or a hook handed it over at the end of a turn (``ask.delivered`` at ``delivered``). Neither
    field is set by a look from the CLI or the console."""
    parent: AskParent | None = None
    """The console member turn that asked (13.6), as ``ask.accepted`` recorded it."""
    wake: bool = False
    """T-181: the console hands the result back to ``parent``'s member (``ask.accepted.wake``)."""
    notice: MessageId | None = None
    """T-181: the delegation notice (``console.delegation_noticed``) that carries the result. It
    stays unset in a record that was not handed back; once set, the result is not noticed
    again, and ``ask.delivered`` follows when the member's cursor passes the notice."""
    delivered_seq: int | None = None
    """The ``seq`` of the ``ask.delivered`` event (level ``delivered``) that handed the result
    over (T-171). Requests with the same value were delivered by one event; ``None`` in records
    written before it existed, read as one delivery each."""


class AskBatch(FrozenModel):
    """What one ``request_key`` of one source was accepted as: a retry with the same input
    gets these ids back; another input under the same key is refused."""

    ids: tuple[AskId, ...]
    input_hash: str


# ---------------------------------------------------------------------------- console V2


class ConsoleProject(FrozenModel):
    """A registered directory (its path and title are in the private store)."""

    id: ProjectId
    saved_seq: int


class ConsoleRound(FrozenModel):
    """One user message and who answers it, in order (PCH-03)."""

    number: int
    opener: MessageId
    opener_seq: int
    mode: RoundMode
    order: tuple[MemberId, ...]
    revealed_seq: int | None = None
    """Blind rounds: when the answers became public; other rounds stay ``None``."""
    queued_from: TurnId | None = None
    """A round opened by a ``queued`` interjection: the turn it was meant for."""

    @property
    def sealed(self) -> bool:
        return self.mode is RoundMode.BLIND and self.revealed_seq is None


class ConsoleConversation(FrozenModel):
    id: ConversationId
    project: ProjectId | None = None
    hidden: bool = False
    saved_seq: int
    members: tuple[MemberId, ...] = ()
    """In the order they were added."""
    rounds: dict[int, ConsoleRound] = Field(default_factory=dict[int, ConsoleRound])
    last_round: int = 0
    last_member: int = 0
    last_turn: int = 0
    last_message: int = 0
    last_approval: int = 0
    client_keys: dict[str, MessageId] = Field(default_factory=dict[str, MessageId])
    """``client_key`` -> the message it made: a repeat gets that message back."""
    approval: ApprovalMode | None = None
    """The conversation's own approval mode; ``None`` follows ``ConsoleState.approval_default``
    (T-158; every conversation of an older log reads as ``None``)."""


class ConsoleMember(FrozenModel):
    """A member and its delivery state. The cursor belongs to ``(id, generation)``: a new
    generation (a new native session) starts at 0, so everything public is sent again."""

    id: MemberId
    vendor: Vendor
    model: str | None = None
    effort: str | None = None
    generation: int = 0
    """0: never bound. Each new native session adds one; a resume keeps it."""
    session: str | None = None
    """The native session id of ``generation``; kept after the process is released."""
    live: bool = False
    """A process is open on ``session``."""
    session_lost: bool = False
    """The vendor refused to resume ``session``: the next binding must be a new session."""
    stale: bool = False
    """A stop was never confirmed: the process must be released before another turn."""
    cursor: int = 0
    """Every public message with a lower or equal seq was delivered to this generation."""
    unconfirmed_upto: int = 0
    """Messages above ``cursor`` up to here were sent without confirmation: the next package
    sends them again marked as possibly seen (``DeliveryPackage.resent``)."""
    beyond: tuple[MessageId, ...] = ()
    """Messages above ``cursor`` this generation confirmed anyway (``DeliveryPackage.extra``):
    a later package skips them. Dropped once the cursor passes them; reset with the cursor."""
    beyond_unconfirmed: tuple[MessageId, ...] = ()
    """Extras of a send that was never confirmed: a later package that carries them lists
    them in ``resent``. Same lifetime as ``beyond``."""
    active_turn: TurnId | None = None
    last_turn: TurnId | None = None
    wake_held: bool = False
    """T-181: the user stopped a turn of this member and has not written to it since: finished
    delegations are not handed back by themselves (they come with the next user message)."""
    removed: bool = False
    """The user removed it (T-179). It stays here for the history: authors, quotes and the
    delegation graph still resolve it. It is never addressed, saved or bound again."""


class ConsoleMessage(FrozenModel):
    """A message without its text."""

    id: MessageId
    seq: int
    author: str
    round: int
    at: AwareDatetime | None = None
    """When the event that wrote it happened (``message_posted.at`` or ``turn_ended.at``)."""
    chars: int | None = None
    """``None`` while sealed."""
    turn: TurnId | None = None
    """Member answers: the turn that wrote it."""
    joins_turn: TurnId | None = None
    """User interjections: the running turn it was meant for."""
    recipients: tuple[MemberId, ...] = ()
    mode: RoundMode | None = None
    sealed: bool = False
    revealed_seq: int | None = None
    steer: SteerResult | None = None
    """User interjections: what ``console.interjected`` recorded (read back on a repeat)."""
    steered_seq: int | None = None
    """When ``steer`` was recorded; ``after_seq`` reads return the message again after it (a
    ``queued`` one moved to a new round)."""
    asks: tuple[str, ...] = ()
    """Delegation notices (author ``orchestra``, T-181): the requests it hands back."""


class ConsoleTurn(FrozenModel):
    id: TurnId
    member: MemberId
    generation: int
    round: int
    phase: TurnPhase
    upto_seq: int = 0
    dispatched_seq: int | None = None
    started_seq: int | None = None
    ended_seq: int | None = None
    touched_seq: int
    """The latest event that changed the turn (``after_seq`` reads return it again)."""
    messages: int = 0
    omitted: tuple[MessageId, ...] = ()
    resent: tuple[MessageId, ...] = ()
    extra: tuple[MessageId, ...] = ()
    """Messages of the round above ``upto_seq`` carried by the package (see ``beyond``)."""
    stopping: bool = False
    chars: int | None = None
    steps: int | None = None
    outcome: TurnOutcome | None = None
    reason_code: TurnEndReason | None = None
    resets_at: AwareDatetime | None = None
    message: MessageId | None = None
    interjections: tuple[MessageId, ...] = ()
    """Interjections whose result was recorded."""

    @property
    def active(self) -> bool:
        return self.phase is not TurnPhase.ENDED


class ConsoleApproval(FrozenModel):
    id: ApprovalRef
    turn: TurnId
    member: MemberId
    generation: int
    kind: ConsoleApprovalKind
    opened_at: AwareDatetime
    expires_at: AwareDatetime
    outcome: ApprovalOutcome | None = None
    option: str | None = None
    closed_seq: int | None = None


class ConsoleState(FrozenModel):
    """The personal Console V2 as far as the kernel decides on it (architecture 13.4). Texts,
    titles, paths and approval details are in ``<state dir>/console/``."""

    projects: dict[ProjectId, ConsoleProject] = Field(
        default_factory=dict[ProjectId, ConsoleProject]
    )
    conversations: dict[ConversationId, ConsoleConversation] = Field(
        default_factory=dict[ConversationId, ConsoleConversation]
    )
    members: dict[MemberId, ConsoleMember] = Field(default_factory=dict[MemberId, ConsoleMember])
    messages: dict[MessageId, ConsoleMessage] = Field(
        default_factory=dict[MessageId, ConsoleMessage]
    )
    turns: dict[TurnId, ConsoleTurn] = Field(default_factory=dict[TurnId, ConsoleTurn])
    approvals: dict[ApprovalRef, ConsoleApproval] = Field(
        default_factory=dict[ApprovalRef, ConsoleApproval]
    )
    last_project: int = 0
    last_conversation: int = 0
    approval_default: ApprovalMode = DEFAULT_APPROVAL_MODE
    """The global approval mode (T-158); ``auto`` until the user saves another."""


class KernelState(FrozenModel):
    """Everything the kernel knows, as of event ``seq``."""

    seq: int = 0
    """Sequence number of the last event applied (0: nothing applied yet)."""
    missions: dict[MissionId, MissionState] = Field(default_factory=dict[MissionId, MissionState])
    tasks: dict[TaskId, TaskRecord] = Field(default_factory=dict[TaskId, TaskRecord])
    decisions: dict[DecisionId, DecisionState] = Field(
        default_factory=dict[DecisionId, DecisionState]
    )
    approvals: dict[ApprovalId, ApprovalState] = Field(
        default_factory=dict[ApprovalId, ApprovalState]
    )
    jobs: dict[JobId, JobState] = Field(default_factory=dict[JobId, JobState])
    vendors: dict[Vendor, VendorState] = Field(default_factory=dict[Vendor, VendorState])
    """Quota pools by vendor. Absent in older snapshots; a vendor without an entry is unknown."""
    chat: ChatState = ChatState()
    """The project's group chat (absent in older snapshots, which the version bump replaces)."""
    autonomy: AutonomyLevel = AutonomyLevel.AUTO
    """Project-level autonomy mode (``auto`` default, or ``ask``)."""
    reserve: ReservePctConfig | None = None
    """The quota reserve the user set for the project (``project.reserve_set``); ``None``:
    never set, the configuration file's ``reserve_pct`` applies (T-051)."""
    unattended: UnattendedRun | None = None
    """The unattended run, if one was ever planned (T-054a)."""
    away: bool = False
    """The user said they are away (``presence.set``); only the switch ends it (12-12: a
    message of theirs no longer does; T-079). The user also counts as away while an
    unattended run is active."""
    asks: dict[AskId, AskRecord] = Field(default_factory=dict[AskId, AskRecord])
    """The personal requests (T-093), in the personal kernel only; empty in older snapshots."""
    ask_keys: dict[str, AskBatch] = Field(default_factory=dict[str, AskBatch])
    """``<source scope>|<request_key>`` -> the request it was accepted as."""
    console: ConsoleState = ConsoleState()
    """The personal Console V2 (T-127), in the personal kernel only; empty before it."""

    @property
    def active_missions(self) -> tuple[MissionId, ...]:
        """The active missions, in the order they were activated (T-049)."""
        active = [
            (mission.activated_seq, mission_id)
            for mission_id, mission in self.missions.items()
            if mission.status is MissionStatus.ACTIVE
        ]
        return tuple(mission_id for _, mission_id in sorted(active))

    @property
    def default_mission(self) -> MissionId | None:
        """The mission a command without a mission id means: the only active one, else ``None``."""
        active = self.active_missions
        return active[0] if len(active) == 1 else None

    def decision_version(self, ref: DecisionRef) -> DecisionVersion | None:
        decision = self.decisions.get(ref.id)
        return decision.get(ref.version) if decision is not None else None
