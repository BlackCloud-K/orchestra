"""Request and response bodies of the kernel's local HTTP API (architecture.md 6.1).

These are the contract between the kernel server and its clients (the CLI, later the console
and the MCP proxy). Request bodies that are domain documents reuse their schemas directly:
``POST /missions`` takes a :class:`~orchestra.schemas.mission.MissionSpec`, ``POST /tasks`` a
:class:`~orchestra.schemas.spec.TaskSubmission`.
"""

from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, JsonValue, StringConstraints, model_validator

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
    Vendor,
)
from orchestra.schemas.decision import (
    AdvisorPosition,
    Alternative,
    DecisionLevel,
    QuestionAnswer,
    Resolution,
)
from orchestra.schemas.events import EventType
from orchestra.schemas.mission import (
    MissionProposalSpec,
    ScoreboardItem,
    ScoreboardNote,
    ScoreboardTitle,
)
from orchestra.schemas.payloads import (
    MAX_PLAN_MINUTES,
    ApprovalKind,
    AutonomyLevel,
    Disposition,
    ExpectedImpact,
    MissionLifecycleProposal,
    NightBudgetProposal,
    ProposalResolutionMode,
    QuotaWindowReading,
    RepoInitProposal,
    ReservePercent,
    SeatTransferProposal,
    SessionIdentity,
    ToolPermissionRequest,
    UnattendedBudgetPct,
    UnattendedDeferralKind,
    UnattendedEndReason,
    UnattendedStatus,
    UserConsent,
)
from orchestra.schemas.report import Confidence, DeliveryAudit, WorkerReport
from orchestra.schemas.spec import DecisionRef, TaskSpec, TaskSubmission, Tier

API_PREFIX = "/api/v1"


class KernelInfo(FrozenModel):
    """Contents of ``kernel.json`` in the config directory, written by a running kernel."""

    port: Annotated[int, Field(gt=0, lt=65536)]
    pid: int
    project: str
    """Absolute path of the project root the kernel serves."""
    started_at: AwareDatetime


class Receipt(FrozenModel):
    """Success response of every command: the one event the command produced (ADR-04)."""

    seq: int
    id: EventId
    type: EventType


class LifecycleReceipt(Receipt):
    """Success response of ``:activate`` and ``:reopen``: besides the event, whether the calling
    brain commands the mission now (T-075), as in :class:`MissionProposalResponse`."""

    seat_held: bool = False
    seat_token: str | None = None
    note: str | None = None
    """Why the caller was not made the commander, and what to do next; or that it is now."""


class CompletionReceipt(Receipt):
    """Success response of ``:complete``: what completing the mission withdrew and closed
    (T-047), so the commander can tell the user."""

    withdrawn_tasks: tuple[TaskId, ...] = ()
    closed_approvals: tuple[ApprovalId, ...] = ()


class TaskOutcome(FrozenModel):
    """Where a work order stands right after it was submitted (T-047): its id (the kernel
    assigns one when the caller gave none), its status, and why it was deferred or who runs it."""

    task: TaskId
    status: str
    """A ``TaskStatus`` value: ``submitted``, ``ready``, ``waiting_deps``, ``dispatched``..."""
    deferred_reason: str | None = None
    """Set when the scheduler already deferred the work order: why, and what to do."""
    vendor: Vendor | None = None
    model: str | None = None
    """Set when the work order was already dispatched: who runs it."""
    worktree: str | None = None
    """Set for a self-run work order (T-071) once its workspace is ready: where to edit."""


class TaskReceipt(Receipt, TaskOutcome):
    """Success response of ``POST /tasks``: the event and the work order's standing."""


class ApiError(FrozenModel):
    """Body of every 4xx/5xx response (NFR-20: a reason and a next step)."""

    code: str
    """``RejectCode`` value for business-rule rejections; otherwise one of ``unauthorized``,
    ``bad_host``, ``not_found``, ``invalid_request``, ``internal``."""
    reason: str
    hint: str


MissionStatusName = Literal["draft", "active", "paused", "completed"]
"""A ``MissionStatus`` value, for the status a lifecycle command expects."""


class ExpectBody(FrozenModel):
    """Optional body of ``:activate``, ``:complete`` and ``:reopen``: the status the caller saw.
    If the mission is in another status by then, the kernel refuses (T-044)."""

    expected_status: MissionStatusName | None = None


class CompleteBody(ExpectBody):
    """Body of ``POST /missions/{id}:complete``. With ``expected_impact`` the kernel refuses when
    completing would now affect other work orders or approvals than the caller saw."""

    expected_impact: ExpectedImpact | None = None


class PreviewTask(FrozenModel):
    id: TaskId
    title: str
    status: str


class PreviewApproval(FrozenModel):
    id: ApprovalId
    kind: str
    question: str


class CompletionPreview(FrozenModel):
    """Response of ``GET /missions/{id}/completion-preview``: what completing the mission would
    do right now (T-047). Nothing is changed by asking."""

    mission: MissionId
    blocking: tuple[PreviewTask, ...] = ()
    """In the active pipeline: while there are any, the mission cannot be completed."""
    withdrawn: tuple[PreviewTask, ...] = ()
    """Work orders that have not started and would be cancelled."""
    closed_approvals: tuple[PreviewApproval, ...] = ()
    """Pending approvals of the mission's work that would be rejected."""
    confirm_in_chat: bool = False
    """``True``: the caller is the mission's commander in ``auto`` mode and tells the user the
    impact and asks once before ``mission_complete``. ``False``: it calls ``mission_complete``
    at once and the kernel sends the approval card (T-051)."""


class ReasonBody(FrozenModel):
    """Body of commands that only need a reason (``:abandon``, ``:pause``, ``:cancel``)."""

    reason: Annotated[str, Field(min_length=1)]


MAX_BATCH_ITEMS = 50
"""The most work orders one batch call takes (bounds the size of one request)."""


class DispatchBatchBody(FrozenModel):
    """Body of ``POST /tasks:dispatch_batch``: work-order specs, each checked on its own so one
    bad spec does not stop the rest (T-045). They run in the given order."""

    tasks: Annotated[list[dict[str, JsonValue]], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]


class CancelBatchBody(FrozenModel):
    """Body of ``POST /tasks:cancel_batch``: one reason for every listed work order."""

    task_ids: Annotated[list[TaskId], Field(min_length=1, max_length=MAX_BATCH_ITEMS)]
    reason: Annotated[str, Field(min_length=1)]


class BatchItemResult(FrozenModel):
    """What one item of a batch call came to: its own event, or why it produced none."""

    key: str
    """The work order's id (or its position, ``#3``, when the spec has no readable id)."""
    ok: bool
    receipt: Receipt | None = None
    outcome: TaskOutcome | None = None
    """For a submitted work order: where it stands (T-047)."""
    error: ApiError | None = None


class BatchResult(FrozenModel):
    """Response of the batch endpoints. Every item is executed on its own (one event each,
    ADR-04); a failure never undoes an item that succeeded."""

    items: tuple[BatchItemResult, ...]

    @property
    def succeeded(self) -> int:
        return sum(1 for item in self.items if item.ok)

    @property
    def failed(self) -> int:
        return len(self.items) - self.succeeded


class RetryBody(FrozenModel):
    """Body of ``POST /tasks/{id}:retry``. The reason goes to the executor of the next attempt."""

    reason: str = ""
    escalate: bool = False
    """Ask for the next attempt one rung up the model ladder (T-072); off by default."""
    max_tier: Tier | None = None
    """A new cap on the ladder tier, to let an escalation pass the task's old ``max_tier``."""


class RetryReceipt(Receipt):
    """Success response of ``:retry``: which model the next attempt is expected to use and why
    (T-072), so the commander can tell the user what really happens."""

    next_route: str = ""
    """The model and effort the next dispatch is expected to pick, and the reason; says so when
    an escalation was asked for but could not happen. Empty when it cannot be told."""
    escalated: bool = False
    """The next attempt runs on a higher rung than the failed one because of this retry."""


class ReviewBody(FrozenModel):
    """Optional body of ``POST /tasks/{id}:review``: the vendor to ask for the advisory review."""

    vendor: Vendor | None = None


class IntegrationBody(FrozenModel):
    """Body of ``POST /integrations``: the verified task whose branch is merged into the
    integration branch (REV-03), or, with ``approval`` (T-069), the approved ``merge_main``
    approval that lets the integration branch of its mission be merged into the mainline."""

    task: TaskId | None = None
    approval: ApprovalId | None = None

    @model_validator(mode="after")
    def _one_of(self) -> Self:
        if (self.task is None) == (self.approval is None):
            raise ValueError("name either task (merge into the integration branch) or approval")
        return self


class MainlineMergeReceipt(Receipt):
    """Success response of the merge into the mainline (T-069): the ``mainline.merged`` event
    and where the merge went."""

    mainline: str
    branch: str
    commit: str
    fast_forward: bool = False
    already_merged: bool = False
    skills_committed: tuple[str, ...] = ()


class BranchBody(FrozenModel):
    """Body of ``POST /missions/{id}/branches``."""

    id: BranchId
    title: Annotated[str, Field(min_length=1)]


class TaskSummary(FrozenModel):
    id: TaskId
    mission: MissionId
    branch: BranchId
    title: str
    kind: str
    status: str
    """A ``TaskStatus`` value (architecture.md 4.6)."""
    vendor: Vendor | None = None
    model: str | None = None
    effort: str | None = None
    """The thinking effort of the latest dispatch (T-044)."""
    pin_vendor: Vendor | None = None
    min_tier: str | None = None
    max_tier: str | None = None
    """What the spec asks of the router; shown before the work order is dispatched."""
    pin_model: str | None = None
    pin_effort: str | None = None
    confirm_cautious: bool = False
    cautious_reason: str | None = None
    """A model the work order names, and when it is a cautious one, the user's words that
    confirmed it (T-076)."""
    superseded: bool = False
    rework: bool = False
    deferred_reason: str | None = None
    end_reason: str | None = None
    reason: str | None = None
    """The latest reason the work order is where it is, one text for the card's third line."""
    integration: str | None = None
    """An ``IntegrationStatus`` value once a merge was asked for, else ``None``."""
    self_run: bool = False
    """The commander does this work order itself (T-071)."""
    worktree: str | None = None
    """Where the commander edits while a self-run attempt runs."""


class TaskStatRow(FrozenModel):
    """One row of ``GET /stats/tasks``: what a work order was and how it went (T-058)."""

    task: TaskId
    mission: MissionId
    kind: str
    vendor: Vendor | None = None
    model: str | None = None
    effort: str | None = None
    first_verified: bool | None = None
    """Whether the first checks of the task passed; ``None`` before any checks ran."""
    review_rounds: int = 0
    quota_pct: float = 0.0
    """The weekly-quota percentage the task used (``TaskCost.quota_pct``)."""
    state: str
    """A ``TaskStatus`` value."""


class TaskDetail(FrozenModel):
    """``GET /tasks/{id}``: the summary plus the documents recorded so far."""

    summary: TaskSummary
    spec: TaskSpec
    report: WorkerReport | None = None
    checks: ChecksReport | None = None
    questions: tuple[str, ...] = ()
    delivery: DeliveryAudit | None = None
    """Changed files per git against the report's claims (WP2.6)."""
    merge_commit: str | None = None
    """The integration branch tip after the task was merged."""
    conflict_files: tuple[str, ...] = ()
    conflict_task: TaskId | None = None
    """The conflict task that resolves the task's merge conflict (REV-04)."""
    integration_note: str | None = None
    """Why the latest merge did not complete, when it failed without a conflict."""


class ApprovalSummary(FrozenModel):
    id: ApprovalId
    mission: MissionId | None = None
    kind: str
    question: str
    task: TaskId | None = None
    proposed_mission: MissionProposalSpec | None = None
    budget_warnings: tuple[str, ...] = ()
    seat_transfer: SeatTransferProposal | None = None
    repo_init: RepoInitProposal | None = None
    mission_lifecycle: MissionLifecycleProposal | None = None
    night_budget: NightBudgetProposal | None = None
    tool_permission: ToolPermissionRequest | None = None
    """For ``tool_permission`` (T-079): the call a brain's CLI wants to make."""
    deferred: str | None = None
    """For ``tool_permission``: ``away`` or ``timeout`` when the brain was told to carry on
    without the answer; the card stays until the user answers."""
    proposer_commands: bool | None = None
    """For ``mission_proposal``: whether the proposer would command the new mission, as the kernel
    judges it now (T-050). ``None`` when the proposer is unknown or the card is no proposal."""


class ScoreboardView(FrozenModel):
    """A mission's checklist with its tally (T-052)."""

    items: tuple[ScoreboardItem, ...] = ()
    done_count: int = 0
    total: int = 0


class MissionSummary(FrozenModel):
    id: MissionId
    title: str
    status: str
    """A ``MissionStatus`` value."""
    mode: str
    seat_holder: str | None = None
    """Human-readable holder of the command seat, e.g. ``claude-code session a1b2``."""
    task_counts: dict[str, int] = Field(default_factory=dict[str, int])
    """Number of tasks per status; statuses with no task are omitted."""
    branches: dict[BranchId, str] = Field(default_factory=dict[BranchId, str])
    """The mission's branches (id to title): where a task spec's ``branch`` may point."""
    branch_statuses: dict[BranchId, str] = Field(default_factory=dict[BranchId, str])
    """The mission's branch lifecycle statuses (``active`` | ``completed``)."""
    scoreboard: ScoreboardView = Field(default_factory=ScoreboardView)
    """The commander's progress checklist (T-052)."""


class JobStartBody(FrozenModel):
    """Body of ``POST /api/v1/jobs``."""

    name: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
    cmd: Annotated[tuple[NonEmptyStr, ...], Field(min_length=1)]
    cwd: NonEmptyStr


class JobSummary(FrozenModel):
    """Summary of a background job returned by ``GET /jobs`` and ``GET /status`` (TSK-11)."""

    id: JobId
    mission: MissionId
    task: TaskId
    name: str
    cmd: str
    log_path: str
    pid: int | None = None
    status: str
    exit_code: int | None = None
    on_job_done_action: str | None = None
    follow_up_task: TaskId | None = None


class UnattendedDeferralView(FrozenModel):
    """One thing an unattended run put off until morning, as ``GET /status`` shows it (T-056b);
    the same fields as the kernel's record of it."""

    at: AwareDatetime | None = None
    kind: UnattendedDeferralKind
    task: TaskId | None = None
    subject: str
    reason: str


class UnattendedDraftView(FrozenModel):
    """One work order draft of a plan, as the night-plan card lists it with a tick box (T-060):
    a line of title, no description."""

    index: int
    title: str
    vendor: Vendor | None = None
    """The executor the draft pins, if it does."""
    state: Literal["pending", "submitted", "dropped", "skipped"] = "pending"
    """``pending``: waiting for the user's tick or its turn; ``submitted``: now ``task``;
    ``dropped``: could not be submitted; ``skipped``: the user left it unticked."""
    task: TaskId | None = None


class UnattendedView(FrozenModel):
    """The project's unattended run as ``GET /status`` shows it (T-054a)."""

    status: UnattendedStatus
    approval: ApprovalId
    approved: bool = False
    """Whether the user has approved the night-plan card; the kernel starts the run then."""
    drafts: tuple[UnattendedDraftView, ...] = ()
    """The plan's drafts in plan order (T-060); empty for a plan of older logs."""
    tickets: tuple[TaskId, ...] = ()
    """The plan's work orders: those of an older plan, and the drafts submitted so far."""
    ticket_count: int = 0
    budget_pct: float
    """The run's budget: the share of each pool's weekly quota it may spend (T-054b)."""
    ends_at: AwareDatetime
    duration_minutes: int | None = None
    """Set while the plan waits for the user and was written as a duration (T-064): it ends this
    many minutes after the approval, and ``ends_at`` is only provisional."""
    deferred: tuple[UnattendedDeferralView, ...] = ()
    """What the run put off until morning, in the order it happened (T-056b)."""
    end_reason: UnattendedEndReason | None = None
    """Why the run ended; ``None`` until it has (T-056b)."""
    morning_report: str | None = None
    """The full morning report once the run has ended, written again from the state so it can
    be read at any time (T-082); ``None`` until then."""


class PresenceView(FrozenModel):
    """Whether the user counts as here (T-079)."""

    present: bool = True
    away_reason: str | None = None
    """``我先离开`` (the user said so) or ``无人值守`` (an unattended run is active)."""
    away_switch: bool = False
    """The user's own switch, apart from the unattended run."""


class PresenceBody(FrozenModel):
    """Body of ``PUT /project/presence``."""

    away: bool


class PermissionAskBody(FrozenModel):
    """Body of ``POST /permissions/ask``: Claude Code's permission-prompt call."""

    tool_name: str
    input: dict[str, object] = Field(default_factory=dict[str, object])
    tool_use_id: str | None = None


class PermissionAskResult(FrozenModel):
    """What the permission-prompt tool hands back to Claude Code."""

    behavior: Literal["allow", "deny"]
    message: str = ""
    updated_input: dict[str, object] | None = None


class StatusView(FrozenModel):
    """``GET /status``: what ``orchestra status`` and the console's status panel show (OBS-03)."""

    seq: int
    active_missions: tuple[MissionId, ...] = ()
    """Every active mission, in the order they were activated (T-049). There is no single
    "current mission" any more: several can run at once and each conversation commands one."""
    autonomy: AutonomyLevel = AutonomyLevel.AUTO
    missions: tuple[MissionSummary, ...] = ()
    tasks: tuple[TaskSummary, ...] = ()
    """Tasks of the requested mission (default: the only active one), in submission order."""
    pending_approvals: tuple[ApprovalSummary, ...] = ()
    jobs: tuple[JobSummary, ...] = ()
    unattended: UnattendedView | None = None
    """The unattended run, if one was ever planned (T-054a)."""
    presence: PresenceView = PresenceView()
    """Whether the user counts as here (T-079)."""
    kernel_now: AwareDatetime | None = None
    """The kernel's clock when this was answered, with its UTC offset: what an ``ends_at`` is
    compared with, so a commander never has to guess the time or zone (T-060)."""
    project: str | None = None
    """The name of the project's folder, which the console shows so that windows of different
    projects can be told apart (CON-11, T-073). Display only; ``None`` from older kernels."""


class RawStreamLine(FrozenModel):
    """One recorded line from a CLI child's stdout or stderr stream (OBS-02)."""

    ts: AwareDatetime
    stream: Literal["stdout", "stderr"]
    line: str


class TaskRawResponse(FrozenModel):
    """``GET /tasks/{id}/raw``: raw CLI output lines for one attempt of a task (OBS-02)."""

    task: TaskId
    attempt: Annotated[int, Field(ge=1)]
    lines: tuple[RawStreamLine, ...] = ()


# ---------------------------------------------------------------------------- M3: commander API
#
# A brain session talks to the kernel through ``orchestra mcp`` (architecture.md 3.16), which
# sends these headers with every request. The kernel turns them into a ``BrainActor``; without
# them the actor is the user at the entry named by ``X-Orchestra-Entry`` (default ``cli``).

# The longest single GET /events/wait the kernel accepts; clients wait longer in segments.
MAX_WAIT_SECONDS = 600

HEADER_ENTRY = "X-Orchestra-Entry"
"""``cli``, ``console`` or ``mcp``. ``mcp`` means: the caller is a brain session."""
HEADER_VENDOR = "X-Orchestra-Vendor"
"""With ``mcp``: the harness, a ``Vendor`` value (``claude``, ``codex``, ``agy``)."""
HEADER_SESSION = "X-Orchestra-Session"
"""With ``mcp``: the harness's own session id (AUT-01). Absent means an unknown session, which
may read but never run a commander operation."""
HEADER_SEAT_TOKEN = "X-Orchestra-Seat-Token"  # noqa: S105 - a header name, not a secret
"""With ``mcp``: the seat token from ``seat:claim``, when this session holds the seat."""

HEADER_BRAIN_ENTRY = "X-Orchestra-Brain-Entry"
"""With ``mcp``: ``chat`` when the session is a brain the kernel hosts for the group chat
(``orchestra mcp --entry chat``). The kernel believes it only for sessions it started itself."""
CHAT_BRAIN_ENTRY = "chat"
"""``SessionIdentity.entry`` of a hosted chat brain's session (CHT-05, CHT-10)."""

ENTRY_FOR_VENDOR: dict[Vendor, str] = {
    Vendor.CLAUDE: "claude-code",
    Vendor.CODEX: "codex",
    Vendor.AGY: "agy",
}
"""``SessionIdentity.entry`` of a brain session of each harness."""


class SeatGrant(FrozenModel):
    """Response of ``POST /missions/{id}/seat:claim``. The plain token is returned only here;
    the kernel keeps its SHA-256. A claim by the current holder that cannot show its token
    re-issues the token, which is how the receiving session of a ``seat:transfer`` gets one; a
    holder that proves itself gets ``already_held`` and no event."""

    receipt: Receipt | None = None
    """The ``seat.claimed`` event; ``None`` when the session already held the seat (nothing was
    written, T-045)."""
    token: str = ""
    pending_approval: ApprovalId | None = None
    deferred: bool = False
    """An unattended run put the seat transfer off until morning (T-059): no card, and the seat
    stays where it was."""
    already_held: bool = False
    """The session already holds the seat and proved it (token, or a hosted chat brain): the
    claim changed nothing and the existing token stays valid."""


class SeatReleaseBody(FrozenModel):
    reason: str = ""


class SeatTransferBody(FrozenModel):
    """``POST /missions/{id}/seat:transfer`` (AUT-03): only with the user's explicit consent."""

    to: SessionIdentity | None = None
    """Who gets the seat. Omitted (a brain session only): the caller itself, as the kernel knows
    it, so a hosted brain is registered as a chat session (T-080)."""
    consent: UserConsent


class HandoverBody(FrozenModel):
    """``POST /missions/{id}/branches/{b}:handover`` (AUT-04/05)."""

    to: SessionIdentity | None
    """``None`` hands the branch back to the commander."""
    user_quote: Annotated[str, Field(min_length=1)]


class RelayBody(FrozenModel):
    """``POST /missions/{id}/relay`` (AUT-06): user words passed verbatim to a branch owner."""

    branch: BranchId
    text: Annotated[str, Field(min_length=1)]
    source_entry: NonEmptyStr


class AnswerBody(FrozenModel):
    """``POST /tasks/{id}:answer``: answers the questions of a blocked task."""

    answer: Annotated[str, Field(min_length=1)]


class SteerBody(FrozenModel):
    """``POST /tasks/{id}:steer`` (INT-05): supplementary instructions for a running task."""

    text: Annotated[str, Field(min_length=1)]


class DecisionDraft(FrozenModel):
    """A decision as the commander writes it; the kernel assigns id, version and mission."""

    level: DecisionLevel
    title: Annotated[str, Field(min_length=1)]
    rationale: Annotated[str, Field(min_length=1)]
    alternatives: tuple[Alternative, ...] = ()
    advisors: tuple[AdvisorPosition, ...] = ()
    resolution: Resolution
    approval_qa: tuple[QuestionAnswer, ...] = ()


class SupersedeBody(FrozenModel):
    """``POST /decisions/{id}:supersede`` (INT-02): the next version of the decision."""

    draft: DecisionDraft
    dispositions: tuple[Disposition, ...] = ()
    """Running tasks not listed follow their spec's ``on_superseded``."""


class DecisionCreated(FrozenModel):
    """Response of ``POST /missions/{id}/decisions`` and ``POST /decisions/{id}:supersede``."""

    receipt: Receipt
    decision: DecisionRef


class ApprovalBody(FrozenModel):
    """``POST /missions/{id}/approvals``: the commander asks the user to approve something."""

    kind: ApprovalKind
    question: Annotated[str, Field(min_length=1)]
    task: TaskId | None = None
    merge_mission: MissionId | None = None
    """For ``merge_main`` (T-069): the mission whose integration branch is merged into the
    mainline once the user agrees. Required there, and only there."""
    requirements: str | None = None
    """For ``requirements_review`` (T-070): the text of the mission's ``requirements.md``. The
    kernel writes it (UTF-8, LF) and binds the review to the digest of what it wrote. Only the
    session that holds the mission's seat may send it."""


class ApprovalCreated(FrozenModel):
    receipt: Receipt
    approval: ApprovalId


class ApprovalDeferred(FrozenModel):
    """The answer (202) to an approval request that an active unattended run put off until the
    user is back (T-055): no card was made; ``receipt`` is of the ``unattended.deferred`` event."""

    receipt: Receipt
    deferred: Literal[True] = True
    note: str


class AutonomyBody(FrozenModel):
    """``PUT /project/autonomy``."""

    autonomy: AutonomyLevel


class AutonomyView(FrozenModel):
    """``GET /project/autonomy``."""

    autonomy: AutonomyLevel


class ReserveBody(FrozenModel):
    """``PUT /project/reserve``: the quota reserve of each window, 0 to 50 percent (T-051)."""

    five_hour: ReservePercent
    weekly: ReservePercent


class ReserveView(FrozenModel):
    """``GET /project/reserve``: the reserve work orders submitted now are held to."""

    five_hour: float
    weekly: float
    is_default: bool
    """``True``: the user never set one, these are the configuration file's values."""


class MissionProposalResponse(FrozenModel):
    """``POST /mission-proposals``: either an approval card or a directly created mission."""

    receipt: Receipt
    approval: ApprovalId | None = None
    mission: MissionId | None = None
    activated: bool = False
    seat_held: bool = False
    seat_token: str | None = None
    note: str | None = None
    """Set when the new mission has no commander because the proposer already commands another
    mission (T-049): what to do next."""
    deferred: bool = False
    """An unattended run put the proposal off until morning (T-059): no card, no mission."""


class ApprovalResolveBody(FrozenModel):
    """``POST /approvals/{id}:resolve`` (DEC-05/06). Through a native session ``consent``
    carries the question and the user's answer verbatim."""

    approved: bool
    consent: UserConsent
    resolution_mode: ProposalResolutionMode | None = None
    selected: tuple[Annotated[int, Field(ge=0)], ...] | None = None
    """For a night plan with drafts (T-060): the positions of the drafts left ticked; leave out
    to approve every draft."""
    ends_in_minutes: Annotated[int, Field(ge=1, le=MAX_PLAN_MINUTES)] | None = None
    ends_at: AwareDatetime | None = None
    budget_pct: UnattendedBudgetPct | None = None
    """For a night plan (T-064): changes made with the approval. The run lasts ``ends_in_minutes``
    from the approval, or ends at ``ends_at``; ``budget_pct`` replaces the plan's budget."""

    @model_validator(mode="after")
    def _one_end(self) -> Self:
        if self.ends_in_minutes is not None and self.ends_at is not None:
            raise ValueError("give ends_in_minutes or ends_at, not both")
        return self


class KnowledgeBody(FrozenModel):
    """``POST /missions/{id}/knowledge`` (PRJ-07). The author is the calling actor."""

    title: Annotated[str, Field(min_length=1)]
    body: Annotated[str, Field(min_length=1)]
    source_task: TaskId | None = None
    source_decision: DecisionRef | None = None


class DocBody(FrozenModel):
    """``PUT /missions/{id}/docs/{name}`` (T-071): the full text of a mission document."""

    text: str


class DocInfoView(FrozenModel):
    name: str
    size: Annotated[int, Field(ge=0)]
    sha256: str


class DocList(FrozenModel):
    docs: tuple[DocInfoView, ...] = ()


class DocView(FrozenModel):
    name: str
    text: str
    sha256: str


class DocWritten(FrozenModel):
    """Answer to a document write: the event, the digest of the bytes stored and, for
    ``requirements.md``, the review it opened (PRJ-06)."""

    receipt: Receipt
    sha256: str
    approval: ApprovalId | None = None


class DeliverBody(FrozenModel):
    """``POST /tasks/{id}:deliver`` (T-071): the commander's account of its own work."""

    summary: Annotated[str, Field(min_length=1)]
    files_changed: tuple[str, ...] = ()
    notes: str = ""
    confidence: Confidence = Confidence.MEDIUM


class PlanBody(FrozenModel):
    """``POST /missions/{id}/plans``: replaces the plan text of one branch."""

    branch: BranchId
    text: Annotated[str, Field(min_length=1)]


class ScoreboardBody(FrozenModel):
    """``POST /missions/{id}/scoreboard`` (T-052): one change to the progress checklist.

    ``add`` needs ``title``; ``update`` needs ``item`` and exactly one of ``title``, ``note``
    (empty text clears it) and ``done``; ``remove`` needs ``item``."""

    op: Literal["add", "update", "remove"]
    item: Annotated[str, StringConstraints(pattern=r"^s[1-9][0-9]*$")] | None = None
    title: ScoreboardTitle | None = None
    note: ScoreboardNote | None = None
    done: bool | None = None

    @model_validator(mode="after")
    def _fits_op(self) -> Self:
        changes = [x for x in (self.title, self.note, self.done) if x is not None]
        if self.op == "add":
            if self.title is None or self.item is not None or self.done is not None:
                raise ValueError("add needs a title and takes no item or done flag")
        elif self.item is None:
            raise ValueError(f"{self.op} needs the id of the item (s1, s2, ...)")
        elif self.op == "remove" and changes:
            raise ValueError("remove takes only the item id")
        elif self.op == "update" and len(changes) != 1:
            raise ValueError("update changes exactly one of title, note and done")
        return self


class ScoreboardReceipt(Receipt):
    """Success response of a scoreboard change: also the item the change concerned."""

    item: str


class UnattendedBody(FrozenModel):
    """``POST /project/unattended``. ``plan`` puts work order drafts, an end time and a budget to
    the user (T-060): nothing is submitted until the user approves the card, and the approval
    also starts the run. The end is ``ends_in_minutes`` (the kernel adds it to its own clock) or
    an absolute ``ends_at``. ``end`` stops the run, or withdraws a plan that has not started;
    ``budget`` changes the budget. ``start`` only serves a plan of older logs."""

    op: Literal["plan", "start", "end", "budget"]
    tasks: Annotated[tuple[TaskSubmission, ...], Field(min_length=1, max_length=100)] | None = None
    ends_in_minutes: Annotated[int, Field(ge=1, le=MAX_PLAN_MINUTES)] | None = None
    ends_at: AwareDatetime | None = None
    budget_pct: UnattendedBudgetPct | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] | None = None
    """For ``budget`` (T-059): why; takes effect at once and goes in the morning report."""

    @model_validator(mode="after")
    def _fits_op(self) -> Self:
        if self.op == "plan":
            if not self.tasks:
                raise ValueError(
                    "plan needs tasks (work order drafts like task_dispatch items, no id)"
                )
            if (self.ends_in_minutes is None) == (self.ends_at is None):
                raise ValueError("plan needs exactly one of ends_in_minutes and ends_at")
            if any(task.id is not None for task in self.tasks):
                raise ValueError("a draft has no id: the kernel allocates it after the approval")
            if self.reason is not None:
                raise ValueError("plan takes no reason")
        elif self.op == "budget":
            if self.budget_pct is None or not self.reason:
                raise ValueError("budget needs budget_pct (0-50) and reason")
            if self.tasks is not None or self.ends_at is not None or self.ends_in_minutes:
                raise ValueError("budget takes no tasks or end time")
        elif (
            self.tasks is not None
            or self.ends_at is not None
            or self.ends_in_minutes is not None
            or self.budget_pct is not None
            or self.reason is not None
        ):
            raise ValueError(f"{self.op} takes no tasks, end time, budget_pct or reason")
        return self


class UnattendedReceipt(Receipt):
    """Success response of an unattended change: the plan it concerns and where the run is.
    ``kernel_now`` and ``ends_at`` are the kernel's clock and the end time it worked out, so the
    commander says the same times as the card (T-060)."""

    approval: ApprovalId
    status: UnattendedStatus
    kernel_now: AwareDatetime | None = None
    ends_at: AwareDatetime | None = None


class TaskDiffResponse(FrozenModel):
    """``GET /tasks/{id}/diff`` (MCP-07): the task's change against its base commit."""

    task: TaskId
    patch: str


class PendingSummary(FrozenModel):
    """Events a brain has not seen yet (MCP-04, MCP-05).

    Returned by ``GET /pending?after=<seq>[&mission=M]`` (immediately) and by
    ``GET /events/wait?after=<seq>[&mission=M][&timeout=<s>]`` (long poll: returns at once
    when an urgent event is there, otherwise when the oldest unseen ordinary event is older
    than the coalescing window, CHT-10; on timeout with ``count`` 0).
    """

    after: int
    """The ``after`` the caller sent."""
    latest_seq: int
    """Pass this as the next ``after``."""
    count: int
    urgent: bool
    lines: tuple[str, ...] = ()
    """One short human-readable line per relevant event, oldest first (at most 20)."""
    tasks: tuple[str, ...] = ()
    """The work orders the events are about (T-061)."""
    missions: tuple[str, ...] = ()
    kinds: tuple[str, ...] = ()
    """The distinct event types, oldest first; ``orchestra wait`` derives its advice from them."""
    morning_report: str | None = None
    """The morning report of an unattended run whose end is among the events, in full, so a
    native session reads it in its wake summary instead of the event log."""


class WaitEstimate(FrozenModel):
    """``GET /events/wait-estimate``: how long ``orchestra wait --timeout auto`` should wait
    (T-061). ``seconds`` is kernel-estimated, clamped; ``text`` is the progress line."""

    seconds: int
    running: int
    queued: int
    held: int = 0
    """Ready work orders the scheduler put off (with a reason); not counted in ``queued``."""
    minutes_left: int | None = None
    text: str


# ---------------------------------------------------------------------------- M3 round 8


class VendorQuota(FrozenModel):
    """One vendor's quota pool as the kernel last knew it (QTA-01, 3.7)."""

    vendor: Vendor
    windows: tuple[QuotaWindowReading, ...] = ()
    read_at: AwareDatetime | None = None
    """When the windows were last read; ``None`` if never read since the kernel started."""
    paused_until: AwareDatetime | None = None
    """Set while the vendor is paused after hitting its limit (5.3)."""
    deferring: bool = False
    """True while a window is at or above ``quota.pause_at_used_pct`` (no new dispatches)."""


class QuotaView(FrozenModel):
    """``GET /quota``: every vendor, in ``Vendor`` order. Any session may read it."""

    vendors: tuple[VendorQuota, ...]


class CatalogModel(FrozenModel):
    """One model a vendor offers (T-069; T-076 reads the lists from the CLIs)."""

    alias: str
    """What a choice names: the configured alias, else the CLI's own id."""
    id: str
    """What the CLI is started with."""
    tier: int | None = None
    """Rank in the vendor's catalog (``vendors.<vendor>.models.<alias>.tier``), 1 is the lowest;
    ``None``: ``config.yaml`` does not know the model, so the router never picks it by itself."""
    name: str = ""
    efforts: tuple[str, ...] = ()
    source: Literal["cli", "config"] = "config"
    cautious: bool = False
    """Costly: the router never picks it; pinning it needs the user's confirmation."""


class TierRoute(FrozenModel):
    """What ``min_tier`` / ``max_tier`` names on a vendor's ladder, with the current routing."""

    tier: Literal["low", "mid", "high"]
    rung: str
    """The ladder rung, ``<alias>/<effort>``."""
    model: str
    """The model id of that rung."""


class VendorModels(FrozenModel):
    vendor: Vendor
    models: tuple[CatalogModel, ...] = ()
    ladder: tuple[str, ...] = ()
    tiers: tuple[TierRoute, ...] = ()
    note: str = ""
    """What limits the choice, e.g. executors that stay below the brain's own model."""
    source: Literal["cli", "config"] = "config"
    """Where ``models`` came from: the CLI's own list or ``config.yaml``."""
    error: str | None = None
    """Why the CLI's list was not used, when it was meant to be."""


class ModelCatalog(FrozenModel):
    """``GET /project/models``: which models each vendor may run, which tier names which rung,
    and where routing starts (T-069). Only what the configuration says."""

    vendors: tuple[VendorModels, ...] = ()
    start_rungs: dict[str, str] = Field(default_factory=dict[str, str])
    """Task kind (``foundation``, ``explore``, ``experiment``, ``default``) to where its start
    rung sits (``top``, ``middle``, ``bottom``)."""
    roles: dict[str, str] = Field(default_factory=dict[str, str])
    """Role to its route, e.g. ``execute`` to ``codex/sol (fallback claude/sonnet)``."""
    cautious: tuple[str, ...] = ()
    """The ``cautious_models`` names of ``config.yaml`` (T-076)."""


class ProposalBody(FrozenModel):
    """``POST /missions/{id}/proposals`` (AUT-07, 6.2 ``propose``): an advisor's suggestion.

    Any session may propose. It changes no task; it reaches the commander as an ordinary
    pending event (``proposal.made``)."""

    text: Annotated[str, Field(min_length=1)]
    task: TaskId | None = None
    decision: DecisionRef | None = None


class UtteranceBody(FrozenModel):
    """``POST /utterances`` (MCP-06): what the user typed in a native session, verbatim, sent by
    a harness hook. Recorded as ``user.utterance``; evidence only, it never approves anything."""

    harness: Vendor
    session_key: NonEmptyStr
    text: Annotated[str, Field(min_length=1)]
    mission: MissionId | None = None
    """Omitted: the active mission, if any."""


class SkillFileView(FrozenModel):
    """One skill file of the project and how it compares with the shipped text (T-084)."""

    path: str
    """Project-relative, with ``/``."""
    state: Literal["missing", "outdated", "current"]


class SkillStatusView(FrozenModel):
    """``GET /skills/status`` and ``POST /skills:install`` (T-084): whether the project holds
    the Orchestra skills the hosted brains read their full rules from. ``missing``: none of the
    commander skill is installed; ``outdated``: some file is missing or differs from the text
    this version ships; ``current``: every file is as shipped."""

    state: Literal["missing", "outdated", "current"]
    files: tuple[SkillFileView, ...] = ()
    written: tuple[str, ...] = ()
    """Only after an install: the files the kernel wrote."""


class UtteranceIgnored(FrozenModel):
    """``POST /utterances`` answer when nothing was recorded (T-082): the prompt came from a
    chat brain the kernel itself hosts, so it is a message of the kernel's, not the user's words.
    A success, so that the hook never fails or holds up the input."""

    ignored: Literal[True] = True
    reason: str


class UtteranceEvidence(FrozenModel):
    """The hook event linked when a native approval was resolved."""

    seq: int
    at: AwareDatetime
    harness: Vendor
    session_key: NonEmptyStr
    text: str


class ApprovalDetail(FrozenModel):
    """GET /approvals/{id}, including optional evidence and the reviewed revision."""

    summary: ApprovalSummary
    status: Literal["pending", "approved", "rejected"]
    consent: UserConsent | None = None
    requirements_sha256: str | None = None
    requirements_text: str | None = None
    """The requirements file the review is about, when its bytes still match the digest."""
    evidence: UtteranceEvidence | None = None


# ------------------------------------------------------------------------ console (CON-02/03)

UPLOAD_MAX_BYTES = 50 * 1024 * 1024
"""Largest file ``POST /uploads`` accepts (CON-03)."""

UploadKind = Literal["image", "pdf", "table", "text", "other"]


class UploadReceipt(FrozenModel):
    """Response of ``POST /uploads``: where the file was stored and what it looks like."""

    path: str
    """Project-relative, forward slashes; readable through ``GET /files/{path}``."""
    name: str
    """The sanitized original file name."""
    size: int
    media_type: str
    kind: UploadKind


class RepoInitRequestBody(FrozenModel):
    """``POST /missions/{id}/repo-init``: request approval to initialize Git and commit."""

    commit_message: str | None = None


class ConsolePrefs(FrozenModel):
    """Response of ``GET /console/prefs`` (T-078): what the console saved for this project.
    ``exists`` is false when nothing was saved yet, so the console can upload what it has."""

    exists: bool
    values: dict[str, JsonValue] = Field(default_factory=dict)


class ConsolePrefsUpdate(FrozenModel):
    """Body of ``PUT /console/prefs``: keys to set and keys to drop; the others are kept."""

    values: dict[str, JsonValue] = Field(default_factory=dict)
    remove: tuple[str, ...] = ()
