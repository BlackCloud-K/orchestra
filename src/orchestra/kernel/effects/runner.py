"""Schedule and run M1 work from committed events through the kernel ports."""

import asyncio
import logging
from collections.abc import Coroutine, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Protocol, runtime_checkable

from orchestra.drivers.base import (
    Driver,
    ErrorEvent,
    Progress,
    RateLimitError,
    Session,
    SessionSpec,
    SessionStarted,
    TokenUsage,
    ToolStep,
    Turn,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)
from orchestra.drivers.process import RawLineCallback, RawStreamWriter, raw_stream_path
from orchestra.kernel.clock import Clock
from orchestra.kernel.config import PROJECT_ENV, LoadedConfigs
from orchestra.kernel.context import render_resume, triggering_jobs
from orchestra.kernel.effects.artifacts import (
    artifact,
    audit_delivery,
    check_attempt_log,
    prepare,
    read_attempt_note,
    read_report,
    read_review,
)
from orchestra.kernel.effects.quota import QuotaEffects
from orchestra.kernel.effects.review import author_task, seed_worktree, stray_edits
from orchestra.kernel.effects.skills import install_worker_skill
from orchestra.kernel.gitops import (
    GitOps,
    GitOpsError,
    RepoStatus,
    out_of_scope,
    repo_not_ready_detail,
)
from orchestra.kernel.integration import build_conflict_spec, conflict_task_of
from orchestra.kernel.jobs import JobManager
from orchestra.kernel.mission_docs import copy_inputs
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.plan_flow import plan_steps
from orchestra.kernel.ports import EventSink, EventSource
from orchestra.kernel.quota import QuotaReader, build_cost
from orchestra.kernel.redlines import run_end_reason, run_spent_by_pool
from orchestra.kernel.reducers import InvalidEventError, KernelState
from orchestra.kernel.reducers.errors import RejectCode
from orchestra.kernel.reducers.missions import work_just_finished
from orchestra.kernel.reducers.state import (
    AttemptRecord,
    IntegrationStatus,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.requirements import needs_review, requirements_digest
from orchestra.kernel.retry import auto_retry_reason
from orchestra.kernel.review import (
    build_review_spec,
    needs_review_task,
    next_task_id,
    review_report,
)
from orchestra.kernel.scheduler import WORKER_STATES, schedule
from orchestra.kernel.sessions import SessionDecision, decide_session, find_predecessor
from orchestra.kernel.timers import Timers, unattended_end_timer
from orchestra.kernel.verify import run_checks, write_checks_report
from orchestra.schemas.common import EventId, TaskId, Vendor
from orchestra.schemas.events import Event, EventDraft, EventType, KernelActor
from orchestra.schemas.payloads import (
    IntegrationConflict,
    IntegrationMerged,
    IntegrationRequested,
    InterruptReason,
    MissionWorkFinished,
    Payload,
    RetryBy,
    ReviewCompleted,
    ReviewRequested,
    TaskAccepted,
    TaskBlocked,
    TaskChecksCompleted,
    TaskDelivered,
    TaskDispatched,
    TaskFailed,
    TaskInterrupted,
    TaskQueued,
    TaskReady,
    TaskRejected,
    TaskReported,
    TaskStarted,
    TaskSteered,
    TaskSubmitted,
    TaskVerified,
    UnattendedEnded,
    UnattendedStatus,
    parse_payload,
    typed_draft,
)
from orchestra.schemas.report import DeliveryAudit, SelfCheck, WorkerReport
from orchestra.schemas.spec import TaskKind, TaskSpec

log = logging.getLogger(__name__)

TASK_TOKEN_ENV = "ORCHESTRA_TASK_TOKEN"  # noqa: S105 - a variable name, not a secret
"""The variable through which a work order's session proves which task it is (TSK-11)."""


def _commit_message(spec: TaskSpec) -> str:
    """The commit of a delivery: the task id and title, then where it came from."""
    title = " ".join(spec.title.split())
    return (
        f"{spec.id}: {title}\n\nDelivered by Orchestra task {spec.id} of mission {spec.mission}.\n"
    )


_ID_RETRIES = 3
"""Tries to number a review or fix task when another task takes the number first."""

_TRIGGERS = frozenset(
    {
        EventType.TASK_SUBMITTED,
        EventType.TASK_DISPATCHED,
        EventType.TASK_DELIVERED,  # the commander finished its own work (T-071)
        EventType.TASK_INTERRUPTED,  # an automatic retry may be due (TSK-10, NFR-02)
        EventType.TASK_REPORTED,
        EventType.TASK_CHECKS_COMPLETED,
        EventType.REVIEW_REQUESTED,
        EventType.REVIEW_COMPLETED,
        EventType.TASK_VERIFIED,  # the merge may be due (integration.auto_on_verified)
        EventType.INTEGRATION_REQUESTED,
    }
)

_EXCERPT_CHARS = 1200


def _review_excerpt(worktree: Path) -> str:
    """The start of a reviewer's unusable ``review.json``, one line, or ``""`` if unreadable."""
    try:
        text = artifact(worktree, "review.json").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    flat = " ".join(text.split())
    return flat if len(flat) <= _EXCERPT_CHARS else flat[: _EXCERPT_CHARS - 3] + "..."


_REVIEWABLE = frozenset({TaskStatus.VERIFIED, TaskStatus.VERIFYING})
"""Where a task can be when an advisory review of it starts; ``verifying`` only in logs from
before T-063."""

STALL_TIMER = "task-stall:"
"""Prefix of the timer that interrupts a running task no driver event has reached for a while."""


_EFFECT_RESULTS = frozenset(
    {
        EventType.TASK_SUBMITTED,  # a review or fix task answering review.requested/completed
        EventType.REVIEW_REQUESTED,  # the review a finished check asked for
        EventType.TASK_QUEUED,
        EventType.TASK_REJECTED,
        EventType.TASK_ACCEPTED,
        EventType.TASK_STARTED,
        EventType.TASK_INTERRUPTED,
        EventType.TASK_REPORTED,
        EventType.TASK_BLOCKED,
        EventType.TASK_CHECKS_COMPLETED,
        EventType.TASK_VERIFIED,
        EventType.TASK_FAILED,
        EventType.INTEGRATION_REQUESTED,  # the merge a verified task asked for (auto or by hand)
        EventType.INTEGRATION_MERGED,
        EventType.INTEGRATION_CONFLICT,
        EventType.QUOTA_SNAPSHOT,
        EventType.VENDOR_PAUSED,
    }
)


async def _finish_on_cancel[T](operation: Coroutine[object, object, T]) -> T:
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


def _is_conflict_task(event: Event) -> bool:
    spec = event.payload.get("spec")
    return isinstance(spec, dict) and spec.get("kind") == TaskKind.CONFLICT.value


def result_cause(event: Event) -> EventId | None:
    """Identify the trigger completed by a committed effect result."""
    if event.type is EventType.TASK_SUBMITTED and _is_conflict_task(event):
        return None  # the merge is not answered until integration.conflict names this task
    if event.type in _EFFECT_RESULTS:
        return event.causation
    if event.type is EventType.TASK_READY and event.payload.get("retry") == RetryBy.KERNEL.value:
        return event.causation  # the automatic retry an interrupted event asked for
    return None


@dataclass(slots=True)
class _Effect:
    record: TaskRecord
    cause: Event


@dataclass(slots=True)
class _Start:
    """What starting an attempt's session needs, gathered once from committed state."""

    effect: _Effect
    route: TaskDispatched
    worktree: Path
    decision: SessionDecision
    upstream: Mapping[TaskId, WorkerReport]
    audits: Mapping[TaskId, DeliveryAudit]
    history: list[tuple[TaskId, AttemptRecord]]
    answer: str | None
    retry: str | None = None


def _trigger(payload: Payload | None) -> tuple[TaskId, TaskStatus] | None:  # noqa: PLR0911
    match payload:
        case TaskSubmitted(spec=spec):
            return spec.id, TaskStatus.SUBMITTED
        case TaskDispatched(task=task):
            return task, TaskStatus.DISPATCHED
        case TaskDelivered(task=task):
            return task, TaskStatus.RUNNING
        case TaskInterrupted(task=task):
            return task, TaskStatus.INTERRUPTED
        case TaskReported(report=report):
            return report.task, TaskStatus.REPORTED
        case TaskChecksCompleted(checks=checks):
            return checks.task, TaskStatus.VERIFYING
        case ReviewRequested(task=task) | ReviewCompleted(task=task):
            return task, TaskStatus.VERIFYING
        case TaskVerified(task=task) | IntegrationRequested(task=task):
            return task, TaskStatus.VERIFIED
        case _:
            return None


@runtime_checkable
class _SupportsRawSink(Protocol):
    def attach_raw_sink(self, task: TaskId, sink: RawLineCallback) -> None: ...
    def detach_raw_sink(self, task: TaskId) -> None: ...


def render_steers(notes: Iterable[str]) -> str:
    """The block that opens a turn with the steering notes that arrived between turns (INT-05)."""
    listed = [note.strip() for note in notes if note.strip()]
    if not listed:
        return ""
    lines = ["## Notes from the commander since your last turn", *(f"- {n}" for n in listed)]
    return "\n".join(lines) + "\n\n"


class EffectRunner:
    """Subscribe once to a project's live commits and own the resulting background tasks."""

    def __init__(
        self,
        sink: EventSink,
        source: EventSource,
        configs: LoadedConfigs,
        *,
        git: GitOps,
        drivers: Mapping[Vendor, Driver],
        clock: Clock,
        baseline: str = "HEAD",
        timers: Timers | None = None,
        resolved: Iterable[EventId] = (),
        drivers_enabled: bool = True,
        quota_reader: QuotaReader | None = None,
        jobs: JobManager | None = None,
        project: Path | None = None,
        models: ModelDirectory | None = None,
    ) -> None:
        self._models = models
        self._sink = sink
        self._configs = configs
        self._git = git
        self._drivers = drivers
        self._clock = clock
        self._baseline = baseline
        self._timers = timers
        self._drivers_enabled = drivers_enabled
        self._jobs_mgr = jobs
        sink_paths = getattr(sink, "paths", None)
        self._project: Path | None = (
            project
            if project is not None
            else (
                sink_paths.events.parent.parent
                if sink_paths is not None
                else getattr(git, "_project", None)
            )
        )
        self._deadlines: dict[TaskId, tuple[str, int]] = {}
        self._stalls: dict[TaskId, tuple[str, int]] = {}
        self._stall_due: dict[TaskId, datetime] = {}
        self._worktrees: dict[TaskId, Path] = {}
        self._jobs: dict[EventId, tuple[TaskId, asyncio.Task[None]]] = {}
        self._resolved = set(resolved)
        self._scheduler: asyncio.Task[None] | None = None
        self._latest: Event | None = None
        self._turns: dict[TaskId, tuple[Driver, Session, Turn]] = {}
        self._late_steers: dict[TaskId, list[str]] = {}
        self._steering: set[asyncio.Task[None]] = set()
        self._notices: set[asyncio.Task[None]] = set()
        self._previous: KernelState | None = None
        self._closed = False
        self._quota = QuotaEffects(
            sink,
            configs,
            reader=quota_reader,
            timers=timers,
            clock=clock,
            commit=self._commit,
            resolved=self._resolved,
        )
        source.subscribe(self.on_event)

    async def on_event(self, event: Event, state: KernelState) -> None:
        """Record triggers and return immediately to the event dispatcher."""
        if self._closed or event.type in (EventType.PROPOSAL_MADE, EventType.USER_UTTERANCE):
            return
        if self._latest is None or event.seq > self._latest.seq:
            self._latest = event
        if (cause := result_cause(event)) is not None:
            self._resolved.add(cause)
        current = self._sink.state
        self._quota.on_event(event)
        if self._jobs_mgr is not None:
            for tid, rec in current.tasks.items():
                if rec.status not in WORKER_STATES:
                    self._jobs_mgr.revoke_token(tid)
        self._notify_finished_work(event, state)
        self._cancel_stopped_jobs(current, event)
        if event.type is EventType.TASK_STEERED and not event.payload.get("queued"):
            self._start_steer(TaskSteered.model_validate(event.payload))
        if self._timers is not None:
            self._update_deadlines(event, state, current, self._timers)
        self._track_unattended(event, current)
        if (
            event.type in _TRIGGERS
            and event.id not in self._resolved
            and event.id not in self._jobs
        ):
            payload = parse_payload(event.type, event.payload)
            trigger = _trigger(payload)
            if trigger is not None:
                task, expected = trigger
                record = state.tasks[task]
                latest = current.tasks[task]
                reviewing = isinstance(payload, ReviewRequested | ReviewCompleted)
                in_state = latest.status is expected or (
                    reviewing and latest.status is TaskStatus.VERIFIED  # advisory review (T-063)
                )
                if in_state and latest.attempts == record.attempts:
                    self._start_effect(event, record, payload)
        self.request_schedule()

    def can_steer(self, task: TaskId) -> bool:
        """Whether a turn of ``task`` is in progress on a driver that takes steering (INT-05)."""
        turn = self._turns.get(task)
        return turn is not None and turn[0].caps.steer

    def _notify_finished_work(self, event: Event, state: KernelState) -> None:
        """When the last unfinished work order of a mission that has a commander ends, write
        ``mission.work_finished`` once, so that the commander is woken (T-049)."""
        before, self._previous = self._previous, state
        if before is None or (before.tasks is state.tasks and before.missions is state.missions):
            return  # nothing about work orders or missions moved: the common, cheap case
        for mission_id in state.active_missions:
            mission = state.missions[mission_id]
            if mission.seat is not None and work_just_finished(before, state, mission_id):
                orders = tuple(
                    tid for tid, task in state.tasks.items() if task.spec.mission == mission_id
                )
                draft = typed_draft(
                    MissionWorkFinished(tasks=orders),
                    actor=KernelActor(),
                    mission=mission_id,
                    causation=event.id,
                )
                job = asyncio.create_task(self._write_notice(draft))
                self._notices.add(job)
                job.add_done_callback(self._notices.discard)
                job.add_done_callback(self._log_result)

    def _track_unattended(self, event: Event, current: KernelState) -> None:
        """Arm the end timer when a run starts, drop it when the run ends, and write
        ``unattended.ended`` when the timer has fired (T-054a, ADR-08)."""
        run = current.unattended
        if event.type is EventType.UNATTENDED_STARTED:
            if self._timers is not None and run is not None:
                self._timers.arm(unattended_end_timer(run.approval), run.ends_at)
        elif event.type is EventType.UNATTENDED_ENDED:
            if self._timers is not None:
                self._timers.cancel(unattended_end_timer(str(event.payload.get("approval"))))
        elif (
            event.type is EventType.TIMER_FIRED
            and run is not None
            and run.status is UnattendedStatus.ACTIVE
            and event.payload.get("name") == unattended_end_timer(run.approval)
        ):
            draft = typed_draft(
                UnattendedEnded(
                    approval=run.approval,
                    reason="expired",
                    spent=run_spent_by_pool(current, self._configs),
                ),
                actor=KernelActor(),
                causation=event.id,
            )
            job = asyncio.create_task(self._write_notice(draft))
            self._notices.add(job)
            job.add_done_callback(self._notices.discard)
            job.add_done_callback(self._log_result)

    async def _write_notice(self, draft: EventDraft) -> None:
        await self._commit(draft)

    def _start_steer(self, payload: TaskSteered) -> None:
        job = asyncio.create_task(self._deliver_steer(payload))
        self._steering.add(job)
        job.add_done_callback(self._steering.discard)
        job.add_done_callback(self._log_result)

    async def _deliver_steer(self, payload: TaskSteered) -> None:
        """Add the note to the running turn; if that is no longer possible (the turn ended, or
        the driver refused), keep it for the start of the next turn."""
        entry = self._turns.get(payload.task)
        delivered = False
        if entry is not None:
            driver, session, turn = entry
            try:
                delivered = await driver.steer(session, turn, TurnInput(text=payload.text))
            except Exception:
                log.warning("Steering %s failed; queueing the note.", payload.task, exc_info=True)
        if not delivered:
            self._late_steers.setdefault(payload.task, []).append(payload.text)

    def request_schedule(self) -> None:
        """Start a round if a round is not already processing committed state."""
        if not self._closed and (self._scheduler is None or self._scheduler.done()):
            self._scheduler = asyncio.create_task(self._schedule())
            self._scheduler.add_done_callback(self._log_result)

    def _start_effect(self, event: Event, record: TaskRecord, payload: Payload | None) -> None:
        job = asyncio.create_task(self._run_effect(_Effect(record, event), payload))
        self._jobs[event.id] = (record.spec.id, job)
        job.add_done_callback(lambda done: self._finish(event.id, done))

    def _cancel_stopped_jobs(self, state: KernelState, event: Event) -> None:
        for trigger, (task, job) in self._jobs.items():
            record = state.tasks[task]
            # Cascades can cancel several jobs. The timer's own effect finishes its write.
            timed_out = (
                event.type is EventType.TASK_INTERRUPTED
                and event.payload.get("task") == task
                and record.status is TaskStatus.INTERRUPTED
                and record.interrupt_reason in {InterruptReason.TIMEOUT, InterruptReason.STALLED}
                and trigger != event.causation
            )
            if (record.status is TaskStatus.CANCELLED or timed_out) and not job.cancelling():
                job.cancel()

    def _update_deadlines(
        self, event: Event, observed: KernelState, current: KernelState, timers: Timers
    ) -> None:
        for task, (name, attempt) in tuple(self._deadlines.items()):
            record = current.tasks[task]
            if record.status is not TaskStatus.RUNNING or record.attempts != attempt:
                timers.cancel(name)
                del self._deadlines[task]
        for task, (name, attempt) in tuple(self._stalls.items()):
            record = current.tasks[task]
            if record.status is not TaskStatus.RUNNING or record.attempts != attempt:
                timers.cancel(name)
                del self._stalls[task]
                self._stall_due.pop(task, None)
        if event.type is EventType.TASK_STARTED:
            payload = TaskStarted.model_validate(event.payload)
            task = payload.task
            record = current.tasks[task]
            if (
                record.status is TaskStatus.RUNNING
                and task not in self._deadlines
                and record.attempts == observed.tasks[task].attempts
            ):
                name = f"task-runtime:{event.id}"
                timers.arm(name, event.ts + timedelta(minutes=record.spec.constraints.max_minutes))
                self._deadlines[task] = (name, record.attempts)
                if not record.spec.routing.self_run:  # the commander sends no driver events
                    self._arm_stall(
                        timers, task, record.attempts, f"{STALL_TIMER}{event.id}", event.ts
                    )
        elif event.type is EventType.TIMER_FIRED:
            self._handle_deadline(event, current)

    def _arm_stall(
        self, timers: Timers, task: TaskId, attempt: int, name: str, since: datetime
    ) -> None:
        """Set the stall deadline ``stall_minutes`` after ``since``; the timer replaces any
        earlier one, so a driver event pushes it back without writing to the log."""
        minutes = self._configs.global_config.timeouts.stall_minutes
        due = since + timedelta(minutes=minutes)
        self._stalls[task] = (name, attempt)
        self._stall_due[task] = due
        timers.arm(name, due)

    def _touch(self, task: TaskId, attempt: int) -> None:
        """A driver event reached a running task: its stall deadline starts over."""
        entry = self._stalls.get(task)
        if self._timers is not None and entry is not None and entry[1] == attempt:
            self._arm_stall(self._timers, task, attempt, entry[0], self._clock.now())

    def _handle_deadline(self, event: Event, state: KernelState) -> None:
        if event.id in self._jobs or event.id in self._resolved:
            return
        name = event.payload.get("name")
        for task, (deadline, _) in (*self._deadlines.items(), *self._stalls.items()):
            if deadline == name:
                self._start_effect(event, state.tasks[task], None)
                break

    async def _commit(self, draft: EventDraft) -> Event:
        # The store can finish an append while propagating cancellation. Keep the
        # entire sink operation alive so the kernel also adopts and delivers its state.
        return await _finish_on_cancel(self._sink.emit(draft))

    @staticmethod
    def _log_result(job: asyncio.Task[None]) -> None:
        if not job.cancelled() and (error := job.exception()) is not None:
            log.error(
                "Unable to finish a kernel effect. Inspect the event log before retrying.",
                exc_info=error,
            )

    def _finish(self, trigger: EventId, job: asyncio.Task[None]) -> None:
        self._jobs.pop(trigger, None)
        self._log_result(job)

    async def _schedule(self) -> None:
        while not self._closed:
            state = self._sink.state
            project = self._project
            digests: dict[str, str | None] = {}
            if project is not None:
                reviewing = {
                    task.spec.mission
                    for task in state.tasks.values()
                    if task.status is TaskStatus.READY and needs_review(state, task.spec)
                }
                for mission in state.active_missions:
                    if mission in reviewing:
                        digests[mission] = await requirements_digest(
                            project / ".orchestra", mission
                        )
                if self._sink.state.seq != state.seq:
                    continue
            if steps := plan_steps(state, self._configs, self._clock.now()):
                if not await self._commit_plan_step(steps[0], state):
                    return
                continue
            planned = schedule(
                state,
                self._configs,
                requirements_sha256=digests,
                now=self._clock.now(),
                models=self._models,
            )
            if not planned:
                await self._end_settled_run(state)
                return
            expected_seq = state.seq
            for draft in planned:
                if self._sink.state.seq != expected_seq:
                    break
                try:
                    cause = self._latest
                    committed = await self._commit(
                        draft.model_copy(update={"causation": cause.id}) if cause else draft
                    )
                except InvalidEventError as exc:
                    log.debug("Discarding stale scheduling plan: %s", exc)
                    # If a competing transition changed tasks/mission, replan. A rejection
                    # may itself append a diagnostic event without changing the projections.
                    current = self._sink.state
                    if current.tasks == state.tasks and current.missions == state.missions:
                        return
                    break
                expected_seq = committed.seq

    async def _commit_plan_step(self, draft: EventDraft, state: KernelState) -> bool:
        """Write the next event of an approved unattended plan: the start, then one submission
        per ticked draft (T-060). ``False``: it was refused, so wait for the next event."""
        if self._sink.state.seq != state.seq:
            return True
        cause = self._latest
        try:
            await self._commit(draft.model_copy(update={"causation": cause.id}) if cause else draft)
        except InvalidEventError as exc:
            log.debug("Discarding stale plan step: %s", exc)
            return False
        return True

    async def _end_settled_run(self, state: KernelState) -> None:
        """When the scheduler has nothing more to plan and the active unattended run has
        nothing left either (its plan is done, or only the budget holds it), end it (T-055)."""
        reason = run_end_reason(state)
        run = state.unattended
        if reason is None or run is None or self._sink.state.seq != state.seq:
            return
        draft = typed_draft(
            UnattendedEnded(
                approval=run.approval,
                reason=reason,
                spent=run_spent_by_pool(state, self._configs),
            ),
            actor=KernelActor(),
            causation=self._latest.id if self._latest is not None else None,
        )
        try:
            await self._commit(draft)
        except InvalidEventError as exc:
            log.debug("The unattended run could not be ended: %s", exc)

    def _status(self, effect: _Effect) -> TaskStatus | None:
        record = self._sink.state.tasks[effect.record.spec.id]
        if record.attempts != effect.record.attempts:
            return None
        return record.status

    async def _attempt_note(self, effect: _Effect) -> str | None:
        spec = effect.record.spec
        worktree = self._worktrees.get(spec.id)
        if worktree is None:
            try:
                worktree = await self._git.task_worktree(spec.mission, spec.id)
            except Exception:  # noqa: BLE001 - no checkout: the attempt simply has no note
                return None
        return await asyncio.to_thread(read_attempt_note, worktree)

    async def _stamp(self, effect: _Effect, payload: Payload) -> Payload:
        """Add the end time and the ``attempt.md`` excerpt to an event that ends an attempt."""
        match payload:
            case TaskReported() | TaskFailed() | TaskInterrupted() if payload.at is None:
                note = payload.attempt_note or await self._attempt_note(effect)
                return payload.model_copy(update={"at": self._clock.now(), "attempt_note": note})
            case _:
                return payload

    async def _emit(self, effect: _Effect, payload: Payload) -> None:
        spec = effect.record.spec
        payload = await self._stamp(effect, payload)
        effect.cause = await self._commit(
            typed_draft(
                payload,
                actor=KernelActor(),
                mission=spec.mission,
                branch=spec.branch,
                causation=effect.cause.id,
            )
        )

    async def _run_effect(  # noqa: PLR0912 - one case per trigger
        self, effect: _Effect, payload: Payload | None
    ) -> None:
        spec = effect.record.spec
        try:
            match payload:
                case TaskSubmitted() if self._status(effect) is TaskStatus.SUBMITTED:
                    await self._emit(effect, TaskQueued(task=spec.id))
                case TaskDispatched() if self._status(effect) is TaskStatus.DISPATCHED:
                    await self._dispatch(effect, payload)
                case TaskDelivered() if self._status(effect) is TaskStatus.RUNNING:
                    await self._deliver_self(effect, payload)
                case TaskReported() if self._status(effect) is TaskStatus.REPORTED:
                    await self._verify(effect, payload)
                case TaskChecksCompleted() if self._status(effect) is TaskStatus.VERIFYING:
                    await self._after_checks(effect, payload)
                case ReviewRequested() if self._status(effect) in _REVIEWABLE:
                    await self._open_review(effect, payload)
                case ReviewCompleted() if self._status(effect) is TaskStatus.VERIFYING:
                    await self._settle_review(effect)
                case TaskVerified() | IntegrationRequested() if (
                    self._status(effect) is TaskStatus.VERIFIED
                ):
                    await self._integration(effect, payload)
                case TaskInterrupted() if self._status(effect) is TaskStatus.INTERRUPTED:
                    await self._auto_retry(effect)
                case None if effect.cause.type is EventType.TIMER_FIRED:
                    await self._on_timer(effect)
                case _:
                    pass
        except Exception as exc:
            if self._status(effect) is TaskStatus.CANCELLED:
                return
            log.exception("Effect for %s failed. Inspect its cause before retrying.", spec.id)
            await self._record_failure(effect, str(exc))

    async def _dispatch(self, effect: _Effect, route: TaskDispatched) -> None:
        if effect.record.spec.routing.self_run:
            await self._execute_self(effect, route)  # no driver: the commander does the work
        elif self._drivers_enabled:
            await self._execute(effect, route)
        else:
            log.warning(
                "No worker driver available for %s (%s). Enable fake drivers for a demo.",
                effect.record.spec.id,
                route.vendor,
            )

    async def _after_checks(self, effect: _Effect, payload: TaskChecksCompleted) -> None:
        """Fail the task or verify it; a review task reports its conclusion (REV-01, REV-02)."""
        spec = effect.record.spec
        failed = [result.name for result in payload.checks.results if not result.passed]
        if failed:
            reason = f"Checks failed: {', '.join(failed)}. Inspect checks.json and fix them."
            await self._emit(effect, TaskFailed(task=spec.id, reason=reason))
        elif spec.kind is TaskKind.REVIEW:
            await self._conclude_review(effect)
        else:
            await self._emit(effect, TaskVerified(task=spec.id))

    async def _timeout(self, effect: _Effect) -> None:
        if self._status(effect) is not TaskStatus.RUNNING:
            return
        spec = effect.record.spec
        minutes = spec.constraints.max_minutes
        try:
            await self._emit(
                effect,
                TaskInterrupted(
                    task=spec.id,
                    reason=InterruptReason.TIMEOUT,
                    detail=f"Task exceeded its {minutes}-minute runtime limit. "
                    "Inspect the worktree before retrying.",
                ),
            )
        except InvalidEventError:
            if self._status(effect) is TaskStatus.RUNNING:
                raise

    async def _on_timer(self, effect: _Effect) -> None:
        if str(effect.cause.payload.get("name", "")).startswith(STALL_TIMER):
            await self._stalled(effect)
        else:
            await self._timeout(effect)

    async def _stalled(self, effect: _Effect) -> None:
        """No driver event for ``stall_minutes``: interrupt the task and keep its worktree."""
        if self._status(effect) is not TaskStatus.RUNNING:
            return
        spec = effect.record.spec
        due = self._stall_due.get(spec.id)
        if due is not None and due > effect.cause.ts:
            return  # a driver event arrived after the timer fired; the deadline moved on
        minutes = self._configs.global_config.timeouts.stall_minutes
        try:
            await self._emit(
                effect,
                TaskInterrupted(
                    task=spec.id,
                    reason=InterruptReason.STALLED,
                    detail=f"The worker sent no event for {minutes} minutes and looks stuck. "
                    "Inspect the worktree and the raw output, then retry the task.",
                ),
            )
        except InvalidEventError:
            if self._status(effect) is TaskStatus.RUNNING:
                raise

    async def _auto_retry(self, effect: _Effect) -> None:
        """Retry an interrupted task once more by itself, if the rules allow (TSK-10, NFR-02)."""
        task = effect.record.spec.id
        if effect.record.spec.routing.self_run:
            return  # the commander decides whether to try again; it is woken by the interruption
        limit = self._configs.global_config.retry.max_auto
        reason = auto_retry_reason(self._sink.state, task, limit)
        if reason is None:
            return
        try:
            await self._emit(effect, TaskReady(task=task, reason=reason, retry=RetryBy.KERNEL))
        except InvalidEventError as exc:
            log.debug("Dropping a stale automatic retry of %s: %s", task, exc)

    async def _record_failure(self, effect: _Effect, detail: str) -> None:
        task = effect.record.spec.id
        status = self._status(effect)
        reason = f"Kernel action failed for {task}: {detail}. Inspect the worktree and retry."
        if status in WORKER_STATES:
            await self._emit(
                effect,
                TaskInterrupted(
                    task=task,
                    reason=InterruptReason.CRASHED,
                    detail=reason,
                ),
            )
        elif status in {TaskStatus.REPORTED, TaskStatus.VERIFYING}:
            await self._emit(effect, TaskFailed(task=task, reason=reason))
        elif status is TaskStatus.SUBMITTED:
            await self._emit(effect, TaskRejected(task=task, reason=reason))

    def _plan_start(
        self,
        effect: _Effect,
        route: TaskDispatched,
        worktree: Path,
        upstream: Mapping[TaskId, WorkerReport],
        audits: Mapping[TaskId, DeliveryAudit],
    ) -> _Start:
        """Decide between resuming and opening, from the state and the dispatch event (TSK-09)."""
        spec = effect.record.spec
        state = self._sink.state
        record = state.tasks[spec.id]
        predecessor = find_predecessor(record, state.tasks)
        decision = decide_session(
            spec,
            route.vendor,
            predecessor,
            self._configs.global_config.session_reuse,
            now=effect.cause.ts,  # the dispatch event's time, never a clock read (ADR-08)
        )
        log.info("Session for %s: %s.", spec.id, decision.reason)
        earlier = record.attempt_log[:-1]
        history = [(spec.id, attempt) for attempt in earlier]
        if not history and predecessor is not None:
            history = [(predecessor.task.id, predecessor.attempt)]
        return _Start(
            effect,
            route,
            worktree,
            decision,
            upstream,
            audits,
            history,
            answer=earlier[-1].answer if earlier else None,
            retry=record.attempt_log[-1].retry if record.attempt_log else None,
        )

    @staticmethod
    async def _read_leftover_note(start: _Start) -> None:
        """A crash can leave attempt.md behind without an event carrying it: read it now."""
        history = start.history
        if not history:
            return
        owner, last = history[-1]
        if owner == start.effect.record.spec.id and last.note is None:
            note = await asyncio.to_thread(read_attempt_note, start.worktree)
            history[-1] = (owner, last.model_copy(update={"note": note}))

    def _session_env(self, task_id: TaskId) -> dict[str, str]:
        """The variables only this task's session gets (T-088): its job token and the project
        whose kernel it talks to. Carried in ``SessionSpec.env``; the kernel's own environment is
        never changed, so parallel sessions cannot see each other's token."""
        if self._jobs_mgr is None:
            return {}
        env = {TASK_TOKEN_ENV: self._jobs_mgr.issue_token(task_id)}
        if self._project is not None:
            env[PROJECT_ENV] = str(self._project)
        return env

    async def _start_session(
        self, driver: Driver, start: _Start
    ) -> tuple[Session, str, int] | None:
        """Resume the earlier session if the decision says so, else open a new one.

        Returns the session, its first message and how many queued steering notes the message
        carries, or ``None`` if the task was stopped while its files were written. A session that
        cannot be resumed is replaced by a new one.
        """
        effect, spec, route = start.effect, start.effect.record.spec, start.route
        for resume in (start.decision.resume, None):
            fresh = resume is None
            context, contract = await asyncio.to_thread(
                partial(
                    prepare,
                    start.worktree,
                    spec,
                    route,
                    start.upstream,
                    start.audits,
                    history=start.history if fresh else (),
                    answer=start.answer if fresh else None,
                    retry=start.retry,
                    jobs=triggering_jobs(self._sink.state, spec.id),
                )
            )
            if self._status(effect) is not TaskStatus.DISPATCHED:
                return None
            session_spec = SessionSpec(
                task=spec.id,
                worktree=start.worktree,
                model=route.model,
                effort=route.effort,
                instructions=contract,
                network=spec.constraints.network,
                extra_writable=tuple(Path(path) for path in spec.constraints.extra_writable),
                env=self._session_env(spec.id),
            )
            if resume is not None:
                try:
                    resumed_session = await driver.resume(resume, session_spec)
                except Exception:
                    log.warning(
                        "Cannot resume session %s for %s; opening a new one.",
                        resume,
                        spec.id,
                        exc_info=True,
                    )
                    continue
                previous = start.history[-1]
                same = previous[0] == spec.id
                text = render_resume(
                    spec,
                    previous,
                    answer=start.answer,
                    context=None if same else context,
                    retry=start.retry,
                )
                notes, count = self._take_steers(spec.id)
                return resumed_session, notes + text + "\n" + contract, count
            opened = await driver.open(session_spec)
            notes, count = self._take_steers(spec.id)
            return opened, notes + context + "\n" + contract, count
        return None  # pragma: no cover - the second pass always returns

    def _take_steers(self, task: TaskId) -> tuple[str, int]:
        """The steering block for the first message, and how many of its notes are on record."""
        recorded = self._sink.state.tasks[task].pending_steers
        late = self._late_steers.pop(task, [])
        return render_steers((*recorded, *late)), len(recorded)

    def _start_raw_writer(self, effect: _Effect, driver: Driver) -> RawStreamWriter | None:
        if self._project is None or not isinstance(driver, _SupportsRawSink):
            return None
        spec = effect.record.spec
        writer = RawStreamWriter(
            raw_stream_path(self._project, spec.id, max(effect.record.attempts, 1)),
            now_fn=self._clock.now,
        )
        driver.attach_raw_sink(spec.id, writer.write_line)
        return writer

    async def _stop_raw_writer(
        self, task_id: TaskId, driver: Driver, writer: RawStreamWriter | None
    ) -> None:
        if writer is None:
            return
        if isinstance(driver, _SupportsRawSink):
            driver.detach_raw_sink(task_id)
        await asyncio.to_thread(writer.close)

    async def _run_session_turn(
        self,
        effect: _Effect,
        driver: Driver,
        session: Session,
        first_message: str,
        steers: int = 0,
    ) -> tuple[bool, TokenUsage | None]:
        spec = effect.record.spec
        turn = None
        confirmed: str | None = None
        finished = False
        usage: TokenUsage | None = None
        try:
            await self._emit(
                effect,
                TaskAccepted(
                    task=spec.id,
                    session=session.id,
                    at=self._clock.now(),
                    steers_delivered=steers,
                ),
            )
            turn = await driver.send(session, TurnInput(text=first_message))
            self._turns[spec.id] = (driver, session, turn)
            async for message in driver.events(session):
                self._touch(spec.id, effect.record.attempts)
                confirmed = message.session.id if isinstance(message, SessionStarted) else confirmed
                if isinstance(message, ErrorEvent) and message.turn in (None, turn):
                    await self._driver_error(effect, message)
                    return False, None
                if not isinstance(message, TurnStarted | Progress | ToolStep | TurnCompleted):
                    continue
                if message.turn != turn:
                    continue
                if self._status(effect) is TaskStatus.ACCEPTED:
                    await self._emit(effect, TaskStarted(task=spec.id, session=confirmed))
                if isinstance(message, TurnCompleted):
                    finished = True
                    usage = message.usage
                    break
            if not finished:
                raise RuntimeError(
                    "Driver stream ended before completion. Inspect the driver logs."
                )
        except asyncio.CancelledError:
            if turn is not None and not finished:
                await driver.interrupt(session, turn)
            raise
        finally:
            self._turns.pop(spec.id, None)
            await _finish_on_cancel(driver.close(session))
        return True, usage

    async def _open_worktree(
        self, effect: _Effect
    ) -> tuple[Path, Mapping[TaskId, WorkerReport], Mapping[TaskId, DeliveryAudit]] | None:
        """Make the task's workspace and what goes into it (the same for an executor's work and
        the commander's own): the branch, the author's change for a review or fix, the mission
        documents it names. ``None``: the repository is not ready, and the task is interrupted."""
        spec = effect.record.spec
        repo_status = await self._git.repo_status()
        if repo_status is not RepoStatus.READY:
            await self._emit(
                effect,
                TaskInterrupted(
                    task=spec.id,
                    reason=InterruptReason.REPO_NOT_READY,
                    detail=repo_not_ready_detail(repo_status),
                ),
            )
            return None
        integration = await self._git.create_integration(spec.mission, self._baseline)
        # A review or fix task starts from the branch of the work it examines; every other task
        # from the integration branch, which holds the merged work of its upstream tasks.
        author = author_task(spec)
        start = (await self._git.task_ref(spec.mission, author) if author else None) or integration
        worktree = await self._git.create_task(spec.mission, spec.id, start=start)
        await seed_worktree(self._git, spec, worktree, f"refs/heads/{integration}")
        if self._project is not None:
            missing = await copy_inputs(
                self._project / ".orchestra", spec.mission, spec.inputs.files, worktree
            )
            if missing:
                log.warning("%s names mission documents that do not exist: %s", spec.id, missing)
        if spec.kind is TaskKind.CONFLICT and spec.continue_from is not None:
            await self._git.begin_merge(worktree, spec.mission, spec.continue_from)
        upstream = {
            dep: report
            for dep in spec.inputs.upstream
            if (report := self._sink.state.tasks[dep].report) is not None
        }
        audits = {
            dep: audit
            for dep in spec.inputs.upstream
            if (audit := self._sink.state.tasks[dep].delivery) is not None
        }
        self._worktrees[spec.id] = worktree
        return worktree, upstream, audits

    async def _execute_self(self, effect: _Effect, route: TaskDispatched) -> None:
        """Prepare the workspace of a work order the commander does itself (T-071) and hand it
        over: no executor starts. ``task.started`` carries the path; the deadline of the order
        runs from it. The commander's ``task.delivered`` is what comes next."""
        spec = effect.record.spec
        opened = await self._open_worktree(effect)
        if opened is None:
            return
        worktree, upstream, audits = opened
        record = self._sink.state.tasks[spec.id]
        earlier = record.attempt_log[:-1]
        history = [(spec.id, attempt) for attempt in earlier]
        await asyncio.to_thread(
            partial(
                prepare,
                worktree,
                spec,
                route,
                upstream,
                audits,
                history=history,
                answer=earlier[-1].answer if earlier else None,
                retry=record.attempt_log[-1].retry if record.attempt_log else None,
            )
        )
        if self._status(effect) is not TaskStatus.DISPATCHED:
            return
        await self._emit(effect, TaskAccepted(task=spec.id, at=self._clock.now()))
        await self._emit(effect, TaskStarted(task=spec.id, worktree=str(worktree)))

    async def _deliver_self(self, effect: _Effect, payload: TaskDelivered) -> None:
        """The commander's own delivery (T-071): the kernel writes the report and ``attempt.md``
        from what it said, then delivers exactly as it does an executor's work: commit, then
        ``task.reported`` and the scope and check steps that follow."""
        spec = effect.record.spec
        worktree = self._worktrees.get(spec.id) or await self._git.task_worktree(
            spec.mission, spec.id
        )
        report = WorkerReport(
            task=spec.id,
            summary=payload.summary,
            files_changed=payload.files_changed,
            self_check=SelfCheck(
                passed=True,
                notes="Done by the commander, which has no shell here: the kernel runs the checks.",
            ),
            confidence=payload.confidence,
        )
        note = payload.notes.strip() or payload.summary

        def write() -> None:
            report_path = artifact(worktree, "report.json")
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(
                report.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n"
            )
            artifact(worktree, "attempt.md").write_text(note + "\n", encoding="utf-8", newline="\n")

        await asyncio.to_thread(write)
        await self._deliver(effect, worktree)

    async def _execute(self, effect: _Effect, route: TaskDispatched) -> None:
        spec = effect.record.spec
        driver = self._drivers.get(route.vendor)
        if driver is None:
            raise RuntimeError(f"No driver for {route.vendor}. Configure it before retrying.")
        opened = await self._open_worktree(effect)
        if opened is None:
            return
        worktree, upstream, audits = opened
        await install_worker_skill(self._git, worktree, route.vendor)
        start = self._plan_start(effect, route, worktree, upstream, audits)
        await self._read_leftover_note(start)
        raw_writer = self._start_raw_writer(effect, driver)
        try:
            started = await self._start_session(driver, start)
            if started is None:
                return
            session, first_message, steers = started
            completed, usage = await self._run_session_turn(
                effect, driver, session, first_message, steers
            )
            if not completed:
                return
        finally:
            await self._stop_raw_writer(spec.id, driver, raw_writer)
        await self._attribute_cost(effect, route.vendor, usage)
        await self._deliver(effect, worktree)

    async def _attribute_cost(
        self, effect: _Effect, vendor: Vendor, usage: TokenUsage | None
    ) -> None:
        """Book the finished turn's tokens in the quota ledger (QTA-02)."""
        if usage is None or self._status(effect) is None:
            return
        cost = build_cost(
            effect.record.spec.id,
            vendor,
            usage,
            state=self._sink.state.vendors.get(vendor),
            config=self._configs.global_config.quota,
            at=self._clock.now(),
        )
        if cost is not None:
            await self._emit(effect, cost)

    async def _driver_error(self, effect: _Effect, event: ErrorEvent) -> None:
        task = effect.record.spec.id
        error = event.error
        if isinstance(error, RateLimitError):
            payload = TaskInterrupted(
                task=task,
                reason=InterruptReason.RATE_LIMITED,
                until=error.resets_at,
                detail=f"{error.raw!s}. Wait for the vendor quota to reset.",
            )
        else:
            reason = (
                InterruptReason.TRANSIENT_ERROR
                if error.category == "transient"
                else InterruptReason.CRASHED
            )
            payload = TaskInterrupted(
                task=task,
                reason=reason,
                detail=f"{error.raw!s}. Inspect the driver logs and retry.",
            )
        await self._emit(effect, payload)

    async def _deliver(self, effect: _Effect, worktree: Path) -> None:
        task = effect.record.spec.id
        if self._status(effect) is not TaskStatus.RUNNING:
            return
        if effect.record.spec.kind is TaskKind.REVIEW:
            await self._deliver_review(effect, worktree)
            return
        try:
            report = await asyncio.to_thread(read_report, worktree, task)
            await asyncio.to_thread(check_attempt_log, worktree)
        except (OSError, ValueError) as exc:
            reason = f"Incomplete delivery: {exc}. Write a valid .orchestra-task/report.json."
            await self._emit(effect, TaskFailed(task=task, reason=reason))
            return
        discarded: tuple[str, ...] = ()
        try:
            if effect.record.spec.constraints.paths_allowed:
                discarded = await self._git.discard_stray_untracked(
                    worktree, effect.record.spec.constraints.paths_allowed
                )
            await self._git.commit_delivery(worktree, _commit_message(effect.record.spec))
        except GitOpsError as exc:
            reason = f"The delivery could not be committed: {exc}"
            await self._emit(effect, TaskFailed(task=task, reason=reason))
            return
        await self._emit(effect, TaskReported(report=report, discarded=discarded))

    async def _verify(self, effect: _Effect, payload: TaskReported) -> None:
        spec = effect.record.spec
        worktree = await self._git.task_worktree(spec.mission, spec.id)
        base = f"refs/heads/orchestra/{spec.mission}/integration"
        changed = await self._git.changed_files(worktree, base)
        if spec.kind is TaskKind.REVIEW:
            stray = await stray_edits(self._git, spec, worktree, base)
            if stray:
                reason = (
                    f"The reviewer changed files: {', '.join(stray)}. "
                    "A review is read-only; revert them and review again."
                )
                await self._emit(effect, TaskFailed(task=spec.id, reason=reason))
                return
            changed = ()
        if spec.constraints.paths_allowed:
            outside = out_of_scope(changed, spec.constraints.paths_allowed)
            if outside:
                reason = (
                    f"Paths outside the task scope: {', '.join(outside)}. Either have the "
                    "executor revert these changes, or submit a new work order with "
                    f"continue_from={spec.id} and these paths added to constraints.paths_allowed."
                )
                await self._emit(effect, TaskFailed(task=spec.id, reason=reason))
                return
        if payload.report.questions:
            await self._emit(effect, TaskBlocked(task=spec.id, questions=payload.report.questions))
            return
        audit = audit_delivery(payload.report, changed).model_copy(
            update={"discarded": payload.discarded}
        )
        if not audit.consistent:
            log.info(
                "Report of %s differs from git: unreported %s, not changed %s.",
                spec.id,
                audit.unreported,
                audit.not_changed,
            )
        checks = await run_checks(spec.id, worktree, spec.checks, clock=self._clock)
        path = await asyncio.to_thread(artifact, worktree, "checks.json")
        await asyncio.to_thread(path.parent.mkdir, parents=True, exist_ok=True)
        await write_checks_report(checks, path.parent)
        await self._emit(effect, TaskChecksCompleted(checks=checks, delivery=audit))

    async def _integration(
        self, effect: _Effect, trigger: TaskVerified | IntegrationRequested
    ) -> None:
        if isinstance(trigger, TaskVerified):
            await self._auto_integrate(effect)
        else:
            await self._integrate(effect)

    async def _auto_integrate(self, effect: _Effect) -> None:
        """Ask for the merge of a task that was just verified, if the configuration says so."""
        spec = effect.record.spec
        record = self._sink.state.tasks[spec.id]
        if (
            not self._configs.global_config.integration.auto_on_verified
            or spec.kind is TaskKind.REVIEW
            or record.integration is not None
        ):
            return
        try:
            await self._emit(effect, IntegrationRequested(task=spec.id))
        except InvalidEventError as exc:
            log.debug("Not merging %s automatically: %s", spec.id, exc)

    async def _integrate(self, effect: _Effect) -> None:
        """Merge a verified task into the integration branch, or turn a conflict into a task."""
        spec = effect.record.spec
        if self._sink.state.tasks[spec.id].integration is not IntegrationStatus.REQUESTED:
            return  # already answered: a repeated request or a restart
        try:
            result = await self._git.merge_task(spec.mission, spec.id)
        except GitOpsError as exc:
            reason = f"The merge of {spec.id} failed: {exc}"
            await self._emit(effect, IntegrationConflict(task=spec.id, reason=reason))
            return
        if result.commit is not None:
            await self._emit(effect, IntegrationMerged(task=spec.id, commit=result.commit))
        else:
            await self._open_conflict(effect, result.conflicts)

    async def _open_conflict(self, effect: _Effect, files: tuple[str, ...]) -> None:
        """Submit the task that resolves a merge conflict (REV-04), then record the conflict."""
        task = effect.record.spec.id
        for _ in range(_ID_RETRIES):
            state = self._sink.state
            existing = conflict_task_of(state, task)  # a restart finds the task it submitted
            resolver = existing.spec.id if existing is not None else None
            if resolver is None:
                spec = build_conflict_spec(
                    state, state.tasks[task], next_task_id(state.tasks), files
                )
                try:
                    await self._emit(effect, TaskSubmitted(spec=spec))
                except InvalidEventError as exc:
                    if exc.code is RejectCode.DUPLICATE:  # someone took the number: pick again
                        continue
                    reason = (
                        f"Merging {task} conflicts in {', '.join(files)}, and the conflict task "
                        f"could not be submitted: {exc.reason}. {exc.hint}"
                    )
                    await self._emit(
                        effect, IntegrationConflict(task=task, files=files, reason=reason)
                    )
                    return
                resolver = spec.id
            await self._emit(
                effect, IntegrationConflict(task=task, files=files, resolution_task=resolver)
            )
            return
        raise RuntimeError(f"No free task number for the conflict task of {task}. Merge again.")

    async def _deliver_review(self, effect: _Effect, worktree: Path) -> None:
        """A review task delivers ``review.json``; the kernel files a report built from it."""
        task = effect.record.spec.id
        try:
            review = await asyncio.to_thread(read_review, worktree)
        except (OSError, ValueError) as exc:
            reason = f"Incomplete delivery: {exc}. Write a valid .orchestra-task/review.json."
            raw = await asyncio.to_thread(_review_excerpt, worktree)
            if raw:  # the commander still gets what the reviewer wrote
                reason += f" What it wrote (unusable as a verdict): {raw}"
            await self._emit(effect, TaskFailed(task=task, reason=reason))
            return
        await self._emit(effect, TaskReported(report=review_report(task, review)))

    async def _conclude_review(self, effect: _Effect) -> None:
        """Hand the conclusion to the reviewed task's record, then verify the review task itself.

        The conclusion is an opinion: it is written to the reviewed task as ``review.completed``,
        which wakes the commander, and changes nothing about that task's status (REV-02).
        """
        spec = effect.record.spec
        reviewed = self._sink.state.tasks.get(spec.review_of) if spec.review_of else None
        if reviewed is not None and reviewed.status in _REVIEWABLE and reviewed.review_pending:
            worktree = await self._git.task_worktree(spec.mission, spec.id)
            review = await asyncio.to_thread(read_review, worktree)
            completed = ReviewCompleted(
                task=reviewed.spec.id,
                review_task=spec.id,
                verdict=review.verdict,
                findings=review.findings,
            )
            await self._emit(effect, completed)
        await self._emit(effect, TaskVerified(task=spec.id))

    async def _open_review(self, effect: _Effect, request: ReviewRequested) -> None:
        """Submit the review task a ``review.requested`` asks for, unless one is under way."""
        task = effect.record.spec.id
        for _ in range(_ID_RETRIES):
            state = self._sink.state
            if not needs_review_task(state, task):
                return
            spec = build_review_spec(state.tasks[task], next_task_id(state.tasks), request.vendor)
            try:
                await self._emit(effect, TaskSubmitted(spec=spec))
            except InvalidEventError as exc:
                if exc.code is not RejectCode.DUPLICATE:  # someone took the number: pick again
                    raise
            else:
                return
        raise RuntimeError(f"No free task number for the review of {task}. Retry the review.")

    async def _settle_review(self, effect: _Effect) -> None:
        """A review that was under way when the kernel was upgraded ended: its task waits in
        ``verifying`` with passing checks, and is verified now whatever the review said."""
        task = effect.record.spec.id
        record = self._sink.state.tasks.get(task)
        if (
            record is not None
            and record.status is TaskStatus.VERIFYING
            and not record.review_pending
        ):
            await self._emit(effect, TaskVerified(task=task))

    async def wait_idle(self) -> None:
        """Wait until locally scheduled work is done (a hanging worker keeps this pending)."""
        while True:
            tasks = [job for _, job in self._jobs.values() if not job.done()]
            tasks.extend(self._quota.pending())
            if self._scheduler is not None and not self._scheduler.done():
                tasks.append(self._scheduler)
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)

    async def refresh_quota(self) -> None:
        """Trigger an on-demand quota refresh (throttled and coalesced in ``QuotaEffects``)."""
        await self._quota.refresh_now()

    async def close(self) -> None:
        """Stop scheduling and clean up owned work before the kernel ports close."""
        self._closed = True
        tasks = [job for _, job in self._jobs.values()]
        tasks.extend(self._steering)
        tasks.extend(self._notices)
        if self._scheduler is not None:
            tasks.append(self._scheduler)
        for job in tasks:
            if not job.cancelling():
                job.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._quota.close()
