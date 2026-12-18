"""Typed event payloads (architecture.md 4.3).

The envelope keeps ``payload`` as a plain JSON object, so every log ever written stays
readable. Each event type the reducer acts on has a payload model here, registered in
:data:`PAYLOAD_TYPES`; the reducer validates a payload with :func:`parse_payload` before it
touches state. Event types not registered (system notices) keep a
free-form payload until the work package that uses them types it.

Mission and branch ids travel in the envelope (``Event.mission`` / ``Event.branch``), not in
the payload. Where a payload embeds a document that carries its own mission id (a task spec, a
mission spec, a decision record), the reducer checks that the two agree.
"""

from collections.abc import Mapping
from enum import StrEnum
from pathlib import PurePosixPath, PureWindowsPath
from types import MappingProxyType
from typing import Annotated, ClassVar, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    Field,
    JsonValue,
    StringConstraints,
    model_validator,
)

from orchestra.schemas.checks import ChecksReport
from orchestra.schemas.common import (
    ApprovalId,
    BranchId,
    EventId,
    FrozenModel,
    JobId,
    MissionId,
    NonEmptyStr,
    TaskId,
    Text,
    Vendor,
)
from orchestra.schemas.console import ApprovalKind as ConsoleApprovalKind
from orchestra.schemas.console import (
    ApprovalMode,
    ApprovalOutcome,
    ApprovalRef,
    AskParent,
    ClientKey,
    ConversationId,
    MemberId,
    ProjectId,
    ReleaseReason,
    RoundMode,
    SteerResult,
    TurnEndReason,
    TurnId,
)
from orchestra.schemas.console import MessageId as ConsoleMessageId
from orchestra.schemas.console import TurnOutcome as ConsoleTurnOutcome
from orchestra.schemas.decision import DecisionRecord
from orchestra.schemas.events import Actor, EventDraft, EventType
from orchestra.schemas.mission import (
    MissionProposalSpec,
    MissionSpec,
    ScoreboardNote,
    ScoreboardTitle,
)
from orchestra.schemas.personal import (
    TERMINAL_ASK_STATUSES,
    AskDeliveryLevel,
    AskId,
    AskSource,
    AskStatus,
    DeniedAction,
    ModelReport,
    RequestKey,
)
from orchestra.schemas.report import Confidence, DeliveryAudit, WorkerReport
from orchestra.schemas.review import ReviewFinding
from orchestra.schemas.spec import DecisionRef, SupersedeAction, TaskSpec, TaskSubmission, Tier

TokenHash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
"""SHA-256 of a seat token, hex. The token itself is never written to the log."""

Tokens = Annotated[int, Field(ge=0)]


class Payload(FrozenModel):
    """Base of every typed payload; ``event_type`` ties the model to one catalog entry."""

    event_type: ClassVar[EventType]


# ---------------------------------------------------------------------------- shared parts


class SessionIdentity(FrozenModel):
    """A harness session, identified by the harness's own session id (AUT-01, 3.8)."""

    entry: NonEmptyStr
    """Where the session lives, e.g. ``claude-code``, ``codex``, ``agy``, ``console``."""
    harness: Vendor
    session_key: NonEmptyStr


class ConsentChannel(StrEnum):
    CONSOLE = "console"
    NATIVE = "native"
    CHAT = "chat"
    """The user's words in a hosted brain's conversation (T-069): recorded by that brain like a
    native answer, but not given in a native session. Old logs hold these as ``native``."""


SPOKEN_CHANNELS = frozenset({ConsentChannel.NATIVE, ConsentChannel.CHAT})
"""Channels where a brain records the user's own words: question and answer are verbatim."""


class UserConsent(FrozenModel):
    """The user's explicit consent. Through a native session both texts are verbatim and
    required (AUT-03, DEC-06); through the console the click itself is the consent."""

    channel: ConsentChannel
    question: str | None = None
    answer: str | None = None

    @model_validator(mode="after")
    def _native_needs_texts(self) -> Self:
        if self.channel in SPOKEN_CHANNELS and not (
            self.question and self.question.strip() and self.answer and self.answer.strip()
        ):
            raise ValueError(
                "consent through a native session must carry the question asked and the "
                "user's answer verbatim; ask the user explicitly and record both"
            )
        return self


# ---------------------------------------------------------------------------- missions


class MissionCreated(Payload):
    event_type = EventType.MISSION_CREATED
    spec: MissionSpec
    proposer: SessionIdentity | None = None
    """The brain session that proposed the mission, when it did (T-049): it is told how the
    proposal ended even when the mission got no commander."""
    active: bool = False
    """The mission starts active, with no draft step (what every command writes since T-049);
    old logs have ``mission.created`` make a draft that ``mission.activated`` then starts."""


class MissionUpdated(Payload):
    """The full new mission description (red-line changes are approved beforehand)."""

    event_type = EventType.MISSION_UPDATED
    spec: MissionSpec


class MissionActivated(Payload):
    event_type = EventType.MISSION_ACTIVATED


class MissionPaused(Payload):
    event_type = EventType.MISSION_PAUSED
    reason: str = ""


class MissionCompleted(Payload):
    event_type = EventType.MISSION_COMPLETED
    summary: str = ""
    withdrawn: tuple[TaskId, ...] = ()
    """The work orders that had not started and were withdrawn with the mission (T-047). The
    reducer works them out itself; this is the record for readers of the log."""
    closed_approvals: tuple[ApprovalId, ...] = ()
    """The pending approvals of the mission's work that the completion rejected."""


class MissionReopened(Payload):
    """Reopen a completed mission (PRJ-05): to ``active`` with ``activate`` (what every command
    writes since T-049), else to ``paused`` (old logs)."""

    event_type = EventType.MISSION_REOPENED
    activate: bool = False


class MissionWorkFinished(Payload):
    """The last unfinished work order of the mission reached an end (T-049): the kernel writes
    this so that the commander is woken to report the results to the user. It changes nothing."""

    event_type = EventType.MISSION_WORK_FINISHED
    tasks: tuple[TaskId, ...] = ()
    """Every work order of the mission, in submission order."""


class MissionAbandoned(Payload):
    """Abandoning cancels every unfinished task of the mission in the same event."""

    event_type = EventType.MISSION_ABANDONED
    reason: Text


# ---------------------------------------------------------------------------- seats, branches


class SeatClaimed(Payload):
    event_type = EventType.SEAT_CLAIMED
    holder: SessionIdentity
    token_sha256: TokenHash


class SeatReleased(Payload):
    event_type = EventType.SEAT_RELEASED
    reason: str = ""


class SeatTransferred(Payload):
    event_type = EventType.SEAT_TRANSFERRED
    to: SessionIdentity
    token_sha256: TokenHash
    consent: UserConsent
    approval: ApprovalId | None = None
    """The approved ``mission_proposal`` this hand-over carries out: the proposer takes the
    seat of the mission it proposed (T-047)."""


class BranchCreated(Payload):
    """Creates the branch named in the envelope; its owner is the commander (AUT-04)."""

    event_type = EventType.BRANCH_CREATED
    title: Text


class BranchCompleted(Payload):
    """Mark a branch completed (PRJ-08)."""

    event_type = EventType.BRANCH_COMPLETED


class BranchReopened(Payload):
    """Reopen a completed branch back to active (PRJ-08)."""

    event_type = EventType.BRANCH_REOPENED


class BranchHandedOver(Payload):
    """Moves the branch, with its whole queue, to another session (AUT-04/05)."""

    event_type = EventType.BRANCH_HANDED_OVER
    to: SessionIdentity | None
    """The new owner; ``None`` hands the branch back to the commander."""
    user_quote: Text
    """The user's words that handed the branch over, verbatim."""


class RelayForwarded(Payload):
    """A user command given at another entry, passed verbatim to the branch owner (AUT-06)."""

    event_type = EventType.RELAY_FORWARDED
    text: Text
    source_entry: NonEmptyStr


# ---------------------------------------------------------------------------- tasks


class PlanDraftRef(FrozenModel):
    """Which draft of an approved unattended plan a work order was submitted from (T-060)."""

    approval: ApprovalId
    index: Annotated[int, Field(ge=0)]
    """Position of the draft in the plan's ``drafts``, from 0."""


class TaskSubmitted(Payload):
    event_type = EventType.TASK_SUBMITTED
    spec: TaskSpec
    plan_draft: PlanDraftRef | None = None
    """Set when the kernel submits a draft of an approved unattended plan; the run records the
    draft as submitted, so a restart never submits it twice (T-060)."""


class TaskRejected(Payload):
    """The kernel found a submitted task unacceptable after it was recorded."""

    event_type = EventType.TASK_REJECTED
    task: TaskId
    reason: Text


class TaskQueued(Payload):
    event_type = EventType.TASK_QUEUED
    task: TaskId


class RetryBy(StrEnum):
    """Who asked for a retry: the user (``:retry``) or the kernel (automatic retry, NFR-02)."""

    USER = "user"
    KERNEL = "kernel"


class TaskReady(Payload):
    """Puts an interrupted task back for a retry, or a quota-paused one after the reset."""

    event_type = EventType.TASK_READY
    task: TaskId
    reason: str = ""
    retry: RetryBy | None = None
    """Set when this is a retry of an ``interrupted`` or ``failed`` task. ``reason`` is then
    handed to the executor of the next attempt. ``None``: the quota service ready a paused
    task."""
    escalate: bool = False
    """The commander asks for the next attempt one rung up the model ladder (T-072). Retries do
    not climb by themselves; only a user retry with this set does."""
    max_tier: Tier | None = None
    """A new ``routing.max_tier`` for the task, so an escalation can pass the old cap (T-072)."""


class TaskDeferred(Payload):
    """The scheduler could not dispatch a ready task; written only when the reason changes."""

    event_type = EventType.TASK_DEFERRED
    task: TaskId
    reason: Text
    repeat: bool = False
    """The task was already deferred for this very reason before (it was dispatched or made
    ready in between): a commander told once need not be woken again (T-047)."""


class TaskDispatched(Payload):
    event_type = EventType.TASK_DISPATCHED
    task: TaskId
    vendor: Vendor
    model: NonEmptyStr
    effort: str | None = None
    reason: Text
    """Why the router chose this combination."""


class TaskAccepted(Payload):
    event_type = EventType.TASK_ACCEPTED
    task: TaskId
    session: str | None = None
    """The driver's session or thread id, once known."""
    at: AwareDatetime | None = None
    """When the attempt began, stamped by the kernel from its injected clock (WP2.7)."""
    steers_delivered: Annotated[int, Field(ge=0)] = 0
    """How many queued steering notes the first message of this attempt carried (INT-05): the
    reducer drops exactly that many from the task's pending notes."""


class TaskStarted(Payload):
    event_type = EventType.TASK_STARTED
    task: TaskId
    session: str | None = None
    """The conversation id the driver confirmed with ``session.started``. An agy handle from
    ``open`` is not that id, so only this field is safe to resume from (WP2.7)."""
    worktree: NonEmptyStr | None = None
    """Set when the commander does the work itself (T-071): the kernel's workspace it edits."""


class TaskDelivered(Payload):
    """The commander says its own work on a self-run task is done (T-071). The kernel writes
    the report and ``attempt.md`` for it, commits the workspace and goes on as for an executor's
    delivery. The envelope's actor is the commander session."""

    event_type = EventType.TASK_DELIVERED
    task: TaskId
    summary: Text
    files_changed: tuple[NonEmptyStr, ...] = ()
    notes: str = ""
    """What was done and why, for ``attempt.md`` (the summary stands in when empty)."""
    confidence: Confidence = Confidence.MEDIUM


class TaskProgress(Payload):
    event_type = EventType.TASK_PROGRESS
    task: TaskId
    text: str


class TaskReported(Payload):
    event_type = EventType.TASK_REPORTED
    report: WorkerReport
    at: AwareDatetime | None = None
    """When the executor's turn ended (kernel clock); absent in older logs."""
    attempt_note: str | None = None
    """Excerpt of the worktree's ``attempt.md`` at that moment (WP2.7)."""
    discarded: tuple[str, ...] = ()
    """Untracked files outside the task's scope removed from the worktree before the commit
    (T-072); the verification lists them in the delivery audit."""


class TaskChecksCompleted(Payload):
    event_type = EventType.TASK_CHECKS_COMPLETED
    checks: ChecksReport
    delivery: DeliveryAudit | None = None
    """Actual changes against the report's claims; absent in logs written before WP2.6."""


class TaskVerified(Payload):
    event_type = EventType.TASK_VERIFIED
    task: TaskId


class TaskFailed(Payload):
    event_type = EventType.TASK_FAILED
    task: TaskId
    reason: Text
    at: AwareDatetime | None = None
    attempt_note: str | None = None


class TaskBlocked(Payload):
    """The delivered report asks questions; the task waits for an answer (TSK-08)."""

    event_type = EventType.TASK_BLOCKED
    task: TaskId
    questions: Annotated[tuple[Text, ...], Field(min_length=1)]


class TaskAnswered(Payload):
    event_type = EventType.TASK_ANSWERED
    task: TaskId
    answer: Text


class TaskSteered(Payload):
    """Supplementary instructions (INT-05). ``queued`` when they could not be added to a turn
    in progress (the driver cannot steer, or no turn is running): they are then delivered at the
    start of the task's next turn."""

    event_type = EventType.TASK_STEERED
    task: TaskId
    text: Text
    queued: bool = False


class InterruptReason(StrEnum):
    TIMEOUT = "timeout"
    STALLED = "stalled"
    CRASHED = "crashed"
    USER_STOP = "user_stop"
    KERNEL_RESTART = "kernel_restart"
    TRANSIENT_ERROR = "transient_error"
    REPO_NOT_READY = "repo_not_ready"
    """The project is not a Git repository or has no commits yet."""
    RATE_LIMITED = "rate_limited"
    """The vendor hit a usage limit; the task goes to ``paused_quota``, not ``interrupted``
    (5.3, EXE-09: not counted as a failure)."""


class TaskInterrupted(Payload):
    event_type = EventType.TASK_INTERRUPTED
    task: TaskId
    reason: InterruptReason
    detail: str = ""
    until: AwareDatetime | None = None
    """For ``rate_limited``: the reset time the driver reported (display only, ADR-08)."""
    at: AwareDatetime | None = None
    """When the attempt ended (kernel clock); a restart recovery leaves it unset."""
    attempt_note: str | None = None


class TaskCancelled(Payload):
    event_type = EventType.TASK_CANCELLED
    task: TaskId
    reason: Text


class TaskCostAttributed(Payload):
    event_type = EventType.TASK_COST_ATTRIBUTED
    task: TaskId
    vendor: Vendor
    input_tokens: Tokens
    cached_tokens: Tokens = 0
    output_tokens: Tokens
    quota_pct: Annotated[float, Field(ge=0)] | None = None
    """Estimated share of the pool's weekly quota (QTA-02); an estimate, not a reading."""
    at: AwareDatetime | None = None
    """When the task ended, stamped by the kernel; the quota ledger groups tokens by it."""


class TaskReworkFlagged(Payload):
    event_type = EventType.TASK_REWORK_FLAGGED
    task: TaskId
    reason: Text
    by_task: TaskId | None = None
    """The task that redoes this one, if already submitted."""


# ---------------------------------------------------------------------------- quota


class QuotaWindowReading(FrozenModel):
    """One usage window of a vendor's quota pool, as read or estimated."""

    name: NonEmptyStr
    """``five_hour`` or ``weekly`` (the names ``reserve_pct`` uses), or a vendor's own name."""
    used_percent: Annotated[float, Field(ge=0, le=100)]
    resets_at: AwareDatetime | None = None


class ConversionSample(FrozenModel):
    """One observation for the token to quota-percent conversion (QTA-02): between two real
    readings the window rose by ``used_delta`` points while the kernel booked
    ``weighted_tokens`` tokens (cached tokens counted at their configured weight)."""

    window: NonEmptyStr
    used_delta: Annotated[float, Field(gt=0)]
    weighted_tokens: Annotated[float, Field(gt=0)]


class QuotaSnapshot(Payload):
    """The latest known state of a vendor's quota pool (QTA-01, QTA-09)."""

    event_type = EventType.QUOTA_SNAPSHOT
    vendor: Vendor
    windows: tuple[QuotaWindowReading, ...] = ()
    estimated: bool = False
    """``True``: the read failed and the windows are the last real reading plus the kernel's
    own booked consumption (QTA-09); ``False``: the vendor reported them."""
    samples: tuple[ConversionSample, ...] = ()
    """New conversion observations. Only real readings carry any."""
    carry_tokens: bool = False
    """``True``: the booked tokens produced no weekly observation because the reading had not
    moved yet (a coarse or lagging source), so the ledger keeps them for the next reading
    instead of starting over (T-060). Absent from older events, which always started over."""
    detail: str = ""
    """For an estimate, why the read failed and what to check."""
    read_at: AwareDatetime | None = None
    """When a successful read completed; absent from older events."""


class VendorPaused(Payload):
    """The vendor hit its usage limit; nothing new is dispatched to it until it resumes
    (EXE-09, QTA-10)."""

    event_type = EventType.VENDOR_PAUSED
    vendor: Vendor
    until: AwareDatetime
    """The reset time the driver reported (or the next retry when none is known)."""
    resume_at: AwareDatetime
    """When the kernel refreshes the quota and tries to resume: ``until`` plus
    ``quota.resume_delay_minutes``. The resume timer is rebuilt from this after a restart."""
    reason: str = ""


class VendorResumed(Payload):
    """The quota was refreshed after the reset; the vendor takes work again and its
    ``paused_quota`` tasks go back to ``ready``."""

    event_type = EventType.VENDOR_RESUMED
    vendor: Vendor


# ---------------------------------------------------------------------------- review


class ReviewRequested(Payload):
    """An advisory review of ``task`` was requested by the commander or the user. The kernel
    answers by submitting the review task. Its outcome never changes ``task`` (REV-02, T-063).

    Logs written before T-063 also hold requests the kernel wrote itself for a task waiting in
    ``verifying``; they replay as they were.
    """

    event_type = EventType.REVIEW_REQUESTED
    task: TaskId
    vendor: Vendor | None = None
    """The vendor the commander picked for the reviewer; ``None`` lets the router choose
    (another vendor than the author's when one is available)."""


class ReviewCompleted(Payload):
    event_type = EventType.REVIEW_COMPLETED
    task: TaskId
    review_task: TaskId
    verdict: Literal["approve", "request_changes"]
    findings: tuple[ReviewFinding, ...] = ()
    """What the reviewer found; absent in older logs and for an approval without remarks."""


# ---------------------------------------------------------------------------- integration


class IntegrationRequested(Payload):
    """``task`` was verified and its branch is to be merged into the integration branch
    (REV-03). The kernel answers with ``integration.merged`` or ``integration.conflict``."""

    event_type = EventType.INTEGRATION_REQUESTED
    task: TaskId


class IntegrationMerged(Payload):
    event_type = EventType.INTEGRATION_MERGED
    task: TaskId
    commit: NonEmptyStr
    """The integration branch tip after the merge."""


class MainlineMergeRequested(Payload):
    """A commander asks to merge the integration branch of ``mission`` into the project's
    mainline, on the strength of the approved ``merge_main`` approval ``approval`` (T-069). One
    approval allows one merge: the kernel answers with ``mainline.merged``, or with
    ``mainline.merge_failed`` after which the approval can be used again."""

    event_type = EventType.MAINLINE_MERGE_REQUESTED
    approval: ApprovalId
    mission: MissionId
    """The mission whose integration branch is merged."""


class MainlineMerged(Payload):
    event_type = EventType.MAINLINE_MERGED
    approval: ApprovalId
    mission: MissionId
    branch: NonEmptyStr
    """The integration branch that was merged."""
    mainline: NonEmptyStr
    """The branch checked out in the project directory, which received the merge."""
    commit: NonEmptyStr
    """The mainline tip after the merge."""
    fast_forward: bool = False
    already_merged: bool = False
    """The mainline already held everything on the branch: nothing changed."""
    skills_committed: tuple[NonEmptyStr, ...] = ()
    """Orchestra skill files the kernel committed first ("chore: refresh Orchestra skills")."""


class MainlineMergeFailed(Payload):
    """The merge was not done and the mainline is as it was (T-069)."""

    event_type = EventType.MAINLINE_MERGE_FAILED
    approval: ApprovalId
    mission: MissionId
    reason: NonEmptyStr
    files: tuple[NonEmptyStr, ...] = ()
    """The conflicting paths, when a conflict is why."""


class IntegrationConflict(Payload):
    """The merge of ``task`` could not be completed and was aborted (REV-04).

    ``files`` are the conflicting paths. ``resolution_task`` is the conflict task that resolves
    them. A merge that failed for another reason has no files and no task: ``reason`` says why,
    and the merge can be requested again once the cause is fixed.
    """

    event_type = EventType.INTEGRATION_CONFLICT
    task: TaskId
    files: tuple[NonEmptyStr, ...] = ()
    reason: str = ""
    resolution_task: TaskId | None = None


# ---------------------------------------------------------------------------- jobs


class JobStarted(Payload):
    event_type = EventType.JOB_STARTED
    job: JobId
    task: TaskId
    name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
    cmd: NonEmptyStr
    pid: Annotated[int, Field(gt=0)] | None = None
    log_path: NonEmptyStr
    cwd: str | None = None
    """The directory the job runs in, where it leaves its output; absent in older logs."""


class JobFinished(Payload):
    event_type = EventType.JOB_FINISHED
    job: JobId
    exit_code: int | None
    """``None`` if the job vanished without leaving an exit code."""
    log_path: str | None = None
    """Path to the combined stdout/stderr log file; absent in logs written before WP2.9."""


class JobReattached(Payload):
    event_type = EventType.JOB_REATTACHED
    job: JobId
    pid: Annotated[int, Field(gt=0)]


# ---------------------------------------------------------------------------- decisions


class Disposition(FrozenModel):
    task: TaskId
    action: SupersedeAction


class DecisionRecorded(Payload):
    """Version 1 of a new decision."""

    event_type = EventType.DECISION_RECORDED
    record: DecisionRecord


class DecisionSuperseded(Payload):
    """Replaces ``record.supersedes`` with ``record`` and cascades to its tasks (INT-02).

    Unstarted tasks of the old version are cancelled; running ones follow ``dispositions``,
    or their spec's ``on_superseded`` if not listed; finished ones are marked superseded.
    """

    event_type = EventType.DECISION_SUPERSEDED
    record: DecisionRecord
    dispositions: tuple[Disposition, ...] = ()

    @model_validator(mode="after")
    def _well_formed(self) -> Self:
        if self.record.supersedes is None:
            raise ValueError(
                "decision.superseded needs a record whose 'supersedes' names the old version"
            )
        tasks = [d.task for d in self.dispositions]
        if len(set(tasks)) != len(tasks):
            raise ValueError("dispositions list the same task twice; give one action per task")
        return self

    @property
    def old(self) -> DecisionRef:
        assert self.record.supersedes is not None  # noqa: S101 - enforced by the validator
        return self.record.supersedes


class ProposalMade(Payload):
    """A suggestion for the commander. It leaves the referenced work unchanged."""

    event_type = EventType.PROPOSAL_MADE
    text: Annotated[str, Field(min_length=1)]
    task: TaskId | None = None
    decision: DecisionRef | None = None


class UserUtterance(Payload):
    """Verbatim input captured by a native session hook (MCP-06)."""

    event_type = EventType.USER_UTTERANCE
    harness: Vendor
    session_key: NonEmptyStr
    text: Annotated[str, Field(min_length=1)]


# ---------------------------------------------------------------------------- approvals


class ApprovalKind(StrEnum):
    """Red lines (DEC-03) and other matters that need the user's explicit approval."""

    METRIC_CHANGE = "metric_change"
    PRIMARY_METRIC_CHANGE = "primary_metric_change"
    DELETE_DATA = "delete_data"
    MERGE_MAIN = "merge_main"
    EXTERNAL_OP = "external_op"
    TASK_OVER_QUOTA = "task_over_quota"
    OVER_BUDGET = "over_budget"
    NIGHT_PLAN = "night_plan"
    REQUIREMENTS_REVIEW = "requirements_review"
    MISSION_PROPOSAL = "mission_proposal"
    MISSION_LIFECYCLE = "mission_lifecycle"
    SEAT_TRANSFER = "seat_transfer"
    REPO_INIT = "repo_init"
    NIGHT_BUDGET = "night_budget"
    TOOL_PERMISSION = "tool_permission"
    OTHER = "other"


ThreadId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,32}$")]
DEFAULT_THREAD_ID: ThreadId = "thread-1"
DEFAULT_THREAD_TITLE = "对话 1"


class SeatTransferProposal(FrozenModel):
    """For ``seat_transfer`` (CHT-12): transfer a mission's command seat between chat threads."""

    mission: MissionId
    from_thread: ThreadId
    to_thread: ThreadId
    from_thread_title: str
    to_thread_title: str
    from_holder: SessionIdentity
    to_holder: SessionIdentity


class RepoInitProposal(FrozenModel):
    """For ``repo_init``: initialize Git (if needed) and create the first commit."""

    will_init: bool
    commit_message: NonEmptyStr
    files: tuple[str, ...] = ()
    total_files: int = 0
    warnings: tuple[str, ...] = ()


class ExpectedImpact(FrozenModel):
    """What the caller of ``:complete`` saw in the preview and agreed to (T-047)."""

    withdrawn_tasks: tuple[TaskId, ...] = ()
    closed_approvals: tuple[ApprovalId, ...] = ()


class MissionLifecycleProposal(FrozenModel):
    """For ``mission_lifecycle``: activate (an old paused or draft mission), complete or reopen.
    ``pause`` is legacy: old logs hold such approvals, no command makes one any more (T-049)."""

    action: Literal["activate", "pause", "complete", "reopen"]
    reason: str = ""
    expected_impact: ExpectedImpact | None = None
    """For ``complete``: the impact the card listed. Approving it completes the mission only if
    the impact is still this one (T-049)."""


ProposalResolutionMode = Literal["activate", "pause_and_activate", "draft"]


UnattendedBudgetPct = Annotated[float, Field(ge=0, le=50)]
MAX_PLAN_MINUTES = 7 * 24 * 60
"""The longest an unattended run may last (T-064): one week."""
"""Share of each pool's weekly quota a run may spend: 0 to 50 percent."""


class NightBudgetProposal(FrozenModel):
    """For ``night_budget`` (T-054b): the budget a commander asks for the run of plan ``plan``."""

    plan: ApprovalId
    budget_pct: UnattendedBudgetPct


class ToolPermissionRequest(FrozenModel):
    """For ``tool_permission`` (T-079): a chat brain's CLI asks to use a tool. The command or
    path is shown to the user as it is; nothing else of the call is kept in the log."""

    brain: Vendor
    """The brain whose CLI asked (``claude`` or ``agy``, the harness of Claude and Gemini)."""
    thread: ThreadId
    tool: NonEmptyStr
    summary: Text
    """The command, or the path, or the URL the call concerns."""
    reason: str = ""
    """Why the call needs the user (which rule asked)."""


class ApprovalRequested(Payload):
    """If ``task`` is given, that task is held in ``blocked`` until the approval is resolved
    (DEC-07); a rejection cancels it."""

    event_type = EventType.APPROVAL_REQUESTED
    approval: ApprovalId
    kind: ApprovalKind
    question: Text
    task: TaskId | None = None
    decision: DecisionRef | None = None
    mission_update: MissionSpec | None = None
    """For a red-line change of the mission description (``metric_change``,
    ``primary_metric_change``): the full new description, which takes effect in the event that
    approves it (DEC-03)."""

    requirements_sha256: TokenHash | None = None
    """Exact requirements file revision presented for PRJ-06 review."""

    proposed_mission: MissionProposalSpec | None = None
    """For ``mission_proposal`` (PRJ-02a): the proposed mission spec without an id."""

    budget_warnings: tuple[str, ...] = ()
    """For ``mission_proposal`` (PRJ-02a): warnings when budget exceeds available weekly quota."""

    seat_transfer: SeatTransferProposal | None = None
    """For ``seat_transfer`` (CHT-12): pending transfer between two hosted chat threads."""

    repo_init: RepoInitProposal | None = None
    """For ``repo_init``: details of the repository initialization and first commit."""

    mission_lifecycle: MissionLifecycleProposal | None = None
    """For ``mission_lifecycle``: requested transition and optional pause reason."""

    night_budget: NightBudgetProposal | None = None
    """For ``night_budget`` (T-054b): the budget the commander proposes for the run."""

    merge_mission: MissionId | None = None
    """For ``merge_main`` (T-069): the mission whose integration branch is merged into the
    mainline once the user agrees. Absent in older logs."""

    tool_permission: ToolPermissionRequest | None = None
    """For ``tool_permission`` (T-079): the call a brain's CLI wants to make."""


class ApprovalResolved(Payload):
    event_type = EventType.APPROVAL_RESOLVED
    approval: ApprovalId
    approved: bool
    consent: UserConsent
    """For the native channel, ``consent.question`` must repeat the request's question."""

    utterance_seq: Annotated[int, Field(gt=0)] | None = None
    """Event sequence of optional hook evidence, independent of the consent decision."""

    resolution_mode: ProposalResolutionMode | None = None
    """For ``mission_proposal`` (PRJ-02a): ``activate``. ``pause_and_activate`` and ``draft`` are
    legacy values that old logs hold; the command layer refuses them (T-049)."""

    selected: tuple[Annotated[int, Field(ge=0)], ...] | None = None
    """For a ``night_plan`` that lists drafts (T-060): the drafts the user left ticked, by
    position; ``None`` approves all of them. Only these are submitted."""

    at: AwareDatetime | None = None
    """For a ``night_plan``: the kernel's clock when the user approved (T-064). A plan written
    as a duration runs that long from this moment. Absent in older logs."""

    ends_in_minutes: Annotated[int, Field(ge=1, le=MAX_PLAN_MINUTES)] | None = None
    ends_at: AwareDatetime | None = None
    budget_pct: UnattendedBudgetPct | None = None
    """For a ``night_plan``: changes the user asked for with the approval (T-064): the run lasts
    ``ends_in_minutes`` from ``at``, or ends at ``ends_at``; ``budget_pct`` replaces the plan's.
    At most one of the two end fields."""

    @model_validator(mode="after")
    def _one_end(self) -> Self:
        if self.ends_in_minutes is not None and self.ends_at is not None:
            raise ValueError("an approval changes the end by ends_in_minutes or ends_at, not both")
        return self


# ---------------------------------------------------------------------------- knowledge, plans


class KnowledgeWritten(Payload):
    """An entry of the project's shared knowledge base (PRJ-07). The kernel writes it to
    ``.orchestra/knowledge/`` after the event is committed."""

    event_type = EventType.KNOWLEDGE_WRITTEN
    title: Text
    body: Text
    author: NonEmptyStr
    """Who wrote it, e.g. ``claude-code session a1b2`` or ``user (console)``."""
    source_task: TaskId | None = None
    source_decision: DecisionRef | None = None


class MissionDocWritten(Payload):
    """A document of the mission's ``docs/`` folder was written through the kernel (T-071). The
    text is not in the event, only what identifies it; the writer is the envelope's actor."""

    event_type = EventType.MISSION_DOC_WRITTEN
    name: NonEmptyStr
    sha256: TokenHash
    size: Annotated[int, Field(ge=0)]
    """Bytes written."""


class PlanUpdated(Payload):
    """The new plan text of the branch named in the envelope; written to the branch's
    ``plan.md`` after the event is committed."""

    event_type = EventType.PLAN_UPDATED
    text: Text
    sha256: TokenHash
    """SHA-256 of ``text`` (UTF-8), the hash that detects edits made outside the tool."""


class ScoreboardItemAdded(Payload):
    """A line is added to the mission's scoreboard (T-052). The command layer picks ``item``
    from the counter in the state; the reducer rejects an id that is not the next one."""

    event_type = EventType.SCOREBOARD_ITEM_ADDED
    item: Annotated[str, StringConstraints(pattern=r"^s[1-9][0-9]*$")]
    title: ScoreboardTitle
    note: ScoreboardNote | None = None


class ScoreboardItemUpdated(Payload):
    """Exactly one of a new title, a new note (empty text clears it) or the done flag."""

    event_type = EventType.SCOREBOARD_ITEM_UPDATED
    item: Annotated[str, StringConstraints(pattern=r"^s[1-9][0-9]*$")]
    title: ScoreboardTitle | None = None
    note: ScoreboardNote | None = None
    done: bool | None = None

    @model_validator(mode="after")
    def _exactly_one_change(self) -> Self:
        given = [x for x in (self.title, self.note, self.done) if x is not None]
        if len(given) != 1:
            raise ValueError(
                "a scoreboard update changes exactly one of title, note and done; "
                "send separate updates for the others"
            )
        return self


class ScoreboardItemRemoved(Payload):
    event_type = EventType.SCOREBOARD_ITEM_REMOVED
    item: Annotated[str, StringConstraints(pattern=r"^s[1-9][0-9]*$")]


# ---------------------------------------------------------------------------- group chat


class _GeminiAlias(StrEnum):
    """Base of the enums that name the Gemini member. Logs and configuration files written before
    T-076 call it ``hydrogen`` (after the model it ran); ``_missing_`` maps that value on read,
    so old files keep loading. Nothing rewrites them."""

    @classmethod
    def _missing_(cls, value: object) -> "_GeminiAlias | None":
        if isinstance(value, str) and value.strip().lower() == LEGACY_GEMINI:
            return cls("gemini")
        return None


LEGACY_GEMINI = "hydrogen"
"""The old value of the Gemini member (before T-076): still read, never written."""


def current_member_value(raw: object) -> object:
    """``raw`` with the old name of the Gemini member mapped to the current one, for code that
    reads a stored payload as plain data instead of through its model."""
    return "gemini" if raw == LEGACY_GEMINI else raw


class ChatMember(_GeminiAlias):
    """The members of the project's group chat (CHT-01): the user and three brains."""

    USER = "user"
    CLAUDE = "claude"
    GEMINI = "gemini"
    CODEX = "codex"

    @property
    def is_brain(self) -> bool:
        return self is not ChatMember.USER


class ChatAuthor(_GeminiAlias):
    """Who wrote a chat message: a member, or the kernel's system reports."""

    USER = "user"
    CLAUDE = "claude"
    GEMINI = "gemini"
    CODEX = "codex"
    SYSTEM = "system"


class BothMode(StrEnum):
    """How the brains answer one user message (CHT-04); the user switches it on by hand."""

    SEQUENTIAL = "sequential"
    """The second brain sees the first one's answer."""
    BLIND = "blind"
    """Each answers without seeing the other; both answers are revealed together."""


class ChatKind(StrEnum):
    MESSAGE = "message"
    REPORT = "report"
    """A system report (CHT-07)."""
    NOTES = "notes"
    """A brain's working notes between tool calls; folded in the console (CHT-06)."""


MessageId = Annotated[str, StringConstraints(pattern=r"^C-\d{4,}$")]
"""A chat message, e.g. ``C-0001``; allocated by the kernel from the chat state."""


def _project_relative(path: str) -> str:
    posix, windows = PurePosixPath(path), PureWindowsPath(path)
    if (
        posix.is_absolute()
        or windows.is_absolute()
        or windows.drive
        or windows.root
        or ".." in posix.parts
        or ".." in windows.parts
    ):
        raise ValueError(
            f"attachment {path!r} must be a path relative to the project without '..'; "
            f"use the path the upload was stored under"
        )
    return path


ProjectPath = Annotated[str, StringConstraints(min_length=1), AfterValidator(_project_relative)]
"""A file inside the project, relative to its root."""


class ChatReportInfo(FrozenModel):
    """What a system report is about (CHT-07). ``source_seq`` names the event that caused the
    report; the reducer accepts one report per source event, so a restart cannot repeat one."""

    source_type: NonEmptyStr
    source_seq: Annotated[int, Field(ge=1)] | None = None
    task: TaskId | None = None
    status: NonEmptyStr
    summary: Text


class ChatThreadCreated(Payload):
    """A new conversation thread in the project's group chat (CHT-11)."""

    event_type = EventType.CHAT_THREAD_CREATED
    thread: ThreadId
    title: Text


class ChatThreadRenamed(Payload):
    """The user gave a conversation thread another title (CHT-11), by hand or by the cheapest
    model's suggestion."""

    event_type = EventType.CHAT_THREAD_RENAMED
    thread: ThreadId
    title: Text


class ChatThreadHidden(Payload):
    """The user deleted a conversation thread (CHT-11). Deleting only hides it: the messages
    stay in the log and a replay of an older log never meets this event."""

    event_type = EventType.CHAT_THREAD_HIDDEN
    thread: ThreadId


class ChatMessage(Payload):
    """One message of the group chat. ``round`` is the round it belongs to: a user message
    opens a new round, or, as an interjection, joins the round of the brain it is for (CHT-08);
    brain messages carry the round they answer; ``0`` is outside any round (system reports,
    a brain speaking on its own). The receivers (``to``) are recorded, not recomputed, so a
    replay never depends on configuration (ADR-08)."""

    event_type = EventType.CHAT_MESSAGE
    id: MessageId
    thread: ThreadId = DEFAULT_THREAD_ID
    author: ChatAuthor
    text: Text
    mentions: tuple[ChatMember, ...] = ()
    both: BothMode | None = None
    attachments: tuple[ProjectPath, ...] = ()
    round: Annotated[int, Field(ge=0)]
    kind: ChatKind = ChatKind.MESSAGE
    sealed: bool = False
    """A blind answer: hidden from the other brain, and shown masked in the console, until
    ``chat.revealed``."""
    report: ChatReportInfo | None = None
    queued_for: tuple[ChatMember, ...] = ()
    """Receivers that are still busy with an earlier round: the message waits for them."""
    to: tuple[ChatMember, ...] = ()
    """The brains the user's message is for (CHT-03); empty for every other author."""

    @model_validator(mode="after")
    def _well_formed(self) -> Self:
        brains = {ChatAuthor.CLAUDE, ChatAuthor.GEMINI, ChatAuthor.CODEX}
        if (self.kind is ChatKind.REPORT) != (self.author is ChatAuthor.SYSTEM):
            raise ValueError("only the system writes reports, and every system message is one")
        if (self.report is None) != (self.kind is not ChatKind.REPORT):
            raise ValueError("a report message carries 'report', every other kind must not")
        if self.kind is ChatKind.NOTES and self.author not in brains:
            raise ValueError("working notes come from a brain")
        if self.sealed and not (self.kind is ChatKind.MESSAGE and self.author in brains):
            raise ValueError("only a brain's answer can be sealed")
        if self.author is ChatAuthor.USER:
            if self.round < 1 or not self.to:
                raise ValueError("a user message needs a round of 1 or more and its receivers")
            if any(not member.is_brain for member in self.to) or len(set(self.to)) != len(self.to):
                raise ValueError("'to' lists each receiving brain once")
            if self.both is not None and len(self.to) < 2:
                # Old logs say "both" for the two brains of their day, so the check cannot be
                # "every brain of today": a both-answer round has at least two receivers.
                raise ValueError("a both-answer round is for at least two brains")
            if not set(self.queued_for) <= set(self.to):
                raise ValueError("'queued_for' must be among the receivers")
        else:
            if self.to or self.queued_for or self.both is not None:
                raise ValueError("only a user message has receivers, a queue or 'both'")
            if self.author is ChatAuthor.SYSTEM and self.round != 0:
                raise ValueError("a system report belongs to no round")
        return self


class ChatProgress(Payload):
    """One ``<progress>`` of a brain, shown at once (CHT-06)."""

    event_type = EventType.CHAT_PROGRESS
    round: Annotated[int, Field(ge=0)]
    author: ChatMember
    text: Text
    thread: ThreadId = DEFAULT_THREAD_ID

    @model_validator(mode="after")
    def _brain(self) -> Self:
        if not self.author.is_brain:
            raise ValueError("progress comes from a brain")
        return self


class ChatDelivered(Payload):
    """The transport confirmed that ``member`` received every message up to ``upto_seq`` that
    was for it; the member's cursor moves there (CHT-02)."""

    event_type = EventType.CHAT_DELIVERED
    member: ChatMember
    upto_seq: Annotated[int, Field(ge=1)]
    uncertain: bool = False
    """The package may have reached the member before (it was sent again, marked as such)."""
    thread: ThreadId = DEFAULT_THREAD_ID

    @model_validator(mode="after")
    def _brain(self) -> Self:
        if not self.member.is_brain:
            raise ValueError("only a brain is sent messages")
        return self


class ChatRevealed(Payload):
    """Both answers of a blind round are finished; they become visible together (CHT-04)."""

    event_type = EventType.CHAT_REVEALED
    round: Annotated[int, Field(ge=1)]
    thread: ThreadId = DEFAULT_THREAD_ID


class BrainConfigured(Payload):
    """The user chose the model and thinking effort of a chat brain (CON-06). The choice is
    checked against the configured whitelist when it is made; a replay takes it as recorded
    (ADR-08), so a later change of the configuration never rewrites history."""

    event_type = EventType.BRAIN_CONFIGURED
    member: ChatMember
    model: NonEmptyStr
    """The model alias (``opus``), not the vendor's model id."""
    effort: NonEmptyStr
    thread: ThreadId | None = None
    """``None``: the project default (what an event written before T-075 means). A conversation:
    the choice applies in that conversation only (T-075)."""
    reset: bool = False
    """With a ``thread``: drop that conversation's own choice so the default applies again.
    ``model`` and ``effort`` then only record what was in force."""

    @model_validator(mode="after")
    def _brain(self) -> Self:
        if not self.member.is_brain:
            raise ValueError("only a brain has a model")
        if self.reset and self.thread is None:
            raise ValueError("reset needs the conversation whose choice is dropped")
        return self


class BrainSessionStarted(Payload):
    """The kernel opened (or resumed under another model or effort) a chat brain's harness
    session; the id is what a restarted kernel resumes (CHT-01)."""

    event_type = EventType.BRAIN_SESSION_STARTED
    member: ChatMember
    session_id: NonEmptyStr
    model: NonEmptyStr
    effort: NonEmptyStr
    thread: ThreadId = DEFAULT_THREAD_ID
    instructions: str | None = None
    """Version of the instructions, skill and tools the session started with (T-050); absent in
    logs written before, which count as a version no current one equals."""

    @model_validator(mode="after")
    def _brain(self) -> Self:
        if not self.member.is_brain:
            raise ValueError("only a brain has a session")
        return self


class BrainWakeMoved(Payload):
    """Where a hosted brain's wakes stand (CHT-10): per mission whose command seat it holds,
    the last event it has been woken for. Written when a wake turn starts and when the brain is
    first seen holding a seat, so a restarted kernel neither forgets a wake that was waiting in
    the batching window nor wakes the brain twice for the same events."""

    event_type = EventType.BRAIN_WAKE_MOVED
    member: ChatMember
    cursors: dict[MissionId, Annotated[int, Field(ge=0)]]
    thread: ThreadId = DEFAULT_THREAD_ID

    @model_validator(mode="after")
    def _brain(self) -> Self:
        if not self.member.is_brain:
            raise ValueError("only a brain is woken")
        return self


class PresenceSet(Payload):
    """The user says they are away, or back (T-079). While away (or while an unattended run is
    active) a question about a tool is not put to them and not waited for. A message of the
    user in the chat also ends the away state: the reducer does that, no event is written for
    it."""

    event_type = EventType.PRESENCE_SET
    away: bool


ToolPermissionDeferredReason = Literal["away", "timeout", "stopped"]
"""Why the CLI was answered no without the user's answer: they are away, did not answer in
time, or stopped the turn."""


class ToolPermissionDeferred(Payload):
    """The CLI that asked about a tool was told no (T-079). ``away`` and ``timeout`` leave the
    approval card pending: the user may still allow it, and the brain is then told it may run the
    call. ``stopped`` ends the approval as rejected (the user stopped the turn)."""

    event_type = EventType.TOOL_PERMISSION_DEFERRED
    approval: ApprovalId
    reason: ToolPermissionDeferredReason


class ToolPermissionNotified(Payload):
    """The brain was told how the user answered a question that had gone unanswered (T-079), so
    a restart does not tell it again."""

    event_type = EventType.TOOL_PERMISSION_NOTIFIED
    approval: ApprovalId


class ToolPermissionReuseGranted(Payload):
    """The user allowed a call (T-080): the same brain in the same thread may run the identical
    call once more without a new card, until ``until`` (the kernel's clock plus
    ``chat.permissions.reuse_minutes``, fixed here so a replay needs no clock)."""

    event_type = EventType.TOOL_PERMISSION_REUSE_GRANTED
    approval: ApprovalId
    until: AwareDatetime


class ToolPermissionReused(Payload):
    """The one repeat an approved call allowed was used (T-080): it is spent."""

    event_type = EventType.TOOL_PERMISSION_REUSED
    approval: ApprovalId


class BrainTurnStopped(Payload):
    """The user pressed stop (T-050): the turns the named brains are answering in ``thread`` are
    ended. Only the user writes it; it changes no state. The brain's session stays: its next
    message continues the conversation. Work orders it dispatched are not affected."""

    event_type = EventType.BRAIN_TURN_STOPPED
    thread: ThreadId = DEFAULT_THREAD_ID
    members: Annotated[tuple[ChatMember, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def _brains(self) -> Self:
        if not all(member.is_brain for member in self.members):
            raise ValueError("only a brain's turn can be stopped")
        if len(set(self.members)) != len(self.members):
            raise ValueError("list each brain once")
        return self


class BrainTurnUsage(Payload):
    """The tokens one finished turn of a hosted chat brain used (QTA-09). The log keeps the
    thread, the round and the missions whose command seat the brain's session held, so the
    console can tell a brain's chat from its work as a commander. A turn whose driver reported
    no tokens writes no event: nothing is recorded that was not measured."""

    event_type = EventType.BRAIN_TURN_USAGE
    member: ChatMember
    thread: ThreadId = DEFAULT_THREAD_ID
    round: Annotated[int, Field(ge=0)] = 0
    """The round the turn answered; ``0`` for a wake turn outside any round."""
    input_tokens: Tokens = 0
    cached_tokens: Tokens = 0
    output_tokens: Tokens = 0
    missions: tuple[MissionId, ...] = ()
    """Missions whose command seat the session held when the turn ended."""
    at: AwareDatetime | None = None
    """When the turn ended, stamped by the kernel from its injected clock."""
    purpose: Literal["chat", "title"] = "chat"
    """``title``: the one-shot call that named a conversation (T-046), not a chat turn. Logs
    written before the field existed have none and read as ``chat``."""

    @model_validator(mode="after")
    def _brain(self) -> Self:
        if not self.member.is_brain:
            raise ValueError("only a brain has chat turns")
        return self


# ---------------------------------------------------------------------------- system


class AutonomyLevel(StrEnum):
    """Project-level autonomy mode: ``auto`` (default) or ``ask``."""

    AUTO = "auto"
    ASK = "ask"


class ProjectAutonomySet(Payload):
    """The user, or a brain session at the user's explicit request, switched the project's autonomy
    level (T-061)."""

    event_type = EventType.PROJECT_AUTONOMY_SET
    autonomy: AutonomyLevel


ReservePercent = Annotated[float, Field(ge=0, le=50)]
"""A quota reserve the user may set: 0 to 50 percent of a window."""


class ProjectReserveSet(Payload):
    """The user, or a brain session at the user's explicit request, set the project's quota
    reserve (QTA-03, T-061). Work orders submitted afterwards carry
    these values; work orders that already exist keep theirs."""

    event_type = EventType.PROJECT_RESERVE_SET
    five_hour: ReservePercent
    weekly: ReservePercent


class UnattendedStatus(StrEnum):
    """Where a project's unattended run stands (T-054a)."""

    PLANNED = "planned"
    ACTIVE = "active"
    ENDED = "ended"


DEFAULT_UNATTENDED_BUDGET_PCT = 20.0

UnattendedEndReason = Literal["expired", "requested", "budget_exhausted", "plan_complete"]
"""``expired``: ``ends_at`` passed (the timer fired); ``requested``: the user or commander;
``budget_exhausted``: nothing is running and every work order still open is held back by the
budget; ``plan_complete``: every work order of the plan has reached an end state. The kernel
alone writes the other three (T-055)."""

UnattendedDeferralKind = Literal["needs_approval", "unplanned_approval", "budget", "dropped_draft"]
"""Why an item was put off until morning (T-055): ``needs_approval``, a dispatch that needs the
user's confirmation (a red line); ``unplanned_approval``, an approval request outside the
approved plan; ``budget``, a work order the run's budget keeps from dispatch;
``dropped_draft``, a draft of the plan that could not be submitted when the run began (T-060)."""


class UnattendedPlanned(Payload):
    """The commander (or user) put a plan to the user: work order drafts to run unattended, the
    time the run ends and the budget. The night-plan approval ``approval`` carries the question;
    the run starts when the user approves it, and only the drafts the user left ticked are
    submitted (T-060). ``drafts`` are written like ``task_dispatch`` items, without a number: the
    kernel submits them, and allocates the numbers, after the approval. ``tickets`` names work
    orders that already existed when the plan was made; only older logs have them."""

    event_type = EventType.UNATTENDED_PLANNED
    approval: ApprovalId
    tickets: Annotated[tuple[TaskId, ...], Field(max_length=100)] = ()
    drafts: Annotated[tuple[TaskSubmission, ...], Field(max_length=100)] = ()
    budget_pct: UnattendedBudgetPct = DEFAULT_UNATTENDED_BUDGET_PCT
    ends_at: AwareDatetime
    duration_minutes: Annotated[int, Field(ge=1, le=MAX_PLAN_MINUTES)] | None = None
    """Set when the plan was written as a duration (T-064): the run lasts this long from the
    moment the user approves, and ``ends_at`` is only what it would be if approved at once."""
    thread: ThreadId | None = None
    """The conversation the plan was proposed in (T-062): the plan card's report and the morning
    report go there. Absent in older logs and for a plan not proposed from a hosted chat."""

    @model_validator(mode="after")
    def _distinct_tickets(self) -> Self:
        if not self.tickets and not self.drafts:
            raise ValueError("a plan lists work order drafts (or, in older logs, tickets)")
        if len(set(self.tickets)) != len(self.tickets):
            raise ValueError("a plan lists each work order once")
        if any(draft.id is not None for draft in self.drafts):
            raise ValueError("a draft has no work order number: the kernel allocates it")
        return self


class UnattendedStarted(Payload):
    """The approved plan ``approval`` is now running. Since T-060 the kernel writes this right
    after the user approves the card; before that, the commander started it (``op=start``)."""

    event_type = EventType.UNATTENDED_STARTED
    approval: ApprovalId
    baseline: dict[Vendor, float] = Field(default_factory=dict[Vendor, float])
    """Per pool, what the work orders had spent of the weekly quota when the run began (T-054b);
    the budget counts only what is spent after that. Absent in older logs."""


class UnattendedBudgetChanged(Payload):
    """The budget of the run of plan ``approval`` changed, for this run only (T-054b). Since
    T-059 every change takes effect at once, whoever asked, and is listed in the morning report
    with ``at`` (the writer's clock; a reducer never sees the envelope time), the two values and
    ``reason``. ``requested_by`` and ``card`` exist only in older logs, where a commander's
    change waited for an approved ``night_budget`` card; the reducer still replays them."""

    event_type = EventType.UNATTENDED_BUDGET_CHANGED
    approval: ApprovalId
    previous_pct: UnattendedBudgetPct
    budget_pct: UnattendedBudgetPct
    at: AwareDatetime | None = None
    reason: Annotated[str, StringConstraints(max_length=500)] = ""
    requested_by: Literal["user", "commander"] | None = None
    card: ApprovalId | None = None


class UnattendedDeferred(Payload):
    """While the run of plan ``approval`` is active, something that needs the user was put off
    until morning instead of being asked or dispatched (T-055). It is not a failure. The envelope
    has the commit time, but a reducer never sees it, so the writer records ``at`` itself (from
    its clock; ``None`` when it had none). ``task`` is the work order concerned, if any;
    ``subject`` names what was put off (the kind of approval, or ``budget``)."""

    event_type = EventType.UNATTENDED_DEFERRED
    approval: ApprovalId
    kind: UnattendedDeferralKind
    at: AwareDatetime | None = None
    task: TaskId | None = None
    subject: NonEmptyStr
    reason: Text


class UnattendedDraftDropped(Payload):
    """A draft of the approved plan ``approval`` cannot be submitted (its mission is no longer
    active, say): the kernel gives it up instead of waiting for it forever, and says why in
    ``reason`` (T-060). ``at`` is the writer's clock, as in ``unattended.deferred``."""

    event_type = EventType.UNATTENDED_DRAFT_DROPPED
    approval: ApprovalId
    index: Annotated[int, Field(ge=0)]
    title: NonEmptyStr
    reason: Text
    at: AwareDatetime | None = None


class UnattendedEnded(Payload):
    """The run of plan ``approval`` is over (or the plan was withdrawn before it started).
    ``spent`` is, per pool, what the run used of the weekly quota (T-055); absent in older logs
    and when the kernel had no configuration to estimate with."""

    event_type = EventType.UNATTENDED_ENDED
    approval: ApprovalId
    reason: UnattendedEndReason
    spent: dict[Vendor, float] = Field(default_factory=dict[Vendor, float])
    started: bool = True
    """``False``: the plan was withdrawn before the run began (absent in older logs)."""


class CommandRejected(Payload):
    """A command that failed validation; it changed nothing (3.3, NFR-20)."""

    event_type = EventType.COMMAND_REJECTED
    command: NonEmptyStr
    code: NonEmptyStr
    reason: Text
    hint: str = ""
    rejected_type: EventType | None = None
    """The event the command would have written, if it got that far."""


# ---------------------------------------------------------------------------- personal requests


class AcceptedAsk(FrozenModel):
    """One target of a submitted personal request: its id and the models frozen at
    acceptance (COOP-23). The message itself is not in the log (T-093)."""

    id: AskId
    target: Vendor
    model: ModelReport = ModelReport()
    effort: str | None = None
    prompt_chars: Annotated[int, Field(ge=0)] = 0
    continue_from: AskId | None = None
    """The earlier request whose session this one continues (COOP-24); ``None`` for a new
    session (and in every event written before T-106)."""


class AskAccepted(Payload):
    """A personal request was accepted (one submission, one or two targets). The prompt, the
    working directory and the answer stay in the private store under the state directory;
    ``input_hash`` (SHA-256 of the canonical input) is what a retried ``request_key`` is
    compared by."""

    event_type = EventType.ASK_ACCEPTED
    request_key: RequestKey
    source: AskSource
    input_hash: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    items: Annotated[tuple[AcceptedAsk, ...], Field(min_length=1, max_length=2)]
    at: AwareDatetime
    parent: AskParent | None = None
    """The console member turn that asked (13.6, T-127), resolved by the service from the MCP
    session at acceptance; ``None`` when no member matches, and in every event before T-127."""
    wake: bool = False
    """T-181: the finished request is handed back to ``parent``'s member by the console (a
    delegation notice, waking the member if idle). Only new code sets it, with ``parent``; a log
    written before T-181 never has it, so replaying that log wakes no one."""


class AskStarted(Payload):
    """The kernel is starting the target session of a request (written before it starts)."""

    event_type = EventType.ASK_STARTED
    id: AskId
    at: AwareDatetime


class AskProgress(Payload):
    """What is known of a running request: the target's session and process (for the check at
    restart), and how much it has produced. Lengths and counts only, never the text."""

    event_type = EventType.ASK_PROGRESS
    id: AskId
    session: NonEmptyStr | None = None
    pid: Annotated[int, Field(ge=1)] | None = None
    pid_token: int | None = None
    """The process's creation time as the OS reports it, so a reused pid is not taken for it."""
    chars: Annotated[int, Field(ge=0)] = 0
    steps: Annotated[int, Field(ge=0)] = 0


class AskCancelRequested(Payload):
    """Someone asked to stop a running request; ``cancelled`` is written once the stop is
    confirmed (architecture 1.3)."""

    event_type = EventType.ASK_CANCEL_REQUESTED
    id: AskId
    source: AskSource


class AskFinished(Payload):
    """The one terminal event of a request. ``denied`` holds the refused actions by kind only
    (the detail is in the private store); ``reason`` is the kernel's own sentence, never the
    vendor's text."""

    event_type = EventType.ASK_FINISHED
    id: AskId
    status: AskStatus
    observed_model: NonEmptyStr | None = None
    denied: tuple[DeniedAction, ...] = ()
    answer_chars: Annotated[int, Field(ge=0)] = 0
    reason: str | None = None
    hint: str | None = None
    resumes_at: AwareDatetime | None = None
    """T-186: when the driver said the quota resets, for a request that ended on a rate limit.
    Only the driver's structured value, never read out of the answer."""
    at: AwareDatetime

    @model_validator(mode="after")
    def _terminal(self) -> Self:
        if self.status not in TERMINAL_ASK_STATUSES:
            raise ValueError(
                f"ask.finished needs a final status, not {self.status.value}; use one of "
                + ", ".join(sorted(s.value for s in TERMINAL_ASK_STATUSES))
            )
        return self


class AskDelivered(Payload):
    """Final results reached the MCP session that asked for them (COOP-26, T-121): one event
    per claim or per ``ask`` / ``ask_get`` answer, never one per request. ``source`` is that
    session; ``level`` says whether it got a short notice or the result itself. Ids only."""

    event_type = EventType.ASK_DELIVERED
    ids: Annotated[tuple[AskId, ...], Field(min_length=1)]
    level: AskDeliveryLevel
    source: AskSource
    at: AwareDatetime


# ---------------------------------------------------------------------------- console V2
#
# Architecture 13.4. No payload here has a field for a text, a title, a path or an approval
# detail, and ``extra="forbid"`` refuses one: those are written to the private store first.

Count = Annotated[int, Field(ge=0)]


class ConsoleProjectSaved(Payload):
    """A directory was registered or renamed (its path and title are private)."""

    event_type = EventType.CONSOLE_PROJECT_SAVED
    project: ProjectId


class ConsoleConversationSaved(Payload):
    """A conversation was created, renamed, moved or hidden (its title is private)."""

    event_type = EventType.CONSOLE_CONVERSATION_SAVED
    conversation: ConversationId
    project: ProjectId | None = None
    hidden: bool = False


class ConsoleMemberSaved(Payload):
    """A member was added, or its model or effort changed (from its next turn)."""

    event_type = EventType.CONSOLE_MEMBER_SAVED
    member: MemberId
    vendor: Vendor
    model: str | None = None
    effort: str | None = None


class ConsoleMemberRemoved(Payload):
    """The user removed a member from its conversation (T-179). The member stays in the state
    (marked ``removed``): its earlier answers, quotes and delegations still name it. It cannot
    be addressed or saved again and is never bound to a session again."""

    event_type = EventType.CONSOLE_MEMBER_REMOVED
    member: MemberId


class ConsoleMessagePosted(Payload):
    """The user posted a message: a new round, or (``joins_turn``) an interjection into a
    running turn of its single recipient. ``recipients`` is the final answer order (a random
    round was shuffled before this was written). Member answers come with ``turn_ended``."""

    event_type = EventType.CONSOLE_MESSAGE_POSTED
    message: ConsoleMessageId
    round: Annotated[int, Field(ge=1)]
    recipients: Annotated[tuple[MemberId, ...], Field(min_length=1)]
    mode: RoundMode
    chars: Count
    quotes: Count = 0
    attachments: Count = 0
    client_key: ClientKey
    joins_turn: TurnId | None = None
    at: AwareDatetime


class ConsoleDelegationNoticed(Payload):
    """T-181: the console hands finished delegations of ``member`` back to it as one message of
    the service (author ``orchestra``, addressed to ``member`` alone). It joins the running turn
    (``joins_turn``, steered like an interjection), or a round of the member that no turn took
    yet, or opens a new single round. Each of ``asks`` is finished, was asked by ``member`` with
    ``wake`` set, and was not handed over yet; the message text is in the private store."""

    event_type = EventType.CONSOLE_DELEGATION_NOTICED
    message: ConsoleMessageId
    round: Annotated[int, Field(ge=1)]
    member: MemberId
    asks: Annotated[tuple[AskId, ...], Field(min_length=1)]
    chars: Count
    joins_turn: TurnId | None = None
    at: AwareDatetime


class ConsoleSessionBound(Payload):
    """The member's process is open on a native session: ``resumed`` on the bound one (same
    generation), else a new one (generation + 1, cursor 0)."""

    event_type = EventType.CONSOLE_SESSION_BOUND
    member: MemberId
    generation: Annotated[int, Field(ge=1)]
    vendor: Vendor
    session: NonEmptyStr
    resumed: bool
    at: AwareDatetime


class ConsoleSessionReleased(Payload):
    """The member's process was closed; its native session id is kept for a resume."""

    event_type = EventType.CONSOLE_SESSION_RELEASED
    member: MemberId
    generation: Annotated[int, Field(ge=1)]
    reason: ReleaseReason


class ConsoleTurnDispatched(Payload):
    """Written after the package was built and stored, before ``send``: the replayable record
    that a send may have happened. The cursor does not move until ``turn_started``."""

    event_type = EventType.CONSOLE_TURN_DISPATCHED
    turn: TurnId
    member: MemberId
    generation: Annotated[int, Field(ge=1)]
    round: Annotated[int, Field(ge=1)]
    upto_seq: Count
    messages: Count
    omitted: tuple[ConsoleMessageId, ...] = ()
    resent: tuple[ConsoleMessageId, ...] = ()
    extra: tuple[ConsoleMessageId, ...] = ()
    """``DeliveryPackage.extra``: messages of this round above ``upto_seq`` in the package."""
    at: AwareDatetime


class ConsoleTurnStarted(Payload):
    """The driver confirmed the turn (drivers/member.py says what counts): the cursor of the
    member's generation moves to the dispatched ``upto_seq``."""

    event_type = EventType.CONSOLE_TURN_STARTED
    turn: TurnId
    at: AwareDatetime


class ConsoleTurnProgress(Payload):
    """Throttled progress. Both counts are ``None`` while the round is blind and sealed."""

    event_type = EventType.CONSOLE_TURN_PROGRESS
    turn: TurnId
    chars: Count | None = None
    steps: Count | None = None


class ConsoleInterjected(Payload):
    """What became of an interjection (a ``joins_turn`` message). ``injected`` moves the cursor
    to ``upto_seq``; ``unknown`` marks the message as possibly delivered; ``queued`` makes the
    message the opener of the next round number, for the running member alone."""

    event_type = EventType.CONSOLE_INTERJECTED
    turn: TurnId
    message: ConsoleMessageId
    result: SteerResult
    upto_seq: Count | None = None


class ConsoleStopRequested(Payload):
    event_type = EventType.CONSOLE_STOP_REQUESTED
    turn: TurnId


class ConsoleTurnEnded(Payload):
    """A turn ended. ``message`` is its answer (complete or partial), stored privately first;
    ``chars`` and ``steps`` are ``None`` while the round is blind and sealed. A turn that was
    never dispatched (no session could be opened) may end here with ``open_failed``."""

    event_type = EventType.CONSOLE_TURN_ENDED
    turn: TurnId
    member: MemberId
    round: Annotated[int, Field(ge=1)]
    outcome: ConsoleTurnOutcome
    reason_code: TurnEndReason
    resets_at: AwareDatetime | None = None
    message: ConsoleMessageId | None = None
    chars: Count | None = None
    steps: Count | None = None
    at: AwareDatetime


class ConsoleHistoryReset(Payload):
    """The user asked to re-send the history: the cursor of the current generation is 0."""

    event_type = EventType.CONSOLE_HISTORY_RESET
    member: MemberId


class ConsoleRoundRevealed(Payload):
    """Every recipient of a blind round ended: its answers are public from this event on."""

    event_type = EventType.CONSOLE_ROUND_REVEALED
    conversation: ConversationId
    round: Annotated[int, Field(ge=1)]


class ConsoleApprovalOpened(Payload):
    """A member's driver asked the user; the prompt is private. Bound to one turn."""

    event_type = EventType.CONSOLE_APPROVAL_OPENED
    approval: ApprovalRef
    turn: TurnId
    member: MemberId
    generation: Annotated[int, Field(ge=1)]
    kind: ConsoleApprovalKind
    at: AwareDatetime
    expires_at: AwareDatetime


class ConsoleApprovalClosed(Payload):
    """The one answer of an approval: by the user (allowed, denied) or by the kernel (expired,
    cancelled). A second answer is refused."""

    event_type = EventType.CONSOLE_APPROVAL_CLOSED
    approval: ApprovalRef
    outcome: ApprovalOutcome
    option: NonEmptyStr | None = None
    at: AwareDatetime


class ConsoleApprovalModeSet(Payload):
    """The user chose how members are approved (T-158): for one conversation (``mode`` ``None``
    makes it follow the global default again) or, with no ``conversation``, the global default
    (``mode`` required). From each member's next turn; a running turn is not touched."""

    event_type = EventType.CONSOLE_APPROVAL_MODE_SET
    conversation: ConversationId | None = None
    mode: ApprovalMode | None = None


# ---------------------------------------------------------------------------- registry

_TYPED: tuple[type[Payload], ...] = (
    MissionCreated,
    MissionUpdated,
    MissionActivated,
    MissionPaused,
    MissionCompleted,
    MissionReopened,
    MissionWorkFinished,
    MissionAbandoned,
    SeatClaimed,
    SeatReleased,
    SeatTransferred,
    BranchCreated,
    BranchCompleted,
    BranchReopened,
    BranchHandedOver,
    RelayForwarded,
    ProposalMade,
    TaskSubmitted,
    TaskRejected,
    TaskQueued,
    TaskReady,
    TaskDeferred,
    TaskDispatched,
    TaskAccepted,
    TaskStarted,
    TaskDelivered,
    TaskProgress,
    TaskReported,
    TaskChecksCompleted,
    TaskVerified,
    TaskFailed,
    TaskBlocked,
    TaskAnswered,
    TaskSteered,
    TaskInterrupted,
    TaskCancelled,
    TaskCostAttributed,
    TaskReworkFlagged,
    ReviewRequested,
    ReviewCompleted,
    IntegrationRequested,
    IntegrationMerged,
    IntegrationConflict,
    MainlineMergeRequested,
    MainlineMerged,
    MainlineMergeFailed,
    QuotaSnapshot,
    VendorPaused,
    VendorResumed,
    JobStarted,
    JobFinished,
    JobReattached,
    DecisionRecorded,
    DecisionSuperseded,
    ApprovalRequested,
    ApprovalResolved,
    UserUtterance,
    ChatThreadCreated,
    ChatThreadRenamed,
    ChatThreadHidden,
    ChatMessage,
    ChatProgress,
    ChatDelivered,
    ChatRevealed,
    BrainConfigured,
    BrainSessionStarted,
    BrainWakeMoved,
    BrainTurnUsage,
    BrainTurnStopped,
    PresenceSet,
    ToolPermissionDeferred,
    ToolPermissionNotified,
    ToolPermissionReuseGranted,
    ToolPermissionReused,
    KnowledgeWritten,
    MissionDocWritten,
    PlanUpdated,
    ScoreboardItemAdded,
    ScoreboardItemUpdated,
    ScoreboardItemRemoved,
    ProjectAutonomySet,
    ProjectReserveSet,
    UnattendedPlanned,
    UnattendedStarted,
    UnattendedBudgetChanged,
    UnattendedDeferred,
    UnattendedDraftDropped,
    UnattendedEnded,
    CommandRejected,
    AskAccepted,
    AskStarted,
    AskProgress,
    AskCancelRequested,
    AskFinished,
    AskDelivered,
    ConsoleProjectSaved,
    ConsoleConversationSaved,
    ConsoleMemberSaved,
    ConsoleMemberRemoved,
    ConsoleMessagePosted,
    ConsoleDelegationNoticed,
    ConsoleSessionBound,
    ConsoleSessionReleased,
    ConsoleTurnDispatched,
    ConsoleTurnStarted,
    ConsoleTurnProgress,
    ConsoleInterjected,
    ConsoleStopRequested,
    ConsoleTurnEnded,
    ConsoleHistoryReset,
    ConsoleRoundRevealed,
    ConsoleApprovalOpened,
    ConsoleApprovalClosed,
    ConsoleApprovalModeSet,
)

PAYLOAD_TYPES: Mapping[EventType, type[Payload]] = MappingProxyType(
    {cls.event_type: cls for cls in _TYPED}
)
"""Event type -> payload model, for every event type with a typed payload."""

UNTYPED_EVENT_TYPES: frozenset[EventType] = frozenset(EventType) - PAYLOAD_TYPES.keys()
"""Event types whose payload is still free-form JSON (outside the M1 reducer's scope)."""


def parse_payload(event_type: EventType, payload: Mapping[str, JsonValue]) -> Payload | None:
    """Validate ``payload`` against its model; ``None`` for an untyped event type.

    Raises ``pydantic.ValidationError`` if the payload does not fit the model.
    """
    model = PAYLOAD_TYPES.get(event_type)
    if model is None:
        return None
    return model.model_validate(payload)


def typed_draft(
    payload: Payload,
    *,
    actor: Actor,
    mission: MissionId | None = None,
    branch: BranchId | None = None,
    causation: EventId | None = None,
) -> EventDraft:
    """Build the envelope for a typed payload."""
    return EventDraft(
        type=payload.event_type,
        actor=actor,
        mission=mission,
        branch=branch,
        causation=causation,
        payload=payload.model_dump(mode="json"),
    )
