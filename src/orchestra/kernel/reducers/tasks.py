"""Work order state machine (architecture.md 4.6, TSK-02).

The rules are data: :data:`TASK_EDGES` lists every event-driven transition and
:data:`AUTO_EDGES` the condition-driven ones (dependency checks), which the reducer settles
within the same event. ``superseded`` and ``rework`` are markers on the record, not states.
Terminal states never change again; edges whose target is ``None`` only annotate a task.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from types import MappingProxyType

from orchestra.kernel.reducers import unattended, vendors
from orchestra.kernel.reducers.context import (
    Ctx,
    authorize_command,
    get_branch,
    get_open_mission,
    get_task,
    require_active_decision,
    same_session,
)
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    MAX_ATTEMPTS_KEPT,
    AttemptOutcome,
    AttemptRecord,
    BranchStatus,
    KernelState,
    MissionState,
    MissionStatus,
    TaskCost,
    TaskRecord,
    TaskStatus,
)
from orchestra.schemas.api import CHAT_BRAIN_ENTRY
from orchestra.schemas.common import MissionId, TaskId, Vendor
from orchestra.schemas.events import BrainActor, KernelActor
from orchestra.schemas.payloads import (
    InterruptReason,
    RetryBy,
    ReviewCompleted,
    ReviewRequested,
    TaskAccepted,
    TaskAnswered,
    TaskBlocked,
    TaskCancelled,
    TaskChecksCompleted,
    TaskCostAttributed,
    TaskDeferred,
    TaskDelivered,
    TaskDispatched,
    TaskFailed,
    TaskInterrupted,
    TaskProgress,
    TaskQueued,
    TaskReady,
    TaskRejected,
    TaskReported,
    TaskReworkFlagged,
    TaskStarted,
    TaskSteered,
    TaskSubmitted,
    TaskVerified,
)
from orchestra.schemas.spec import RoutingHint, TaskKind, TaskSize, TaskSpec

S = TaskStatus

TERMINAL: frozenset[TaskStatus] = frozenset({S.REJECTED, S.VERIFIED, S.FAILED, S.CANCELLED})
NON_TERMINAL: frozenset[TaskStatus] = frozenset(S) - TERMINAL
ALL: frozenset[TaskStatus] = frozenset(S)

NOT_STARTED: frozenset[TaskStatus] = frozenset(
    {S.SUBMITTED, S.QUEUED, S.WAITING_DEPS, S.READY, S.PAUSED_QUOTA, S.INTERRUPTED}
)
"""Nothing is executing and no result exists: cancelled when the source decision goes."""
IN_FLIGHT: frozenset[TaskStatus] = frozenset(
    {S.DISPATCHED, S.ACCEPTED, S.RUNNING, S.REPORTED, S.BLOCKED, S.VERIFYING}
)
"""Executing or delivered but not judged yet. A task ``blocked`` by a pending approval has
not started and counts as not started instead."""
FINISHED: frozenset[TaskStatus] = frozenset({S.VERIFIED, S.FAILED})
"""Finished with a result: marked ``superseded`` when the source decision goes."""

LIVE: frozenset[TaskStatus] = frozenset(
    {S.DISPATCHED, S.ACCEPTED, S.RUNNING, S.REPORTED, S.VERIFYING}
)
"""An executor turn or the kernel's own checks and review are under way: completing the mission
waits for them (T-047). Every other unfinished task is cancelled with the mission."""

CREATED_AS = S.SUBMITTED
"""The state a task has when ``task.submitted`` creates it."""


@dataclass(frozen=True, slots=True)
class Edge:
    trigger: str
    """The event type, plus ``:variant`` where the payload selects between edges."""
    sources: frozenset[TaskStatus]
    target: TaskStatus | None
    """``None``: the state stays as it is (the event only records something)."""


def _edge(trigger: str, sources: set[TaskStatus] | frozenset[TaskStatus], target: S | None) -> Edge:
    return Edge(trigger, frozenset(sources), target)


STEERABLE: frozenset[TaskStatus] = frozenset(
    {S.QUEUED, S.WAITING_DEPS, S.READY, S.DISPATCHED, S.ACCEPTED, S.RUNNING, S.PAUSED_QUOTA}
    | {S.INTERRUPTED}
)
"""States that take a steering note (INT-05): a note joins the running turn when the driver can
steer it, and waits for the next turn otherwise. A task whose turn is over (reported, blocked,
finished) takes none; its questions are answered or a new task is submitted instead."""

TASK_EDGES: tuple[Edge, ...] = (
    # trigger                               from                                 to
    _edge("task.rejected",                  {S.SUBMITTED},                       S.REJECTED),
    _edge("task.queued",                    {S.SUBMITTED},                       S.QUEUED),
    _edge("task.ready",                     {S.INTERRUPTED, S.PAUSED_QUOTA},     S.READY),
    _edge("task.ready:retry",               {S.INTERRUPTED, S.FAILED},           S.READY),
    _edge("task.deferred",                  {S.READY},                           None),
    _edge("task.dispatched",                {S.READY},                           S.DISPATCHED),
    _edge("task.accepted",                  {S.DISPATCHED},                      S.ACCEPTED),
    _edge("task.started",                   {S.ACCEPTED},                        S.RUNNING),
    _edge("task.delivered",                 {S.RUNNING},                         None),
    _edge("task.progress",                  {S.RUNNING},                         None),
    _edge("task.steered",                   STEERABLE,                           None),
    _edge("task.interrupted",               {S.DISPATCHED, S.ACCEPTED, S.RUNNING}, S.INTERRUPTED),
    _edge("task.interrupted:rate_limited",  {S.DISPATCHED, S.ACCEPTED, S.RUNNING}, S.PAUSED_QUOTA),
    _edge("task.reported",                  {S.RUNNING},                         S.REPORTED),
    _edge("task.blocked",                   {S.REPORTED, S.VERIFYING},           S.BLOCKED),
    _edge("task.answered",                  {S.BLOCKED},                         S.READY),
    _edge("task.checks_completed",          {S.REPORTED},                        S.VERIFYING),
    _edge("review.requested",               {S.VERIFYING, S.VERIFIED},           None),
    _edge("review.completed",               {S.VERIFYING, S.VERIFIED},           None),
    _edge("task.verified",                  {S.VERIFYING},                       S.VERIFIED),
    _edge("task.failed",                    {S.RUNNING, S.REPORTED, S.VERIFYING}, S.FAILED),
    _edge("task.cancelled",                 NON_TERMINAL,                        S.CANCELLED),
    _edge("task.cost_attributed",           ALL,                                 None),
    _edge("task.rework_flagged",            ALL,                                 None),
    _edge("job.started",                    {S.RUNNING},                         None),
    _edge("approval.requested",             {S.SUBMITTED, S.WAITING_DEPS, S.READY}, S.BLOCKED),
    _edge("approval.resolved:approved",     {S.BLOCKED},                         S.QUEUED),
    _edge("approval.resolved:rejected",     {S.BLOCKED},                         S.CANCELLED),
    _edge("decision.superseded:cancel",     NOT_STARTED | {S.BLOCKED},           S.CANCELLED),
    _edge("decision.superseded:stop",       IN_FLIGHT,                           S.CANCELLED),
    _edge("decision.superseded:finish",     IN_FLIGHT,                           None),
    _edge("decision.superseded:mark",       FINISHED,                            None),
    _edge("mission.abandoned",              NON_TERMINAL,                        S.CANCELLED),
    _edge("mission.completed",              NON_TERMINAL - LIVE,                 S.CANCELLED),
)  # fmt: skip

EDGES: Mapping[str, Edge] = MappingProxyType({e.trigger: e for e in TASK_EDGES})


class Condition(StrEnum):
    DEPS_VERIFIED = "every upstream task is verified"
    DEPS_PENDING = "some upstream task is not verified yet"


@dataclass(frozen=True, slots=True)
class AutoEdge:
    source: TaskStatus
    condition: Condition
    target: TaskStatus


AUTO_EDGES: tuple[AutoEdge, ...] = (
    AutoEdge(S.QUEUED, Condition.DEPS_VERIFIED, S.READY),
    AutoEdge(S.QUEUED, Condition.DEPS_PENDING, S.WAITING_DEPS),
    AutoEdge(S.WAITING_DEPS, Condition.DEPS_VERIFIED, S.READY),
)
"""Settled within every event that can put a task in ``queued`` or verify a dependency
(``task.queued``, ``approval.resolved``, ``task.verified``), so ``queued`` is never a resting
state and no task waits for dependencies that are already verified (TSK-03)."""


# ---------------------------------------------------------------------------- helpers


def step(task_id: TaskId, task: TaskRecord, trigger: str) -> TaskRecord:
    """Apply the edge named ``trigger`` to ``task``, or explain why it does not apply."""
    edge = EDGES[trigger]
    if task.status not in edge.sources:
        event = trigger.split(":", 1)[0]
        if task.status in TERMINAL:
            hint = "The task is finished; submit a new task if more work is needed"
        else:
            allowed = ", ".join(sorted(edge.sources))
            hint = f"{event} applies only to tasks in: {allowed}"
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {task_id} is {task.status}; {event} not allowed",
            hint,
        )
    if edge.target is None:
        return task
    update: dict[str, object] = {"status": edge.target}
    if edge.target is not S.BLOCKED:  # leaving ``blocked`` ends whatever held the task
        update.update(blocked_by_approval=None, questions=())
    return task.model_copy(update=update)


def put_task(state: KernelState, task_id: TaskId, task: TaskRecord) -> KernelState:
    return state.model_copy(update={"tasks": {**state.tasks, task_id: task}})


def put_tasks(state: KernelState, changed: Mapping[TaskId, TaskRecord]) -> KernelState:
    if not changed:
        return state
    return state.model_copy(update={"tasks": {**state.tasks, **changed}})


def deps_verified(state: KernelState, task: TaskRecord) -> bool:
    return all(state.tasks[u].status is S.VERIFIED for u in task.spec.inputs.upstream)


def _holds(condition: Condition, state: KernelState, task: TaskRecord) -> bool:
    verified = deps_verified(state, task)
    return verified if condition is Condition.DEPS_VERIFIED else not verified


def settle(state: KernelState, mission_id: MissionId) -> KernelState:
    """Apply :data:`AUTO_EDGES` to every task of the mission (in submission order)."""
    changed: dict[TaskId, TaskRecord] = {}
    for task_id, task in state.tasks.items():
        if task.spec.mission != mission_id:
            continue
        for auto in AUTO_EDGES:
            if task.status is auto.source and _holds(auto.condition, state, task):
                changed[task_id] = task.model_copy(update={"status": auto.target})
                break
    return put_tasks(state, changed)


# ---------------------------------------------------------------------------- handlers


def submitted(state: KernelState, ctx: Ctx, p: TaskSubmitted) -> KernelState:
    spec = p.spec
    mission_id, mission = get_open_mission(state, ctx)
    if spec.mission != mission_id or (ctx.branch is not None and ctx.branch != spec.branch):
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"task {spec.id} is for {spec.mission}/{spec.branch} but the event envelope names "
            f"{mission_id}/{ctx.branch}",
            "Make the envelope's mission and branch match the spec",
        )
    if mission.status is not MissionStatus.ACTIVE:
        raise InvalidEventError(
            RejectCode.MISSION_NOT_ACTIVE,
            f"mission {mission_id} is {mission.status}; tasks can only be submitted while it "
            f"is active (PRJ-05)",
            "Activate the mission first",
        )
    if spec.id in state.tasks:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"task {spec.id} already exists",
            "Use a new task id, or leave 'id' out and the kernel assigns the next free one",
        )
    branch = get_branch(mission_id, mission, spec.branch)
    if branch.status is BranchStatus.COMPLETED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"branch {spec.branch} is completed and cannot accept new tasks",
            f"Reopen branch {spec.branch} first before dispatching tasks to it",
        )
    authorize_command(mission_id, mission, ctx.actor, branch=branch, what="submit tasks")
    if spec.routing.self_run:
        _check_self_run(spec, mission, ctx)
    if spec.from_decision is not None:
        require_active_decision(state, mission_id, spec.from_decision)
    refs = [
        *spec.inputs.upstream,
        *(ref for ref in (spec.continue_from, spec.review_of, spec.fix_of) if ref is not None),
    ]
    for ref in refs:
        other = state.tasks.get(ref)
        if other is None or other.spec.mission != mission_id:
            raise InvalidEventError(
                RejectCode.UNKNOWN_OBJECT,
                f"task {spec.id} refers to {ref}, which is not a task of mission {mission_id}",
                CROSS_MISSION_HINT
                if other is not None
                else "Submit the upstream task first, or fix the reference",
            )
    earlier = state.tasks.get(spec.continue_from) if spec.fix_of and spec.continue_from else None
    record = TaskRecord(
        spec=spec,
        status=CREATED_AS,
        submitted_seq=ctx.seq,
        reserve=state.reserve,
        failures=earlier.failures if earlier is not None else 0,
        escalations=earlier.escalations if earlier is not None else 0,
    )
    if p.plan_draft is not None:
        state = unattended.note_submission(state, ctx, p.plan_draft, spec.id)
    return put_task(state, spec.id, record)


SELF_RUN_KINDS = frozenset({TaskKind.IMPLEMENT, TaskKind.FIX})
"""What the commander may do itself (T-071). There is no separate kind for documents: a
documentation change is an ``implement`` task."""


def _check_self_run(spec: TaskSpec, mission: MissionState, ctx: Ctx) -> None:
    """A work order the commander does itself (T-071) is a small change of its own to make: the
    smallest size, a kind that changes files, and only the commander session may take it (a
    hosted Gemini cannot be confined to the workspace, so it may not)."""
    seat = mission.seat
    problem: tuple[str, str] | None = None
    code = RejectCode.INVALID_PAYLOAD
    if spec.size is not TaskSize.S:
        problem = (
            f"routing.self_run is for size S work only; {spec.id} is size {spec.size}",
            "Make the order size S, or leave self_run out so that an executor does it",
        )
    elif spec.kind not in SELF_RUN_KINDS:
        problem = (
            f"routing.self_run is for implement or fix work only; {spec.id} is a {spec.kind}",
            "Leave self_run out so that an executor does it",
        )
    elif not (
        isinstance(ctx.actor, BrainActor)
        and seat is not None
        and same_session(ctx.actor, seat.holder)
    ):
        code = RejectCode.NOT_AUTHORIZED
        problem = (
            "only the session that commands the mission can do work orders itself",
            "Claim the command seat first, or leave self_run out so that an executor does it",
        )
    elif seat.holder.entry == CHAT_BRAIN_ENTRY and seat.holder.harness in (
        Vendor.AGY,
        Vendor.CODEX,
    ):
        code = RejectCode.NOT_AUTHORIZED
        who = "Gemini" if seat.holder.harness is Vendor.AGY else "Codex"
        problem = (
            f"a hosted {who} cannot be confined to its workspace, so it does no work itself",
            "Leave self_run out so that an executor does it",
        )
    if problem is not None:
        raise InvalidEventError(code, *problem)


CROSS_MISSION_HINT = (
    "要在另一个任务的成果上继续, 请先发起 `merge_main` 审批, 把那个任务的集成分支合进主线"
    "(approval_request: kind=merge_main, merge_mission=那个任务的 id); 用户同意后用 "
    "integration_request 的 approval_id 执行合并, 再派发新工单"
)
"""What to do when a work order refers to a work order of another mission (T-069)."""


def _simple(state: KernelState, ctx: Ctx, task_id: TaskId, **update: object) -> KernelState:
    task = step(task_id, get_task(state, ctx, task_id), ctx.type.value)
    if update:
        task = task.model_copy(update=update)
    return put_task(state, task_id, task)


def _amend(state: KernelState, task_id: TaskId, **update: object) -> KernelState:
    """Update the current attempt of ``task_id`` (nothing if an old log never recorded one)."""
    task = state.tasks[task_id]
    if not task.attempt_log:
        return state
    current = task.attempt_log[-1].model_copy(update=update)
    return put_task(
        state, task_id, task.model_copy(update={"attempt_log": (*task.attempt_log[:-1], current)})
    )


def _end_attempt(
    state: KernelState,
    task_id: TaskId,
    outcome: AttemptOutcome,
    *,
    at: datetime | None,
    detail: str,
    note: str | None,
) -> KernelState:
    """Record how the attempt ended. The first ending event fixes the end time and the note."""
    task = state.tasks[task_id]
    if not task.attempt_log:
        return state
    current = task.attempt_log[-1]
    return _amend(
        state,
        task_id,
        outcome=outcome,
        detail=detail,
        ended_at=current.ended_at or at,
        note=current.note if current.note is not None else note,
    )


def rejected(state: KernelState, ctx: Ctx, p: TaskRejected) -> KernelState:
    return _simple(state, ctx, p.task, end_reason=p.reason)


def queued(state: KernelState, ctx: Ctx, p: TaskQueued) -> KernelState:
    state = _simple(state, ctx, p.task)
    return settle(state, state.tasks[p.task].spec.mission)


RETRYABLE: frozenset[TaskStatus] = frozenset({S.INTERRUPTED, S.FAILED})
"""States a retry (``task.ready`` with ``retry``) can start from. ``failed`` is the one way out
of a terminal state, and only by an explicit retry."""

_RETRY_RESET: dict[str, object] = {
    "report": None,
    "checks": None,
    "delivery": None,
    "end_reason": None,
    "review_pending": False,
    "review_verdict": None,
    "review_task": None,
    "review_findings": (),
}
"""What a failed task forgets of its failed delivery when it is retried."""


def _refuse_retry(state: KernelState, task: TaskRecord) -> None:
    """Raise why ``task`` cannot be retried now (the reasons name the next step, NFR-20)."""
    spec = task.spec
    if task.status not in RETRYABLE:
        if task.status is S.PAUSED_QUOTA:
            hint = "It resumes by itself when the vendor's quota is back"
        elif task.status in TERMINAL:
            hint = "The task is finished; submit a new task if more work is needed"
        else:
            hint = "Wait until it is interrupted or has failed; cancel it to stop it"
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {spec.id} is {task.status}; only interrupted or failed tasks can be retried",
            hint,
        )
    if task.superseded:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {spec.id} was superseded with its decision and is not retried",
            "Submit a new task under the current decision",
        )
    if task.status is S.FAILED and spec.kind is TaskKind.REVIEW:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {spec.id} is a review that failed; a failed review is not retried itself. "
            f"To review {spec.review_of} again, call review_request for {spec.review_of}",
            f"Call review_request for {spec.review_of} "
            f"(CLI: orchestra task review {spec.review_of})",
        )
    if task.status is S.FAILED and any(
        other.spec.continue_from == spec.id and other.spec.fix_of is not None
        for other in state.tasks.values()
    ):
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {spec.id} failed because its review asked for changes, and a fix task "
            "continues it",
            "Follow the fix task instead; submit a new task if the fix is not wanted",
        )


def ready(state: KernelState, ctx: Ctx, p: TaskReady) -> KernelState:
    if p.retry is None:
        return _simple(state, ctx, p.task, deferred_reason=None, interrupt_reason=None)
    task = get_task(state, ctx, p.task)
    _refuse_retry(state, task)
    mission_id = task.spec.mission
    mission = state.missions[mission_id]
    branch = mission.branches.get(task.spec.branch)
    authorize_command(mission_id, mission, ctx.actor, branch=branch, what="retry tasks")
    who = "the user" if p.retry is RetryBy.USER else "the kernel"
    update: dict[str, object] = {
        "deferred_reason": None,
        "retry_note": p.reason.strip() or f"Retried by {who}; no reason was given.",
        "auto_retries": task.auto_retries + (1 if p.retry is RetryBy.KERNEL else 0),
    }
    if p.retry is RetryBy.USER and p.escalate:
        update["escalations"] = task.escalations + 1
    if p.retry is RetryBy.USER and p.max_tier is not None:
        routing = task.spec.routing
        try:
            raised = RoutingHint.model_validate({**routing.model_dump(), "max_tier": p.max_tier})
        except ValueError as exc:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"max_tier {p.max_tier.value} is below the task's min_tier of task {p.task}",
                "Give a max_tier at or above min_tier, or leave it out",
            ) from exc
        spec = task.spec.model_copy(update={"routing": raised})
        update["spec"] = spec
    if task.status is S.FAILED:
        update.update(_RETRY_RESET)
    moved = step(p.task, task, "task.ready:retry")
    return put_task(state, p.task, moved.model_copy(update=update))


def deferred(state: KernelState, ctx: Ctx, p: TaskDeferred) -> KernelState:
    return _simple(state, ctx, p.task, deferred_reason=p.reason, last_deferred_reason=p.reason)


def dispatched(state: KernelState, ctx: Ctx, p: TaskDispatched) -> KernelState:
    task = get_task(state, ctx, p.task)
    mission_id, mission = get_open_mission(state, ctx)
    if mission.status is not MissionStatus.ACTIVE:
        raise InvalidEventError(
            RejectCode.MISSION_NOT_ACTIVE,
            f"mission {mission_id} is {mission.status}; nothing is dispatched until it is "
            f"active again (PRJ-05)",
            "Activate the mission to resume dispatching",
        )
    if task.spec.from_decision is not None and not task.let_finish:
        # A work order that ran and was let finish when its decision was superseded is still
        # dispatched after a question or an interruption (INT-02).
        require_active_decision(state, mission_id, task.spec.from_decision)
    attempt = AttemptRecord(
        number=task.attempts + 1, vendor=p.vendor, model=p.model, retry=task.retry_note
    )
    return _simple(
        state,
        ctx,
        p.task,
        vendor=p.vendor,
        model=p.model,
        effort=p.effort,
        attempts=task.attempts + 1,
        ran_on=task.ran_on if p.vendor in task.ran_on else (*task.ran_on, p.vendor),
        deferred_reason=None,
        interrupt_reason=None,
        retry_note=None,
        attempt_log=(*task.attempt_log, attempt)[-MAX_ATTEMPTS_KEPT:],
        worktree=None,
        self_delivered=False,
    )


def accepted(state: KernelState, ctx: Ctx, p: TaskAccepted) -> KernelState:
    state = _amend(_simple(state, ctx, p.task), p.task, started_at=p.at)
    task = state.tasks[p.task]
    if p.steers_delivered:
        task = task.model_copy(update={"pending_steers": task.pending_steers[p.steers_delivered :]})
        state = put_task(state, p.task, task)
    return state


def started(state: KernelState, ctx: Ctx, p: TaskStarted) -> KernelState:
    state = _amend(_simple(state, ctx, p.task), p.task, session=p.session)
    if p.worktree is None:
        return state
    task = state.tasks[p.task]
    return put_task(state, p.task, task.model_copy(update={"worktree": p.worktree}))


def delivered(state: KernelState, ctx: Ctx, p: TaskDelivered) -> KernelState:
    """The commander's word that its own attempt is done (T-071)."""
    task = get_task(state, ctx, p.task)
    step(p.task, task, ctx.type.value)  # only a running attempt is delivered
    if not task.spec.routing.self_run:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {p.task} is not a self-run task; its executor writes its own report",
            "Deliver only work orders you submitted with routing.self_run",
        )
    if task.self_delivered:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {p.task} was delivered already and the kernel is checking it",
            "Wait for the result; if it fails, retry the task and deliver again",
        )
    _authorize_for(state, ctx, task, "deliver its own work")
    if not isinstance(ctx.actor, BrainActor):
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the commander session delivers the self-run task {p.task}",
            "Deliver from the session that holds the command seat",
        )
    state = _simple(state, ctx, p.task)
    return put_task(state, p.task, state.tasks[p.task].model_copy(update={"self_delivered": True}))


def progress(state: KernelState, ctx: Ctx, p: TaskProgress) -> KernelState:
    return _simple(state, ctx, p.task)


def _authorize_for(state: KernelState, ctx: Ctx, task: TaskRecord, what: str) -> None:
    mission_id = task.spec.mission
    mission = state.missions[mission_id]
    branch = mission.branches.get(task.spec.branch)
    authorize_command(mission_id, mission, ctx.actor, branch=branch, what=what)


def steered(state: KernelState, ctx: Ctx, p: TaskSteered) -> KernelState:
    task = get_task(state, ctx, p.task)
    _authorize_for(state, ctx, task, "steer tasks")
    moved = _simple(state, ctx, p.task)
    if not p.queued and task.status not in {S.ACCEPTED, S.RUNNING}:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {p.task} is {task.status}; there is no turn to add the note to",
            "Send the note queued so that the next turn starts with it",
        )
    if not p.queued:
        return moved
    record = state.tasks[p.task]
    return put_task(
        moved,
        p.task,
        record.model_copy(update={"pending_steers": (*record.pending_steers, p.text)}),
    )


FAILURE_INTERRUPTS = frozenset(
    {
        InterruptReason.TIMEOUT,
        InterruptReason.STALLED,
        InterruptReason.CRASHED,
        InterruptReason.TRANSIENT_ERROR,
    }
)
"""The interruptions that count as a real failure (T-059). The others are the user's or the
kernel's doing, a vendor limit, or a project that is not ready: none says the model was too
weak for the work."""


def interrupted(state: KernelState, ctx: Ctx, p: TaskInterrupted) -> KernelState:
    trigger = "task.interrupted"
    if p.reason is InterruptReason.RATE_LIMITED:
        trigger += ":rate_limited"
    task = step(p.task, get_task(state, ctx, p.task), trigger)
    failures = task.failures + (1 if p.reason in FAILURE_INTERRUPTS else 0)
    state = put_task(
        state,
        p.task,
        task.model_copy(update={"interrupt_reason": p.reason, "failures": failures}),
    )
    return _end_attempt(
        state, p.task, AttemptOutcome.INTERRUPTED, at=p.at, detail=p.detail, note=p.attempt_note
    )


def reported(state: KernelState, ctx: Ctx, p: TaskReported) -> KernelState:
    task_id = p.report.task
    state = _simple(state, ctx, task_id, report=p.report)
    return _end_attempt(
        state, task_id, AttemptOutcome.REPORTED, at=p.at, detail="", note=p.attempt_note
    )


def blocked(state: KernelState, ctx: Ctx, p: TaskBlocked) -> KernelState:
    return _amend(_simple(state, ctx, p.task, questions=p.questions), p.task, questions=p.questions)


def answered(state: KernelState, ctx: Ctx, p: TaskAnswered) -> KernelState:
    task = get_task(state, ctx, p.task)
    if task.blocked_by_approval is not None:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {p.task} is waiting for approval {task.blocked_by_approval}, not for an answer",
            "Resolve the approval instead",
        )
    _authorize_for(state, ctx, task, "answer tasks")
    return _amend(_simple(state, ctx, p.task, questions=()), p.task, answer=p.answer)


def checks_completed(state: KernelState, ctx: Ctx, p: TaskChecksCompleted) -> KernelState:
    task_id = p.checks.task
    task = get_task(state, ctx, task_id)
    expected = [c.name for c in task.spec.checks]
    got = [r.name for r in p.checks.results]
    if got != expected:
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"checks of {task_id} report {got}, but its spec lists {expected}",
            "Run exactly the spec's checks, in spec order",
        )
    first = task.first_verified if task.first_verified is not None else p.checks.passed
    return _simple(state, ctx, task_id, checks=p.checks, delivery=p.delivery, first_verified=first)


def review_round(state: KernelState, task: TaskRecord) -> int:
    """The round a review of ``task`` would be: a fix continues the count of the work it fixes
    (fix tasks come from logs written before T-063)."""
    spec = task.spec
    earlier = state.tasks.get(spec.continue_from) if spec.fix_of and spec.continue_from else None
    return (earlier.review_round if earlier is not None else task.review_round) + 1


def _review_in_flight(state: KernelState, task: TaskId) -> TaskRecord | None:
    """The review task of ``task`` that is still being routed, run or judged, if any."""
    return next(
        (
            other
            for other in state.tasks.values()
            if other.spec.review_of == task and other.status not in TERMINAL
        ),
        None,
    )


def _refuse_review_request(state: KernelState, task: TaskRecord) -> None:
    """The commander or a user asks for a review: say why it cannot be done now (NFR-20).

    A review is advisory (REV-02): any verified task may be reviewed, as often as wanted, one
    review at a time. A review task itself is not reviewed.
    """
    task_id = task.spec.id
    if task.spec.kind is TaskKind.REVIEW:
        raise InvalidEventError(
            RejectCode.NOT_VERIFIABLE,
            f"task {task_id} is itself a review",
            f"Review the task it examined ({task.spec.review_of}) instead",
        )
    if task.status not in (S.VERIFIED, S.VERIFYING):  # verifying: only in logs before T-063
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {task_id} is {task.status}; an advisory review can only be requested for a "
            "verified task (its checks passed)",
            "Wait until the task is verified, or retry it if it failed",
        )
    running = _review_in_flight(state, task_id)
    if running is not None:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"review task {running.spec.id} of {task_id} is still {running.status}",
            "Wait for its conclusion, or cancel it first and then ask again",
        )


def review_requested(state: KernelState, ctx: Ctx, p: ReviewRequested) -> KernelState:
    task = get_task(state, ctx, p.task)
    if not isinstance(ctx.actor, KernelActor):
        _refuse_review_request(state, task)
        if isinstance(ctx.actor, BrainActor) and task.status is S.VERIFIED:
            # Only the commander (or the user) asks for an advisory review (REV-02). A request on
            # a task still in verifying is from a log before T-063 and replays as it was.
            mission_id = task.spec.mission
            mission = state.missions[mission_id]
            authorize_command(
                mission_id,
                mission,
                ctx.actor,
                branch=mission.branches.get(task.spec.branch),
                what="request a review",
            )
    # A request that repeats one still waiting for its conclusion (the review task failed or
    # was cancelled) asks again for the same round.
    number = task.review_round if task.review_pending else review_round(state, task)
    return _simple(state, ctx, p.task, review_pending=True, review_round=number)


def review_completed(state: KernelState, ctx: Ctx, p: ReviewCompleted) -> KernelState:
    get_task(state, ctx, p.review_task)
    return _simple(
        state,
        ctx,
        p.task,
        review_pending=False,
        review_verdict=p.verdict,
        review_task=p.review_task,
        review_findings=p.findings,
    )


def verified(state: KernelState, ctx: Ctx, p: TaskVerified) -> KernelState:
    task = step(p.task, get_task(state, ctx, p.task), ctx.type.value)
    if task.spec.checks and not (task.checks is not None and task.checks.passed):
        raise InvalidEventError(
            RejectCode.NOT_VERIFIABLE,
            f"task {p.task} cannot be verified: its checks did not all pass (REV-01)",
            "Mark it failed and submit a fix task",
        )
    return settle(put_task(state, p.task, task), task.spec.mission)


def failed(state: KernelState, ctx: Ctx, p: TaskFailed) -> KernelState:
    state = _simple(
        state,
        ctx,
        p.task,
        end_reason=p.reason,
        failures=get_task(state, ctx, p.task).failures + 1,
    )
    return _end_attempt(
        state, p.task, AttemptOutcome.FAILED, at=p.at, detail=p.reason, note=p.attempt_note
    )


def cancelled(state: KernelState, ctx: Ctx, p: TaskCancelled) -> KernelState:
    task = get_task(state, ctx, p.task)
    mission_id = task.spec.mission
    mission = state.missions[mission_id]
    branch = mission.branches.get(task.spec.branch)
    authorize_command(mission_id, mission, ctx.actor, branch=branch, what="cancel tasks")
    state = _simple(state, ctx, p.task, end_reason=p.reason)
    return _cancel_review_chain(state, p.task, p.reason)


def review_chain(state: KernelState, root: TaskId) -> tuple[TaskId, ...]:
    """The review and fix tasks that exist because of ``root``, at any depth (REV-02)."""
    found = {root}
    grew = True
    while grew:
        grew = False
        for task_id, other in state.tasks.items():
            if task_id not in found and (
                other.spec.review_of in found or other.spec.fix_of in found
            ):
                found.add(task_id)
                grew = True
    return tuple(task_id for task_id in state.tasks if task_id in found and task_id != root)


def _cancel_review_chain(state: KernelState, root: TaskId, reason: str) -> KernelState:
    """Cancel the unfinished review and fix tasks of a cancelled task, in the same event."""
    changed: dict[TaskId, TaskRecord] = {}
    for task_id in review_chain(state, root):
        other = state.tasks[task_id]
        if other.status in NON_TERMINAL:
            changed[task_id] = other.model_copy(
                update={
                    "status": S.CANCELLED,
                    "end_reason": f"{root} was cancelled ({reason}); its review work is dropped.",
                    "blocked_by_approval": None,
                    "questions": (),
                }
            )
    return put_tasks(state, changed)


def cost_attributed(state: KernelState, ctx: Ctx, p: TaskCostAttributed) -> KernelState:
    task = get_task(state, ctx, p.task)
    c = task.cost
    by_vendor = c.quota_by_vendor
    attributed_attempts = c.attributed_attempt_by_vendor
    if p.quota_pct is not None:
        # Booked to the vendor that did the work, so a later reroute leaves it there (T-096).
        by_vendor = {**by_vendor, p.vendor: by_vendor.get(p.vendor, 0.0) + p.quota_pct}
        attributed_attempts = {**attributed_attempts, p.vendor: task.attempts}
    cost = TaskCost(
        input_tokens=c.input_tokens + p.input_tokens,
        cached_tokens=c.cached_tokens + p.cached_tokens,
        output_tokens=c.output_tokens + p.output_tokens,
        quota_pct=c.quota_pct + (p.quota_pct or 0.0),
        quota_by_vendor=by_vendor,
        attributed_attempt_by_vendor=attributed_attempts,
    )
    state = vendors.tally(_simple(state, ctx, p.task, cost=cost), p)
    current = task.attempt_log[-1].context_tokens if task.attempt_log else None
    return _amend(state, p.task, context_tokens=(current or 0) + p.input_tokens + p.cached_tokens)


def rework_flagged(state: KernelState, ctx: Ctx, p: TaskReworkFlagged) -> KernelState:
    if p.by_task is not None:
        get_task(state, ctx, p.by_task)
    return _simple(state, ctx, p.task, rework=True)
