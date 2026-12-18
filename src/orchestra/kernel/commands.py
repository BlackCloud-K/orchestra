"""The command layer (architecture.md 3.3): one command, one event (ADR-04).

Each command builds exactly one event draft and hands it to the kernel, which runs the
reducer's ``check`` before writing. If the reducer rejects the draft, the command layer writes
a ``command.rejected`` event instead (with the reducer's ``code``, ``reason`` and ``hint``) and
raises :class:`CommandRejectedError`. A command that names an object which does not exist
(the mission or task in the URL) raises :class:`NotFoundError` and writes nothing.

Format validation happens before a command is built (pydantic models at the API boundary);
operations that need two events (create a task, then a branch for it) are two commands sent
by the client, never merged here.
"""

import asyncio
import hashlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from orchestra.kernel import mission_docs
from orchestra.kernel.cautious import resolve_submission
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.consent import answer_is_users, recent_user_texts
from orchestra.kernel.core import Kernel
from orchestra.kernel.gitops import (
    GitOpsError,
    MainlineMerge,
    MainlineRefusedError,
    RepoStatus,
    check_repo_ready,
    execute_repo_init,
    merge_mainline,
    plan_repo_init,
    repo_not_ready_detail,
)
from orchestra.kernel.identity import (
    actor_thread,
    actual_commander,
    describe_actor,
    hash_token,
    hosted_brain_thread,
    is_hosted_brain,
    is_unidentified,
    missing_session_reason,
    new_seat_token,
    seat_conflict,
    session_identity,
)
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.redlines import (
    mission_update_redline,
    next_approval_id,
    pool_spent_weekly_pct,
    run_spent_by_pool,
)
from orchestra.kernel.reducers import InvalidEventError, RejectCode, check
from orchestra.kernel.reducers.context import authorize_command, describe, same_session
from orchestra.kernel.reducers.missions import CompletionImpact, mission_completion_impact
from orchestra.kernel.reducers.state import (
    ApprovalState,
    IntegrationStatus,
    KernelState,
    MissionStatus,
    TaskStatus,
    UnattendedRun,
)
from orchestra.kernel.reducers.tasks import NON_TERMINAL
from orchestra.kernel.requirements import requirements_digest, write_requirements
from orchestra.kernel.review import next_task_id
from orchestra.kernel.scheduler import describe_next_route
from orchestra.schemas.api import (
    CHAT_BRAIN_ENTRY,
    ENTRY_FOR_VENDOR,
    ApprovalBody,
    ApprovalResolveBody,
    BranchBody,
    DecisionDraft,
    DeliverBody,
    DocBody,
    DocInfoView,
    DocList,
    DocView,
    HandoverBody,
    KnowledgeBody,
    PlanBody,
    ProposalBody,
    RelayBody,
    ScoreboardBody,
    SeatTransferBody,
    SupersedeBody,
    UnattendedBody,
    UtteranceBody,
)
from orchestra.schemas.common import ApprovalId, BranchId, DecisionId, MissionId, TaskId, Vendor
from orchestra.schemas.decision import DecisionRecord
from orchestra.schemas.events import (
    Actor,
    BrainActor,
    Event,
    EventDraft,
    EventType,
    KernelActor,
    UserActor,
)
from orchestra.schemas.mission import Budget, MissionProposalSpec, MissionSpec
from orchestra.schemas.payloads import (
    DEFAULT_UNATTENDED_BUDGET_PCT,
    SPOKEN_CHANNELS,
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    AutonomyLevel,
    BranchCompleted,
    BranchCreated,
    BranchHandedOver,
    BranchReopened,
    CommandRejected,
    ConsentChannel,
    DecisionRecorded,
    DecisionSuperseded,
    ExpectedImpact,
    IntegrationRequested,
    InterruptReason,
    KnowledgeWritten,
    MainlineMerged,
    MainlineMergeFailed,
    MainlineMergeRequested,
    MissionActivated,
    MissionCompleted,
    MissionCreated,
    MissionDocWritten,
    MissionLifecycleProposal,
    MissionReopened,
    MissionUpdated,
    Payload,
    PlanUpdated,
    PresenceSet,
    ProjectAutonomySet,
    ProjectReserveSet,
    ProposalMade,
    RelayForwarded,
    RetryBy,
    ReviewRequested,
    ScoreboardItemAdded,
    ScoreboardItemRemoved,
    ScoreboardItemUpdated,
    SeatClaimed,
    SeatReleased,
    SeatTransferProposal,
    SeatTransferred,
    SessionIdentity,
    TaskAnswered,
    TaskCancelled,
    TaskDelivered,
    TaskReady,
    TaskSteered,
    TaskSubmitted,
    ToolPermissionDeferred,
    ToolPermissionDeferredReason,
    ToolPermissionNotified,
    ToolPermissionRequest,
    ToolPermissionReused,
    ToolPermissionReuseGranted,
    UnattendedBudgetChanged,
    UnattendedDeferred,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UnattendedStatus,
    UserConsent,
    UserUtterance,
    typed_draft,
)
from orchestra.schemas.spec import DecisionRef, TaskSpec, TaskSubmission, Tier

log = logging.getLogger(__name__)

_STATUS_TEXT = {"draft": "未进行", "active": "进行中", "paused": "未进行", "completed": "已完成"}
_LIFECYCLE_EVENTS = frozenset(
    {
        EventType.MISSION_ACTIVATED,
        EventType.MISSION_PAUSED,
        EventType.MISSION_COMPLETED,
        EventType.MISSION_REOPENED,
        EventType.MISSION_ABANDONED,
    }
)


class CommandError(Exception):
    """A command did not produce its event."""

    def __init__(self, code: str, reason: str, hint: str) -> None:
        super().__init__(f"{reason}. {hint}")
        self.code = code
        self.reason = reason
        self.hint = hint


class NotFoundError(CommandError):
    """The object the command addresses does not exist. Nothing was written."""

    def __init__(self, reason: str, hint: str) -> None:
        super().__init__("not_found", reason, hint)


class InvalidInputError(CommandError):
    """The command's input is unusable (a document name or text, T-071). Nothing was written."""

    def __init__(self, reason: str, hint: str) -> None:
        super().__init__("invalid_request", reason, hint)


class CommandRejectedError(CommandError):
    """The reducer rejected the command; a ``command.rejected`` event was written."""

    def __init__(self, error: InvalidEventError, rejection: Event) -> None:
        super().__init__(error.code.value, error.reason, error.hint)
        self.rejection = rejection


class MainlineMergeError(CommandError):
    """The merge into the mainline was not done. A ``mainline.merge_failed`` event was written;
    the approval can be used again once the cause is gone (T-069)."""

    def __init__(self, reason: str, hint: str, event: Event) -> None:
        super().__init__("mainline_merge_failed", reason, hint)
        self.event = event


class AmbiguousMissionError(CommandError):
    """No mission id was given and more than one mission is active (T-049). Nothing was written."""

    def __init__(self, active: tuple[MissionId, ...], titles: dict[MissionId, str]) -> None:
        listed = ", ".join(f"{m} ({titles.get(m, '')})" for m in active)
        super().__init__(
            "ambiguous_mission",
            f"{len(active)} missions are active ({listed}) and no mission was named",
            "Say which one: pass the mission id (the 'mission' parameter, --mission, or ?mission=)",
        )


def resolve_mission(state: KernelState, mission: MissionId | None) -> MissionId | None:
    """The mission a command means: the one named, else the only active one, else ``None``.
    Several active missions and none named is an error that lists them (T-049)."""
    if mission is not None:
        return mission
    active = state.active_missions
    if len(active) > 1:
        raise AmbiguousMissionError(active, {m: state.missions[m].spec.title for m in active})
    return state.default_mission


def require_mission(state: KernelState, mission: MissionId) -> None:
    if mission not in state.missions:
        raise NotFoundError(
            f"mission {mission} does not exist",
            "Check the mission id; GET /api/v1/status lists the missions",
        )


def require_task(state: KernelState, task: TaskId) -> None:
    if task not in state.tasks:
        raise NotFoundError(
            f"task {task} does not exist",
            "Check the task id; GET /api/v1/status?mission=<id> lists a mission's tasks",
        )


def _never(_task: TaskId) -> bool:
    return False


@dataclass(frozen=True, slots=True)
class SeatIssued:
    """A seat claim that succeeded (or triggered a transfer approval): the event, token, and
    optional pending approval id."""

    event: Event
    token: str
    pending_approval: ApprovalId | None = None
    deferred: bool = False
    """An unattended run put the transfer request off until morning (T-059): no card, no seat;
    ``event`` is the ``unattended.deferred`` event."""


@dataclass(frozen=True, slots=True)
class MissionChange:
    """Result of changing a mission description: the event, and the approval when the change
    touched a red line and waits for the user (DEC-03)."""

    event: Event
    approval: ApprovalId | None = None
    deferred: bool = False
    """An unattended run put the request off until morning (T-059): no card, nothing applied."""
    seat_held: bool = False
    seat_token: str | None = None
    note: str | None = None
    """After a brain reopened or activated a mission (T-075): the brain commands it now
    (``seat_held``; ``seat_token`` when it was just claimed), or why it does not and what to do."""


@dataclass(frozen=True, slots=True)
class MissionProposalOutcome:
    """Result of proposing a mission: either an approval request or a directly created mission."""

    event: Event
    approval: ApprovalId | None = None
    mission: MissionId | None = None
    activated: bool = False
    seat_held: bool = False
    seat_token: str | None = None
    note: str | None = None
    """What to do next when the new mission got no commander (T-049)."""
    deferred: bool = False
    """An unattended run put the proposal off until morning (T-059): no card."""


@dataclass(frozen=True, slots=True)
class MainlineOutcome:
    """The merge into the mainline that was done (T-069)."""

    event: Event
    merge: MainlineMerge


class Commands:
    """Turns API calls into events on a :class:`Kernel`, on behalf of one actor per call."""

    def __init__(
        self,
        kernel: Kernel,
        *,
        can_steer: Callable[[TaskId], bool] | None = None,
        configs: LoadedConfigs | None = None,
        models: ModelDirectory | None = None,
    ) -> None:
        self._kernel = kernel
        self._models = models or (
            ModelDirectory(configs.global_config) if configs is not None else None
        )
        self._can_steer: Callable[[TaskId], bool] = can_steer or _never
        self._configs = configs
        self._mainline_lock = asyncio.Lock()

    @property
    def kernel(self) -> Kernel:
        return self._kernel

    async def execute(self, command: str, draft: EventDraft) -> Event:
        """Write ``draft`` as the one event of ``command``, or record why it was rejected."""
        if is_unidentified(draft.actor) and draft.type is not EventType.PROPOSAL_MADE:
            reason, hint = missing_session_reason()
            raise await self._rejected(
                command, draft, InvalidEventError(RejectCode.NOT_AUTHORIZED, reason, hint)
            )
        try:
            return await self._kernel.emit(draft)
        except InvalidEventError as exc:
            raise await self._rejected(command, draft, exc) from exc

    async def refuse(
        self,
        command: str,
        actor: Actor,
        mission: MissionId | None,
        reason: str,
        hint: str,
        *,
        code: RejectCode = RejectCode.NOT_AUTHORIZED,
    ) -> CommandRejectedError:
        """Record a rejection decided before any event was built (for example a bad token)."""
        draft = EventDraft(type=EventType.COMMAND_REJECTED, actor=actor, mission=mission)
        error = InvalidEventError(code, reason, hint)
        return await self._rejected(command, draft, error)

    async def _rejected(
        self, command: str, draft: EventDraft, exc: InvalidEventError
    ) -> CommandRejectedError:
        rejected = typed_draft(
            CommandRejected(
                command=command,
                code=exc.code.value,
                reason=exc.reason,
                hint=exc.hint,
                rejected_type=None if draft.type is EventType.COMMAND_REJECTED else draft.type,
            ),
            actor=draft.actor,
            mission=draft.mission,
            branch=draft.branch,
            causation=draft.causation,
        )
        event = await self._kernel.emit(rejected)
        log.info("command %s rejected (%s): %s", command, exc.code, exc.reason)
        return CommandRejectedError(exc, event)

    # ------------------------------------------------------------------ missions

    async def set_autonomy(self, autonomy: AutonomyLevel, *, actor: Actor) -> Event:
        draft = typed_draft(ProjectAutonomySet(autonomy=autonomy), actor=actor)
        return await self.execute("project.autonomy_set", draft)

    async def set_reserve(self, five_hour: float, weekly: float, *, actor: Actor) -> Event:
        draft = typed_draft(ProjectReserveSet(five_hour=five_hour, weekly=weekly), actor=actor)
        return await self.execute("project.reserve_set", draft)

    async def set_presence(self, *, away: bool, actor: Actor) -> Event:
        """The user says they are away or back (T-079)."""
        return await self.execute(
            "project.presence", typed_draft(PresenceSet(away=away), actor=actor)
        )

    async def request_tool_permission(
        self, request: ToolPermissionRequest, question: str, *, actor: BrainActor
    ) -> tuple[Event, ApprovalId]:
        """The card for a call a brain's CLI wants to make (T-079). It never goes through
        :meth:`_ask_user`: an unattended run does not put it off, the card is how the user
        sees what the brain wanted when they are back."""
        chosen: list[ApprovalId] = []

        def build(state: KernelState) -> EventDraft:
            approval = next_approval_id(state)
            chosen[:] = [approval]
            return typed_draft(
                ApprovalRequested(
                    approval=approval,
                    kind=ApprovalKind.TOOL_PERMISSION,
                    question=question,
                    tool_permission=request,
                ),
                actor=actor,
            )

        event = await self._allocated("approvals.tool_permission", build)
        return event, chosen[0]

    async def defer_tool_permission(
        self, approval: ApprovalId, reason: ToolPermissionDeferredReason
    ) -> Event:
        draft = typed_draft(
            ToolPermissionDeferred(approval=approval, reason=reason), actor=KernelActor()
        )
        return await self.execute("approvals.tool_permission_deferred", draft)

    async def grant_tool_permission_reuse(self, approval: ApprovalId, minutes: float) -> Event:
        """Allow the identical call once more for ``minutes`` (T-080); the end time comes from
        the kernel's clock and is written into the event."""
        until = self._kernel.clock.now() + timedelta(minutes=minutes)
        draft = typed_draft(
            ToolPermissionReuseGranted(approval=approval, until=until), actor=KernelActor()
        )
        return await self.execute("approvals.tool_permission_reuse_granted", draft)

    async def spend_tool_permission_reuse(self, approval: ApprovalId) -> Event:
        draft = typed_draft(ToolPermissionReused(approval=approval), actor=KernelActor())
        return await self.execute("approvals.tool_permission_reused", draft)

    async def note_tool_permission(self, approval: ApprovalId) -> Event:
        draft = typed_draft(ToolPermissionNotified(approval=approval), actor=KernelActor())
        return await self.execute("approvals.tool_permission_notified", draft)

    async def create_mission(
        self,
        spec: MissionSpec,
        *,
        actor: Actor,
        proposer: SessionIdentity | None = None,
        active: bool = False,
    ) -> Event:
        """Create a mission; with ``active`` it starts active, with no draft step (T-049)."""
        draft = typed_draft(
            MissionCreated(spec=spec, proposer=proposer, active=active),
            actor=actor,
            mission=spec.id,
        )
        return await self.execute("missions.create", draft)

    async def create_branch(self, mission: MissionId, body: BranchBody, *, actor: Actor) -> Event:
        require_mission(self._kernel.state, mission)
        draft = typed_draft(
            BranchCreated(title=body.title), actor=actor, mission=mission, branch=body.id
        )
        return await self.execute("missions.branches.create", draft)

    async def _expect_status(
        self, command: str, draft: EventDraft, mission: MissionId, expected: str | None
    ) -> None:
        """Optimistic concurrency (T-044): a caller that says which status it saw is refused
        when the mission has moved on, so a click and a model's tool call cannot overwrite each
        other. ``None``: the caller did not say, nothing is checked."""
        if expected is None:
            return
        current = self._kernel.state.missions[mission].status
        if current.value == expected:
            return
        who = await asyncio.to_thread(self._last_lifecycle_actor, mission)
        raise await self._rejected(
            command,
            draft,
            InvalidEventError(
                RejectCode.STALE_STATE,
                f"任务 {mission} 已被 {who} 改为 {_STATUS_TEXT[current.value]}"
                f" (这次操作以为它是 {_STATUS_TEXT.get(expected, expected)})",
                "请看最新状态后再操作",
            ),
        )

    def _last_lifecycle_actor(self, mission: MissionId) -> str:
        found = "别处"
        for event in self._kernel.events():
            if event.mission == mission and event.type in _LIFECYCLE_EVENTS:
                found = describe_actor(event.actor)
        return found

    async def activate_mission(
        self, mission: MissionId, *, actor: Actor, expected: str | None = None
    ) -> Event:
        require_mission(self._kernel.state, mission)
        draft = typed_draft(MissionActivated(), actor=actor, mission=mission)
        await self._expect_status("missions.activate", draft, mission, expected)
        return await self.execute("missions.activate", draft)

    async def complete_mission(
        self,
        mission: MissionId,
        *,
        actor: Actor,
        expected: str | None = None,
        expected_impact: ExpectedImpact | None = None,
    ) -> Event:
        require_mission(self._kernel.state, mission)
        plan = mission_completion_impact(self._kernel.state, mission)
        draft = typed_draft(
            MissionCompleted(withdrawn=plan.withdrawn, closed_approvals=plan.closed_approvals),
            actor=actor,
            mission=mission,
        )
        await self._expect_status("missions.complete", draft, mission, expected)
        if expected_impact is not None:
            await self._check_impact("missions.complete", draft, mission, plan, expected_impact)
        return await self.execute("missions.complete", draft)

    async def reopen_mission(
        self, mission: MissionId, *, actor: Actor, expected: str | None = None
    ) -> Event:
        require_mission(self._kernel.state, mission)
        draft = typed_draft(MissionReopened(activate=True), actor=actor, mission=mission)
        await self._expect_status("missions.reopen", draft, mission, expected)
        return await self.execute("missions.reopen", draft)

    async def mission_lifecycle(
        self,
        mission: MissionId,
        action: Literal["activate", "complete", "reopen"],
        *,
        actor: Actor,
        expected: str | None = None,
        expected_impact: ExpectedImpact | None = None,
        seat_entry: str | None = None,
    ) -> MissionChange:
        """Transition a mission's lifecycle (T-049).

        The user (console, CLI) acts directly. A brain must carry ``expected_impact`` to complete
        a mission: the commander of a mission in ``auto`` mode then completes it at once; the
        commander in ``ask`` mode, and any brain that is not the commander, creates an approval
        card that lists the impact. ``activate`` (old paused or draft missions) and ``reopen``
        are the commander's in ``auto`` mode and an approval in ``ask`` mode. A brain that
        reopens or activates a mission that has no commander becomes it, when its conversation
        commands no other mission (T-075; ``seat_entry`` says where the brain lives)."""
        state = self._kernel.state
        require_mission(state, mission)
        mission_state = state.missions[mission]
        if action == "activate":
            command, payload = "missions.activate", MissionActivated()
        elif action == "complete":
            command, payload = "missions.complete", MissionCompleted()
        else:
            command, payload = "missions.reopen", MissionReopened(activate=True)
        draft = typed_draft(payload, actor=actor, mission=mission)
        if not isinstance(actor, BrainActor):
            return await self._lifecycle_now(
                mission,
                action=action,
                command=command,
                draft=draft,
                actor=actor,
                expected=expected,
                expected_impact=expected_impact,
            )
        seat = mission_state.seat
        commander = seat is not None and same_session(actor, seat.holder)
        if action != "complete" and (action != "reopen" or seat is not None):
            try:
                authorize_command(mission, mission_state, actor, what=f"{action} mission")
            except InvalidEventError as exc:
                raise await self._rejected(command, draft, exc) from exc
        await self._expect_status(command, draft, mission, expected)
        ask = state.autonomy is AutonomyLevel.ASK
        if action == "complete":
            plan = mission_completion_impact(state, mission)
            await self._check_draft(command, draft)
            if expected_impact is None:
                raise await self._rejected(
                    command,
                    draft,
                    InvalidEventError(
                        RejectCode.STALE_STATE,
                        f"completing {mission} needs expected_impact; completing it now would "
                        f"{describe_impact(state, plan)}",
                        "Tell the user this impact first; once they agree, call mission_complete "
                        "again with expected_impact (the work orders and approvals listed)",
                    ),
                )
            await self._check_impact(command, draft, mission, plan, expected_impact)
            if commander and not ask:
                event = await self.complete_mission(
                    mission, actor=actor, expected=expected, expected_impact=expected_impact
                )
                return MissionChange(event=event)
        elif not ask:
            changed = await self._lifecycle_now(
                mission,
                action=action,
                command=command,
                draft=draft,
                actor=actor,
                expected=expected,
                expected_impact=expected_impact,
            )
            return await self._take_command(changed, mission, actor, seat_entry)
        else:
            await self._check_draft(command, draft)
        impact = expected_impact if action == "complete" and expected_impact is not None else None
        question = _lifecycle_question(state, action, mission, mission_state.spec.title, impact)
        proposal = MissionLifecycleProposal(action=action, expected_impact=impact)
        event, approval = await self._ask_user(
            f"approvals.{action}_mission",
            ApprovalKind.MISSION_LIFECYCLE,
            question,
            lambda approval, _state: typed_draft(
                ApprovalRequested(
                    approval=approval,
                    kind=ApprovalKind.MISSION_LIFECYCLE,
                    question=question,
                    mission_lifecycle=proposal,
                ),
                actor=actor,
                mission=mission,
            ),
            actor=actor,
        )
        return MissionChange(event=event, approval=approval, deferred=approval is None)

    async def _take_command(
        self, change: MissionChange, mission: MissionId, actor: Actor, seat_entry: str | None
    ) -> MissionChange:
        """The brain that reopened or activated ``mission`` becomes its commander when nobody is
        and its conversation commands no other mission: a second command (``seat.claimed``),
        after the lifecycle event (ADR-04, T-075). Says why when it does not."""
        state = self._kernel.state
        found = state.missions[mission]
        if (
            not isinstance(actor, BrainActor)
            or is_unidentified(actor)
            or found.status is not MissionStatus.ACTIVE
        ):
            return change
        if found.seat is not None:
            if same_session(actor, found.seat.holder):
                return replace(change, seat_held=True, note=held_note(mission))
            return replace(
                change,
                note=f"任务 {mission} 已有总指挥 ({describe(found.seat.holder)}), 你没有认领; "
                "你可以作为顾问参与, 或请用户把指挥权转给你",
            )
        holder = session_identity(actor.vendor, actor.session, seat_entry)
        other = seat_conflict(state, mission, holder)
        if other is not None:
            reason, hint = conversation_busy(other)
            return replace(change, note=f"{mission} 已生效, 但你没有认领它: {reason}; {hint}")
        issued = await self.claim_seat(mission, actor=actor, entry=seat_entry)
        held = issued.pending_approval is None
        return replace(
            change,
            seat_held=held,
            seat_token=issued.token if held else None,
            note=held_note(mission) if held else None,
        )

    async def _lifecycle_now(
        self,
        mission: MissionId,
        *,
        action: str,
        command: str,
        draft: EventDraft,
        actor: Actor,
        expected: str | None,
        expected_impact: ExpectedImpact | None,
    ) -> MissionChange:
        if action == "complete":
            # Completing withdraws orders and closes approvals by one impact rule (T-047).
            event = await self.complete_mission(
                mission, actor=actor, expected=expected, expected_impact=expected_impact
            )
        else:
            await self._expect_status(command, draft, mission, expected)
            event = await self.execute(command, draft)
        return MissionChange(event=event)

    async def _check_draft(self, command: str, draft: EventDraft) -> None:
        """Reject now what the reducer would reject when the event is written, so that an
        approval card is never created for a transition that cannot happen."""
        try:
            check(self._kernel.state, draft)
        except InvalidEventError as exc:
            raise await self._rejected(command, draft, exc) from exc

    def _same_impact(self, seen: ExpectedImpact, plan: CompletionImpact) -> bool:
        """Whether the impact the caller saw is the impact now. Pending requests to complete the
        mission are left out on both sides: they are the question being asked, not work that
        the user could be surprised to see closed."""
        approvals = self._kernel.state.approvals

        def work(ids: Iterable[ApprovalId]) -> list[ApprovalId]:
            return sorted(a for a in ids if not _asks_to_complete(approvals.get(a)))

        return sorted(seen.withdrawn_tasks) == sorted(plan.withdrawn) and work(
            seen.closed_approvals
        ) == work(plan.closed_approvals)

    async def _check_impact(
        self,
        command: str,
        draft: EventDraft,
        mission: MissionId,
        plan: CompletionImpact,
        seen: ExpectedImpact,
    ) -> None:
        """Reject when completing the mission would affect other work orders or approvals than
        the caller saw."""
        if self._same_impact(seen, plan):
            return
        raise await self._rejected(
            command,
            draft,
            InvalidEventError(
                RejectCode.STALE_STATE,
                f"completing {mission} would now {describe_impact(self._kernel.state, plan)}, "
                "which is not what you were shown",
                "Look at the fresh completion preview, confirm it again, then retry",
            ),
        )

    async def complete_branch(self, mission: MissionId, branch: BranchId, *, actor: Actor) -> Event:
        require_mission(self._kernel.state, mission)
        draft = typed_draft(BranchCompleted(), actor=actor, mission=mission, branch=branch)
        return await self.execute("missions.branches.complete", draft)

    async def reopen_branch(self, mission: MissionId, branch: BranchId, *, actor: Actor) -> Event:
        require_mission(self._kernel.state, mission)
        draft = typed_draft(BranchReopened(), actor=actor, mission=mission, branch=branch)
        return await self.execute("missions.branches.reopen", draft)

    # ------------------------------------------------------------------ tasks

    async def submit_task(self, submission: TaskSubmission, *, actor: Actor) -> Event:
        """Submit a work order. A missing ``id`` is the next global task number, a missing
        ``branch`` the mission's default branch (T-047); both are settled here, before the
        event is written, so ``task.submitted`` always carries a complete spec. A pin to a
        cautious model without the user's confirmation is refused here (T-076)."""
        if self._configs is not None and self._models is not None:
            routing = resolve_submission(submission.routing, self._configs, self._models)
            if isinstance(routing, str):
                raise await self.refuse(
                    "tasks.submit",
                    actor,
                    submission.mission,
                    routing,
                    "Fix routing.pin_model / routing.effort as the reason says; a cautious "
                    "model only when the user asked for it by name",
                    code=RejectCode.INVALID_PAYLOAD,
                )
            submission = submission.model_copy(update={"routing": routing})

        def build(state: KernelState) -> EventDraft:
            spec = settle_submission(state, submission)
            return typed_draft(
                TaskSubmitted(spec=spec), actor=actor, mission=spec.mission, branch=spec.branch
            )

        if submission.id is None:
            return await self._allocated("tasks.submit", build)
        return await self.execute("tasks.submit", build(self._kernel.state))

    async def cancel_task(self, task: TaskId, reason: str, *, actor: Actor) -> Event:
        state = self._kernel.state
        require_task(state, task)
        record = state.tasks[task]
        draft = typed_draft(
            TaskCancelled(task=task, reason=reason),
            actor=actor,
            mission=record.spec.mission,
            branch=record.spec.branch,
        )
        return await self.execute("tasks.cancel", draft)

    async def retry_task(
        self,
        task: TaskId,
        reason: str,
        *,
        actor: Actor,
        escalate: bool = False,
        max_tier: Tier | None = None,
    ) -> tuple[Event, str, bool]:
        """Put an interrupted or failed task back in the queue; ``reason`` reaches its executor.

        The next attempt keeps its tier unless ``escalate`` asks for one rung up (T-072);
        ``max_tier`` raises the cap that would stop it. Returns the event, the model the next
        attempt is expected to use (and why, or why not higher) and whether it runs higher."""
        state = self._kernel.state
        require_task(state, task)
        record = state.tasks[task]
        draft = typed_draft(
            TaskReady(
                task=task, reason=reason, retry=RetryBy.USER, escalate=escalate, max_tier=max_tier
            ),
            actor=actor,
            mission=record.spec.mission,
            branch=record.spec.branch,
        )
        if (
            record.status is TaskStatus.INTERRUPTED
            and record.interrupt_reason is InterruptReason.REPO_NOT_READY
        ):
            project = self._kernel.paths.events.parent.parent
            repo_status = await asyncio.to_thread(check_repo_ready, project)
            if repo_status is not RepoStatus.READY:
                raise await self._rejected(
                    "tasks.retry",
                    draft,
                    InvalidEventError(
                        RejectCode.CONFLICT,
                        repo_not_ready_detail(repo_status),
                        "请先让总指挥发起 repo_init_request 审批, "
                        "或自己在项目目录完成一次 Git 提交后再重试.",
                    ),
                )
        event = await self.execute("tasks.retry", draft)
        if self._configs is None:
            return event, "", False
        expected, escalated = describe_next_route(
            self._kernel.state.tasks[task], self._configs, asked_to_escalate=escalate
        )
        return event, expected, escalated

    async def integrate_task(self, task: TaskId, *, actor: Actor) -> Event:
        """Ask for a verified task's branch to be merged into the integration branch."""
        state = self._kernel.state
        require_task(state, task)
        record = state.tasks[task]
        draft = typed_draft(
            IntegrationRequested(task=task),
            actor=actor,
            mission=record.spec.mission,
            branch=record.spec.branch,
        )
        return await self.execute("integrations.request", draft)

    async def review_task(
        self, task: TaskId, *, actor: Actor, vendor: Vendor | None = None
    ) -> Event:
        """Ask for an advisory review of a verified task (REV-02). Its conclusion goes to the
        commander and never changes the task; ``vendor`` picks who reviews."""
        state = self._kernel.state
        require_task(state, task)
        record = state.tasks[task]
        draft = typed_draft(
            ReviewRequested(task=task, vendor=vendor),
            actor=actor,
            mission=record.spec.mission,
            branch=record.spec.branch,
        )
        return await self.execute("tasks.review", draft)

    # ------------------------------------------------------------------ seats (AUT-01..03)

    async def claim_seat(
        self, mission: MissionId, *, actor: Actor, entry: str | None = None
    ) -> SeatIssued:
        """Take the command seat, or get a new token if the caller already holds it.

        ``entry`` names where the session lives when it is not its harness's native entry (a
        hosted chat brain: ``chat``), which is how the chat knows the commander is in it."""
        state = self._kernel.state
        require_mission(state, mission)
        if not isinstance(actor, BrainActor):
            raise await self.refuse(
                "seat.claim",
                actor,
                mission,
                "only a brain session can claim the command seat",
                "Claim the seat from the session that will command (through orchestra mcp)",
            )
        holder = session_identity(actor.vendor, actor.session, entry)
        held = state.missions[mission].seat
        other = (
            seat_conflict(state, mission, holder)
            if state.missions[mission].status is MissionStatus.ACTIVE
            and not (held is not None and same_session(actor, held.holder))
            else None
        )
        if other is not None:
            raise await self.refuse(
                "seat.claim", actor, mission, *conversation_busy(other), code=RejectCode.CONFLICT
            )
        if held is not None and not same_session(actor, held.holder):
            from_thread = hosted_brain_thread(state, held.holder)
            to_thread = hosted_brain_thread(state, holder)
            if from_thread is not None and to_thread is not None and from_thread != to_thread:
                return await self._request_seat_transfer_approval(
                    state,
                    mission,
                    actor=actor,
                    from_holder=held.holder,
                    to_holder=holder,
                    from_thread=from_thread,
                    to_thread=to_thread,
                )
        token = new_seat_token()
        draft = typed_draft(
            SeatClaimed(holder=holder, token_sha256=hash_token(token)),
            actor=actor,
            mission=mission,
        )
        return SeatIssued(await self.execute("seat.claim", draft), token)

    async def _request_seat_transfer_approval(
        self,
        state: KernelState,
        mission: MissionId,
        *,
        actor: BrainActor,
        from_holder: SessionIdentity,
        to_holder: SessionIdentity,
        from_thread: str,
        to_thread: str,
    ) -> SeatIssued:
        busy = [
            (tid, t)
            for tid, t in state.tasks.items()
            if t.spec.mission == mission
            and (
                t.status in NON_TERMINAL
                or (
                    t.status is TaskStatus.VERIFIED and t.integration is IntegrationStatus.REQUESTED
                )
            )
        ]
        if busy:
            listed = ", ".join(f"{tid} ({t.status.value})" for tid, t in busy)
            raise await self.refuse(
                "seat.claim",
                actor,
                mission,
                f"任务 {mission} 还有未结束工单: {listed}",
                "请等这些工单结束或取消后再申请转移指挥权.",
            )
        from_title = state.chat.thread(from_thread).title
        to_title = state.chat.thread(to_thread).title
        proposal = SeatTransferProposal(
            mission=mission,
            from_thread=from_thread,
            to_thread=to_thread,
            from_thread_title=from_title,
            to_thread_title=to_title,
            from_holder=from_holder,
            to_holder=to_holder,
        )
        question = (
            f"将任务 {mission} 的指挥权从「{from_title}」({from_holder.harness.value}) "
            f"转移到「{to_title}」({to_holder.harness.value})"
        )
        event, approval = await self._ask_user(
            "approvals.request",
            ApprovalKind.SEAT_TRANSFER,
            question,
            lambda approval, _state: typed_draft(
                ApprovalRequested(
                    approval=approval,
                    kind=ApprovalKind.SEAT_TRANSFER,
                    question=question,
                    seat_transfer=proposal,
                ),
                actor=actor,
                mission=mission,
            ),
            actor=actor,
        )
        return SeatIssued(
            event=event, token="", pending_approval=approval, deferred=approval is None
        )

    async def release_seat(self, mission: MissionId, reason: str, *, actor: Actor) -> Event:
        require_mission(self._kernel.state, mission)
        draft = typed_draft(SeatReleased(reason=reason), actor=actor, mission=mission)
        return await self.execute("seat.release", draft)

    async def transfer_seat(
        self,
        mission: MissionId,
        body: SeatTransferBody,
        *,
        actor: Actor,
        approval: ApprovalId | None = None,
        seat_entry: str | None = None,
    ) -> Event:
        """Hand the seat to ``body.to``. The new holder gets a token only by claiming; until
        then nobody knows one (the token stored here is random and thrown away).

        ``body.to`` omitted means the calling brain session itself. A hosted brain that names
        its own session is registered under its ``chat`` identity whatever entry it wrote
        (``seat_entry``, T-080)."""
        state = self._kernel.state
        require_mission(state, mission)
        target = body.to
        if (
            isinstance(actor, BrainActor)
            and not is_unidentified(actor)
            and (
                target is None
                or (
                    seat_entry == CHAT_BRAIN_ENTRY
                    and target.harness is actor.vendor
                    and target.session_key == actor.session
                )
            )
        ):
            target = session_identity(actor.vendor, actor.session, seat_entry)
        if target is None:
            raise await self.refuse(
                "seat.transfer",
                actor,
                mission,
                "no session to give the seat to",
                "Name the receiving session in 'to'; only a brain session whose id Orchestra "
                "knows can leave 'to' out to take the seat itself",
            )
        if state.missions[mission].status is MissionStatus.ACTIVE:
            other = seat_conflict(state, mission, target)
            if other is not None:
                raise await self.refuse(
                    "seat.transfer",
                    actor,
                    mission,
                    *conversation_busy(other),
                    code=RejectCode.CONFLICT,
                )
        draft = typed_draft(
            SeatTransferred(
                to=target,
                token_sha256=hash_token(new_seat_token()),
                consent=body.consent,
                approval=approval,
            ),
            actor=actor,
            mission=mission,
        )
        return await self.execute("seat.transfer", draft)

    # ------------------------------------------------------------------ branches (AUT-04..06)

    async def hand_over_branch(
        self, mission: MissionId, branch: BranchId, body: HandoverBody, *, actor: Actor
    ) -> Event:
        require_mission(self._kernel.state, mission)
        draft = typed_draft(
            BranchHandedOver(to=body.to, user_quote=body.user_quote),
            actor=actor,
            mission=mission,
            branch=branch,
        )
        return await self.execute("branches.handover", draft)

    async def relay(self, mission: MissionId, body: RelayBody, *, actor: Actor) -> Event:
        """Pass the user's words, unchanged, to whoever owns the branch (AUT-06)."""
        require_mission(self._kernel.state, mission)
        draft = typed_draft(
            RelayForwarded(text=body.text, source_entry=body.source_entry),
            actor=actor,
            mission=mission,
            branch=body.branch,
        )
        return await self.execute("relay", draft)

    # ------------------------------------------------------------------ answers, steering

    async def answer_task(self, task: TaskId, answer: str, *, actor: Actor) -> Event:
        state = self._kernel.state
        require_task(state, task)
        record = state.tasks[task]
        draft = typed_draft(
            TaskAnswered(task=task, answer=answer),
            actor=actor,
            mission=record.spec.mission,
            branch=record.spec.branch,
        )
        return await self.execute("tasks.answer", draft)

    async def steer_task(self, task: TaskId, text: str, *, actor: Actor) -> Event:
        """Add a note to the running turn if the driver can take it, else queue it (INT-05)."""
        state = self._kernel.state
        require_task(state, task)
        record = state.tasks[task]
        live = record.status in {TaskStatus.ACCEPTED, TaskStatus.RUNNING} and self._can_steer(task)
        draft = typed_draft(
            TaskSteered(task=task, text=text, queued=not live),
            actor=actor,
            mission=record.spec.mission,
            branch=record.spec.branch,
        )
        return await self.execute("tasks.steer", draft)

    # ------------------------------------------------------------------ decisions (DEC-01)

    async def _allocated(self, command: str, build: Callable[[KernelState], EventDraft]) -> Event:
        """Write a draft that carries a new id. The id is chosen from the state at the moment of
        writing; if the scheduler took it first, choose again."""
        for attempt in range(3):
            draft = build(self._kernel.state)
            if is_unidentified(draft.actor):
                return await self.execute(command, draft)
            if attempt < 2:
                try:
                    return await self._kernel.emit(draft)
                except InvalidEventError as exc:
                    if exc.code is not RejectCode.DUPLICATE:
                        raise await self._rejected(command, draft, exc) from exc
                    continue
            return await self.execute(command, draft)
        raise AssertionError("unreachable")  # pragma: no cover

    async def _ask_user(
        self,
        command: str,
        kind: ApprovalKind,
        question: str,
        make: Callable[[ApprovalId, KernelState], EventDraft],
        *,
        actor: Actor,
        task: TaskId | None = None,
    ) -> tuple[Event, ApprovalId | None]:
        """The one place an approval card is created (T-059). ``make`` builds the
        ``approval.requested`` draft for the id chosen. While an unattended run is active, a
        request outside its plan (no work order, or one the plan does not list) makes no card:
        ``unattended.deferred`` is written instead and the approval id is ``None``. The night
        plan itself (``plan_unattended``) does not come through here, so it is never put off.
        A request the user makes (``UserActor``) still gets its card: the user is there to answer.
        """
        run = self._kernel.state.unattended
        if (
            run is not None
            and run.status is UnattendedStatus.ACTIVE
            and not isinstance(actor, UserActor)
            and (task is None or task not in run.tickets)
        ):
            put_off = typed_draft(
                UnattendedDeferred(
                    approval=run.approval,
                    kind="unplanned_approval",
                    at=self._kernel.clock.now(),
                    task=task,
                    subject=kind.value,
                    reason=question,
                ),
                actor=KernelActor(),
            )
            return await self.execute(command, put_off), None
        chosen: list[ApprovalId] = []

        def build(state: KernelState) -> EventDraft:
            approval = next_approval_id(state)
            chosen[:] = [approval]
            return make(approval, state)

        return await self._allocated(command, build), chosen[0]

    async def record_decision(
        self, mission: MissionId, draft: DecisionDraft, *, actor: Actor
    ) -> tuple[Event, DecisionRef]:
        require_mission(self._kernel.state, mission)
        chosen: list[DecisionRef] = []

        def build(state: KernelState) -> EventDraft:
            number = max((int(key.split("-", 1)[1]) for key in state.decisions), default=0) + 1
            record = _record_from(draft, f"D-{number:04d}", 1, mission, None)
            chosen[:] = [record.ref]
            return typed_draft(DecisionRecorded(record=record), actor=actor, mission=mission)

        event = await self._allocated("decisions.record", build)
        return event, chosen[0]

    async def supersede_decision(
        self, decision: DecisionId, body: SupersedeBody, *, actor: Actor
    ) -> tuple[Event, DecisionRef]:
        """Record the next version of ``decision`` and cascade to its tasks (INT-02)."""
        state = self._kernel.state
        found = state.decisions.get(decision)
        if found is None:
            raise NotFoundError(
                f"decision {decision} does not exist",
                "Check the decision id; the decisions are rendered in missions/<M>/decisions/",
            )
        latest = found.versions[-1]
        old = latest.record.ref
        record = _record_from(body.draft, decision, old.version + 1, latest.record.mission, old)
        draft = typed_draft(
            DecisionSuperseded(record=record, dispositions=body.dispositions),
            actor=actor,
            mission=record.mission,
        )
        return await self.execute("decisions.supersede", draft), record.ref

    # ------------------------------------------------------------------ approvals (DEC-03..07)

    async def request_approval(
        self, mission: MissionId, body: ApprovalBody, *, actor: Actor
    ) -> tuple[Event, ApprovalId | None]:
        """Ask the user. During an active unattended run a request outside the approved plan is
        put off until morning instead (T-055): the event written is ``unattended.deferred`` and
        there is no approval id."""
        require_mission(self._kernel.state, mission)
        if body.task is not None:
            require_task(self._kernel.state, body.task)
        await self._check_merge_target(mission, body, actor)
        digest = None
        await self._check_requirements_text(mission, body, actor)
        if body.kind is ApprovalKind.REQUIREMENTS_REVIEW:
            root = self._kernel.paths.events.parent
            if body.requirements is not None:
                digest = await write_requirements(root, mission, body.requirements)
            else:
                digest = await requirements_digest(root, mission)
        return await self._ask_user(
            "approvals.request",
            body.kind,
            body.question,
            lambda approval, state: typed_draft(
                ApprovalRequested(
                    approval=approval,
                    kind=body.kind,
                    question=body.question,
                    task=body.task,
                    requirements_sha256=digest,
                    merge_mission=body.merge_mission,
                ),
                actor=actor,
                mission=mission,
                branch=state.tasks[body.task].spec.branch if body.task else None,
            ),
            actor=actor,
            task=body.task,
        )

    def _with_commander(self, spec: MissionSpec, proposer: Actor | None) -> MissionSpec:
        """The mission as the record of what commands it (T-069): the proposing brain with the
        model it actually runs on, not the default the proposal never carried."""
        commander = None if proposer is None else actual_commander(self._kernel.state, proposer)
        return spec if commander is None else spec.model_copy(update={"commander": commander})

    async def _check_requirements_text(
        self, mission: MissionId, body: ApprovalBody, actor: Actor
    ) -> None:
        """The requirements text (T-070) goes with a ``requirements_review`` approval, from the
        session that holds the mission's seat, and is not blank. The kernel is what writes the
        file: a hosted brain has no write access to ``.orchestra/``."""
        if body.requirements is None:
            return
        seat = self._kernel.state.missions[mission].seat
        problem: tuple[str, str] | None = None
        if body.kind is not ApprovalKind.REQUIREMENTS_REVIEW:
            problem = (
                "requirements goes with a requirements_review approval only",
                "Leave requirements out, or ask with kind requirements_review",
            )
        elif not (
            isinstance(actor, BrainActor) and seat is not None and same_session(actor, seat.holder)
        ):
            problem = (
                f"only the session that commands {mission} may write its requirements",
                "Claim the command seat first (seat_claim), then ask again",
            )
        elif not body.requirements.strip():
            problem = (
                "the requirements text is empty",
                "Send the full text of requirements.md as requirements",
            )
        if problem is not None:
            raise await self.refuse(
                "approvals.request",
                actor,
                mission,
                *problem,
                code=RejectCode.REQUIREMENTS_REVIEW
                if body.kind is ApprovalKind.REQUIREMENTS_REVIEW
                else RejectCode.INVALID_PAYLOAD,
            )

    async def _check_merge_target(
        self, mission: MissionId, body: ApprovalBody, actor: Actor
    ) -> None:
        """A ``merge_main`` approval names the mission whose integration branch it would merge
        (T-069); no other kind does. Logs written before T-069 hold ones that name none."""
        if body.kind is ApprovalKind.MERGE_MAIN and body.merge_mission is None:
            raise await self.refuse(
                "approvals.request",
                actor,
                mission,
                "a merge_main approval must name the mission whose integration branch is merged "
                "into the mainline",
                "Ask again with merge_mission set (for example the mission id of the work to "
                "carry over), and put its name in the question",
                code=RejectCode.INVALID_PAYLOAD,
            )
        if body.kind is not ApprovalKind.MERGE_MAIN and body.merge_mission is not None:
            raise await self.refuse(
                "approvals.request",
                actor,
                mission,
                "merge_mission goes with a merge_main approval only",
                "Leave merge_mission out, or ask with kind merge_main",
                code=RejectCode.INVALID_PAYLOAD,
            )
        if body.merge_mission is not None:
            require_mission(self._kernel.state, body.merge_mission)

    async def merge_main(self, approval: ApprovalId, *, actor: Actor) -> MainlineOutcome:
        """Merge the integration branch an approved ``merge_main`` approval names into the
        project's mainline (T-069, UC-08). The approval allows this once.

        Order (ADR-04): ``mainline.merge_requested`` first, which the reducer only accepts for an
        approved, unused approval and a commander; then the merge in the project directory; then
        ``mainline.merged``, or ``mainline.merge_failed`` when the checkout could not take it
        (uncommitted work, a conflict): the checkout is left as it was and the approval stays
        usable.
        """
        found = self._kernel.state.approvals.get(approval)
        if found is None:
            raise NotFoundError(
                f"approval {approval} does not exist",
                "Check the approval id; GET /api/v1/status lists the approvals",
            )
        mission = found.merge_mission
        if mission is None or found.kind is not ApprovalKind.MERGE_MAIN:
            raise await self.refuse(
                "mainline.merge",
                actor,
                found.mission,
                f"approval {approval} is not a merge_main approval that names a mission",
                "Ask the user again with approval_request kind merge_main and merge_mission",
                code=RejectCode.INVALID_PAYLOAD,
            )
        project = self._kernel.paths.events.parent.parent
        async with self._mainline_lock:
            asked = await self.execute(
                "mainline.merge",
                typed_draft(
                    MainlineMergeRequested(approval=approval, mission=mission),
                    actor=actor,
                    mission=found.mission,
                ),
            )
            try:
                result = await asyncio.to_thread(merge_mainline, project, mission)
            except MainlineRefusedError as exc:
                raise await self._mainline_failed(
                    asked, approval, mission, exc.reason, exc.hint
                ) from exc
            except GitOpsError as exc:
                raise await self._mainline_failed(
                    asked,
                    approval,
                    mission,
                    str(exc),
                    "Look at the project's Git state (git status), fix what Git reports, then "
                    "merge again with the same approval",
                ) from exc
            if result.commit is None:
                raise await self._mainline_failed(
                    asked,
                    approval,
                    mission,
                    result.reason,
                    f"{result.mainline} is as it was. "
                    + (
                        f"Merge {result.branch} into it by hand and resolve the conflicts "
                        "(git merge), or have a work order bring the integration branch up to date"
                        if result.conflicts
                        else "Fix what Git reports, then merge again with the same approval"
                    ),
                    files=result.conflicts,
                )
            event = await self.execute(
                "mainline.merged",
                typed_draft(
                    MainlineMerged(
                        approval=approval,
                        mission=mission,
                        branch=result.branch,
                        mainline=result.mainline,
                        commit=result.commit,
                        fast_forward=result.fast_forward,
                        already_merged=result.already_merged,
                        skills_committed=result.skills_committed,
                    ),
                    actor=KernelActor(),
                    mission=found.mission,
                    causation=asked.id,
                ),
            )
        return MainlineOutcome(event=event, merge=result)

    async def _mainline_failed(
        self,
        asked: Event,
        approval: ApprovalId,
        mission: MissionId,
        reason: str,
        hint: str,
        *,
        files: tuple[str, ...] = (),
    ) -> MainlineMergeError:
        event = await self.execute(
            "mainline.merge_failed",
            typed_draft(
                MainlineMergeFailed(
                    approval=approval,
                    mission=mission,
                    reason=f"{reason}. {hint}",
                    files=files,
                ),
                actor=KernelActor(),
                mission=asked.mission,
                causation=asked.id,
            ),
        )
        return MainlineMergeError(reason, hint, event)

    async def propose_mission(
        self, spec: MissionProposalSpec, *, actor: Actor, seat_entry: str | None = None
    ) -> MissionProposalOutcome:
        """Propose a new mission. In ``auto`` mode with no budget warnings, creates and activates
        it directly and grants the seat to the proposer, unless the proposer's conversation
        already commands another mission: then the mission has no commander and the outcome says
        how to take it over. Otherwise requests user approval (PRJ-02a, T-049)."""
        state = self._kernel.state
        warnings = budget_warnings_for(state, spec.budget)
        if state.autonomy is AutonomyLevel.AUTO and not warnings:
            mission_id = next_mission_id(state)
            mission_spec = self._with_commander(spec.to_spec(mission_id), actor)
            holder: SessionIdentity | None = None
            if isinstance(actor, BrainActor) and not is_unidentified(actor):
                holder = session_identity(actor.vendor, actor.session, seat_entry)
            created = await self.create_mission(
                mission_spec, actor=actor, proposer=holder, active=True
            )
            await self.create_branch(
                mission_id, BranchBody(id="B-01", title="默认分支"), actor=actor
            )
            seat_held = False
            seat_token: str | None = None
            note: str | None = None
            if isinstance(actor, BrainActor) and holder is not None:
                if seat_conflict(self._kernel.state, mission_id, holder) is None:
                    issued = await self.claim_seat(mission_id, actor=actor, entry=seat_entry)
                    seat_held = issued.pending_approval is None
                    seat_token = issued.token
                else:
                    note = no_commander_note(mission_id)
            return MissionProposalOutcome(
                event=created,
                mission=mission_id,
                activated=True,
                seat_held=seat_held,
                seat_token=seat_token,
                note=note,
            )

        def make(approval: ApprovalId, current: KernelState) -> EventDraft:
            return typed_draft(
                ApprovalRequested(
                    approval=approval,
                    kind=ApprovalKind.MISSION_PROPOSAL,
                    question=f"提议创建任务「{spec.title}」({spec.mode.value} 模式)",
                    proposed_mission=spec,
                    budget_warnings=budget_warnings_for(current, spec.budget),
                ),
                actor=actor,
                mission=None,
            )

        event, approval = await self._ask_user(
            "approvals.propose_mission",
            ApprovalKind.MISSION_PROPOSAL,
            f"提议创建任务「{spec.title}」({spec.mode.value} 模式)",
            make,
            actor=actor,
        )
        return MissionProposalOutcome(event=event, approval=approval, deferred=approval is None)

    async def request_repo_init(
        self, mission: MissionId, *, commit_message: str | None = None, actor: Actor
    ) -> tuple[Event, ApprovalId | None]:
        """Request user approval to initialize Git (if needed) and create the first commit; an
        active unattended run puts it off until morning instead (``None``, T-059)."""
        state = self._kernel.state
        require_mission(state, mission)
        project = self._kernel.paths.events.parent.parent
        try:
            plan = await asyncio.to_thread(plan_repo_init, project, commit_message=commit_message)
        except GitOpsError as exc:
            draft = typed_draft(
                ApprovalRequested(
                    approval="A-0000",
                    kind=ApprovalKind.REPO_INIT,
                    question="初始化仓库",
                ),
                actor=actor,
                mission=mission,
            )
            raise await self._rejected(
                "approvals.repo_init",
                draft,
                InvalidEventError(
                    RejectCode.CONFLICT,
                    str(exc),
                    "仓库已就绪时无需再发起初始化仓库审批, 直接重试或派发工单即可.",
                ),
            ) from exc

        action = "执行 git init 并提交" if plan.will_init else "创建首次 Git 提交"
        question = (
            f"批准初始化仓库: {action}, 共 {plan.total_files} 个文件, "
            f"提交说明 '{plan.commit_message}'"
        )
        return await self._ask_user(
            "approvals.repo_init",
            ApprovalKind.REPO_INIT,
            question,
            lambda approval, _state: typed_draft(
                ApprovalRequested(
                    approval=approval,
                    kind=ApprovalKind.REPO_INIT,
                    question=question,
                    repo_init=plan,
                ),
                actor=actor,
                mission=mission,
            ),
            actor=actor,
        )

    async def _seat_requester(
        self,
        found: ApprovalState,
        mission: MissionId,
        approval: ApprovalId,
        consent: UserConsent,
        actor: Actor,
    ) -> None:
        """A reopened or activated mission that has no commander goes to the brain that asked
        for it, as a mission proposal's goes to its proposer (T-075). The transfer is the
        grant that wakes the brain (``is_grant``) and tells it that it commands now."""
        state = self._kernel.state
        proposer = found.proposer
        if (
            proposer is None
            or state.missions[mission].status is not MissionStatus.ACTIVE
            or state.missions[mission].seat is not None
        ):
            return
        hosted = is_hosted_brain(state, proposer.vendor, proposer.session)
        holder = session_identity(
            proposer.vendor, proposer.session, CHAT_BRAIN_ENTRY if hosted else None
        )
        if seat_conflict(state, mission, holder) is not None:
            return
        await self.transfer_seat(
            mission, SeatTransferBody(to=holder, consent=consent), actor=actor, approval=approval
        )

    async def _apply_mission_lifecycle(
        self,
        mission: MissionId,
        action: str,
        expected_impact: ExpectedImpact | None,
        *,
        actor: Actor,
    ) -> None:
        if action == "activate":
            await self.activate_mission(mission, actor=actor)
        elif action == "complete":
            await self.complete_mission(mission, actor=actor, expected_impact=expected_impact)
        elif action == "reopen":
            await self.reopen_mission(mission, actor=actor)

    async def _vet_resolution(
        self, found: ApprovalState, approval: ApprovalId, body: ApprovalResolveBody, actor: Actor
    ) -> None:
        """Refuse what must not be resolved this way, before the resolution is written."""
        if found.kind is ApprovalKind.TOOL_PERMISSION and not isinstance(actor, UserActor):
            raise await self.refuse(
                "approvals.resolve",
                actor,
                found.mission,
                f"{approval} asks whether a chat brain may use a tool; only the user decides "
                "that, and no model, brain or session may answer it for them",
                "Leave it: the user decides it themselves (it is not yours to ask about or to "
                "record). Carry on with other work and mention it in your final report",
                code=RejectCode.NOT_AUTHORIZED,
            )
        if body.resolution_mode in ("pause_and_activate", "draft"):
            raise await self.refuse(
                "approvals.resolve",
                actor,
                found.mission,
                f"resolution_mode '{body.resolution_mode}' no longer exists: missions are never "
                "drafts and are never paused to make room for another one",
                "Approve without resolution_mode (or 'activate'); the mission starts right away "
                "next to the missions that are active",
                code=RejectCode.INVALID_PAYLOAD,
            )
        await self._vet_words(found, approval, body, actor)
        transfer = found.seat_transfer
        if found.kind is ApprovalKind.SEAT_TRANSFER and body.approved and transfer is not None:
            other = seat_conflict(self._kernel.state, transfer.mission, transfer.to_holder)
            if other is not None:
                raise await self.refuse(
                    "approvals.resolve",
                    actor,
                    found.mission,
                    *conversation_busy(other),
                    code=RejectCode.CONFLICT,
                )
        lifecycle = found.mission_lifecycle
        if (
            found.kind is not ApprovalKind.MISSION_LIFECYCLE
            or not body.approved
            or lifecycle is None
            or found.mission is None
        ):
            return
        if lifecycle.action == "pause":
            raise await self.refuse(
                "approvals.resolve",
                actor,
                found.mission,
                "pausing a mission is no longer possible (T-049)",
                f"Reject {approval}; to stop work, tell the commander, which stops dispatching "
                "or withdraws the queued work orders",
                code=RejectCode.ILLEGAL_TRANSITION,
            )
        if lifecycle.action != "complete":
            return
        state = self._kernel.state
        draft = typed_draft(MissionCompleted(), actor=actor, mission=found.mission)
        await self._check_draft("approvals.resolve", draft)
        seen = lifecycle.expected_impact
        if seen is not None:
            # The card showed this impact: if it has changed, the user has not seen what they
            # would approve, so the approval is refused and the card stays for them to reject.
            plan = mission_completion_impact(state, found.mission)
            if not self._same_impact(seen, plan):
                raise await self._rejected(
                    "approvals.resolve",
                    draft,
                    InvalidEventError(
                        RejectCode.STALE_STATE,
                        f"approval {approval} was asked with another impact: completing "
                        f"{found.mission} would now {describe_impact(state, plan)}",
                        f"Reject {approval}; the commander can ask again with the new impact",
                    ),
                )

    async def _vet_words(
        self, found: ApprovalState, approval: ApprovalId, body: ApprovalResolveBody, actor: Actor
    ) -> None:
        """Refuse a resolution whose parts do not fit (T-064): changes to the plan only go with
        approving a night plan, and the words a hosted brain records as the user's must be the
        user's own, found among their latest messages in that brain's conversation."""
        changes = (body.ends_in_minutes, body.ends_at, body.budget_pct)
        if any(change is not None for change in changes) and not (
            found.kind is ApprovalKind.NIGHT_PLAN and body.approved
        ):
            raise await self.refuse(
                "approvals.resolve",
                actor,
                found.mission,
                f"approval {approval} cannot take a new end time or budget: those change a "
                "night plan together with its approval",
                "Leave ends_in_minutes, ends_at and budget_pct out",
                code=RejectCode.INVALID_PAYLOAD,
            )
        if not (isinstance(actor, BrainActor) and body.consent.channel in SPOKEN_CHANNELS):
            return
        state = self._kernel.state
        thread = actor_thread(state, actor)
        if thread is None:
            return  # a native session: its hook records the user's words as evidence
        texts = await asyncio.to_thread(lambda: recent_user_texts(self._kernel.events(), thread))
        if not answer_is_users(body.consent.answer or "", texts):
            raise await self.refuse(
                "approvals.resolve",
                actor,
                found.mission,
                f"the answer recorded for approval {approval} is not among the user's latest "
                "messages in this conversation",
                "Record the user's whole message exactly as they wrote it, not a part of "
                "it; if the user has not answered yet, ask them first",
                code=RejectCode.NOT_AUTHORIZED,
            )

    async def resolve_approval(
        self, approval: ApprovalId, body: ApprovalResolveBody, *, actor: Actor
    ) -> Event:
        state = self._kernel.state
        found = state.approvals.get(approval)
        if found is None:
            raise NotFoundError(
                f"approval {approval} does not exist",
                "Check the approval id; GET /api/v1/status lists the pending approvals",
            )
        await self._vet_resolution(found, approval, body, actor)
        body = self._named_channel(body, actor)
        utterance_seq = None
        if isinstance(actor, BrainActor) and body.consent.channel is ConsentChannel.NATIVE:
            utterance_seq = await asyncio.to_thread(
                self._latest_utterance_seq, found.mission, actor, state.seq
            )
        plan_time = found.kind is ApprovalKind.NIGHT_PLAN and body.approved
        draft = typed_draft(
            ApprovalResolved(
                approval=approval,
                approved=body.approved,
                consent=body.consent,
                utterance_seq=utterance_seq,
                resolution_mode=body.resolution_mode,
                selected=body.selected,
                at=self._kernel.clock.now() if plan_time else None,
                ends_in_minutes=body.ends_in_minutes,
                ends_at=body.ends_at,
                budget_pct=body.budget_pct,
            ),
            actor=actor,
            mission=found.mission,
            branch=state.tasks[found.task].spec.branch if found.task else None,
        )
        event = await self.execute("approvals.resolve", draft)
        if found.kind is ApprovalKind.SEAT_TRANSFER and body.approved:
            assert found.seat_transfer is not None  # noqa: S101 - validated at request
            await self.transfer_seat(
                found.seat_transfer.mission,
                SeatTransferBody(to=found.seat_transfer.to_holder, consent=body.consent),
                actor=actor,
            )
        elif found.kind is ApprovalKind.MISSION_PROPOSAL and body.approved:
            assert found.proposed_mission is not None  # noqa: S101 - validated at request
            mission_id = next_mission_id(self._kernel.state)
            spec = self._with_commander(found.proposed_mission.to_spec(mission_id), found.proposer)
            proposer = found.proposer
            holder: SessionIdentity | None = None
            if proposer is not None:
                hosted = is_hosted_brain(self._kernel.state, proposer.vendor, proposer.session)
                holder = session_identity(
                    proposer.vendor, proposer.session, CHAT_BRAIN_ENTRY if hosted else None
                )
            await self.create_mission(spec, actor=actor, proposer=holder, active=True)
            await self.create_branch(
                mission_id, BranchBody(id="B-01", title="默认分支"), actor=actor
            )
            if holder is not None and seat_conflict(self._kernel.state, mission_id, holder) is None:
                # The proposer commands what it proposed: no seat_claim needed (T-047). When its
                # conversation already commands another mission, the new one has no commander
                # and the proposer is told how to take it over (T-049).
                await self.transfer_seat(
                    mission_id,
                    SeatTransferBody(to=holder, consent=body.consent),
                    actor=actor,
                    approval=approval,
                )
        elif found.kind is ApprovalKind.NIGHT_BUDGET and body.approved:
            await self._apply_night_budget(found, approval, actor)
        elif found.kind is ApprovalKind.MISSION_LIFECYCLE and body.approved:
            assert found.mission_lifecycle is not None  # noqa: S101 - validated at request
            assert found.mission is not None  # noqa: S101 - validated at request
            await self._apply_mission_lifecycle(
                found.mission,
                found.mission_lifecycle.action,
                found.mission_lifecycle.expected_impact,
                actor=actor,
            )
            if found.mission_lifecycle.action in ("activate", "reopen"):
                await self._seat_requester(found, found.mission, approval, body.consent, actor)
        elif found.kind is ApprovalKind.REPO_INIT and body.approved:
            assert found.repo_init is not None  # noqa: S101 - validated at request
            project = self._kernel.paths.events.parent.parent
            await asyncio.to_thread(execute_repo_init, project, found.repo_init)
            waiting = [
                record
                for record in self._kernel.state.tasks.values()
                if record.status is TaskStatus.INTERRUPTED
                and record.interrupt_reason is InterruptReason.REPO_NOT_READY
            ]
            for record in waiting:
                ready_draft = typed_draft(
                    TaskReady(
                        task=record.spec.id,
                        reason="仓库已初始化并完成首次提交, 自动重新排队",
                        retry=None,
                    ),
                    actor=KernelActor(),
                    mission=record.spec.mission,
                    branch=record.spec.branch,
                )
                await self.execute("tasks.ready", ready_draft)
        return event

    def _named_channel(self, body: ApprovalResolveBody, actor: Actor) -> ApprovalResolveBody:
        """Say where the user's words were spoken (T-069): a hosted brain records them from its
        conversation (``chat``), a native session's brain from its own session (``native``)."""
        consent = body.consent
        if not (isinstance(actor, BrainActor) and consent.channel in SPOKEN_CHANNELS):
            return body
        hosted = actor_thread(self._kernel.state, actor) is not None
        channel = ConsentChannel.CHAT if hosted else ConsentChannel.NATIVE
        if consent.channel is channel:
            return body
        return body.model_copy(update={"consent": consent.model_copy(update={"channel": channel})})

    def _latest_utterance_seq(
        self, mission: MissionId | None, actor: BrainActor, through: int
    ) -> int | None:
        latest = None
        for event in self._kernel.events():
            if event.seq > through:
                break
            if (
                event.type is EventType.USER_UTTERANCE
                and (mission is None or event.mission in (mission, None))
                and event.payload.get("harness") == actor.vendor
                and event.payload.get("session_key") == actor.session
            ):
                latest = event.seq
        return latest

    async def propose(self, mission: MissionId, body: ProposalBody, *, actor: Actor) -> Event:
        require_mission(self._kernel.state, mission)
        return await self.execute(
            "proposals.make",
            typed_draft(
                ProposalMade(text=body.text, task=body.task, decision=body.decision),
                actor=actor,
                mission=mission,
            ),
        )

    async def record_utterance(self, body: UtteranceBody) -> Event | None:
        """Record what the user typed in a native session. ``None``: nothing was recorded,
        because the session is a chat brain the kernel hosts (T-082). Claude Code reads the
        project's settings, so the native hook runs in a hosted brain too, and every package the
        kernel sends it would otherwise be taken for the user's own words, which count as
        evidence for an approval."""
        state = self._kernel.state
        if is_hosted_brain(state, body.harness, body.session_key):
            return None
        mission = body.mission
        if mission is None:
            # The session's own mission when it commands one; else the only active mission.
            commanding = [
                m
                for m in state.active_missions
                if (seat := state.missions[m].seat) is not None
                and seat.holder.harness is body.harness
                and seat.holder.session_key == body.session_key
            ]
            mission = commanding[0] if len(commanding) == 1 else resolve_mission(state, None)
        if mission is not None:
            require_mission(self._kernel.state, mission)
        return await self.execute(
            "utterances.record",
            typed_draft(
                UserUtterance(harness=body.harness, session_key=body.session_key, text=body.text),
                actor=UserActor(entry=ENTRY_FOR_VENDOR[body.harness]),
                mission=mission,
            ),
        )

    async def update_mission(
        self, mission: MissionId, spec: MissionSpec, *, actor: Actor
    ) -> MissionChange:
        """Change the mission description. A change that touches the metrics is not applied:
        it becomes an approval that applies it once the user agrees (DEC-03)."""
        state = self._kernel.state
        require_mission(state, mission)
        red = mission_update_redline(state.missions[mission].spec, spec)
        if red is None:
            draft = typed_draft(MissionUpdated(spec=spec), actor=actor, mission=mission)
            return MissionChange(await self.execute("missions.update", draft))
        event, approval = await self._ask_user(
            "missions.update",
            red.kind,
            red.question,
            lambda approval, _state: typed_draft(
                ApprovalRequested(
                    approval=approval,
                    kind=red.kind,
                    question=red.question,
                    mission_update=spec,
                ),
                actor=actor,
                mission=mission,
            ),
            actor=actor,
        )
        return MissionChange(event, approval, deferred=approval is None)

    # ------------------------------------------------------------------ knowledge, plans

    async def write_knowledge(
        self, mission: MissionId, body: KnowledgeBody, *, actor: Actor
    ) -> Event:
        require_mission(self._kernel.state, mission)
        draft = typed_draft(
            KnowledgeWritten(
                title=body.title,
                body=body.body,
                author=describe_actor(actor),
                source_task=body.source_task,
                source_decision=body.source_decision,
            ),
            actor=actor,
            mission=mission,
        )
        return await self.execute("knowledge.write", draft)

    # ------------------------------------------------------------------ documents (T-071)

    def _docs_root(self) -> Path:
        return self._kernel.paths.events.parent

    async def list_docs(self, mission: MissionId) -> DocList:
        require_mission(self._kernel.state, mission)
        found = await mission_docs.list_docs(self._docs_root(), mission)
        return DocList(
            docs=tuple(DocInfoView(name=d.name, size=d.size, sha256=d.sha256) for d in found)
        )

    async def read_doc(self, mission: MissionId, name: str) -> DocView:
        require_mission(self._kernel.state, mission)
        text = await self._doc_call(lambda: mission_docs.read_doc(self._docs_root(), mission, name))
        if text is None:
            raise NotFoundError(
                f"mission {mission} has no document {name}",
                "List the documents first; write one with the same name to create it",
            )
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return DocView(name=name, text=text, sha256=digest)

    @staticmethod
    async def _doc_call[T](call: Callable[[], Awaitable[T]]) -> T:
        try:
            return await call()
        except mission_docs.DocError as exc:
            raise InvalidInputError(str(exc), "Fix the name or the text and retry") from exc

    async def write_doc(
        self, mission: MissionId, name: str, body: DocBody, *, actor: Actor
    ) -> tuple[Event, str, ApprovalId | None]:
        """Write a mission document through the kernel, with one ``mission.doc_written`` event
        (the text stays out of it). Only the session that commands the mission writes. The
        requirements file goes through its review instead: the write opens a new review and an
        earlier approval stops counting (PRJ-06). Returns the event, the digest of the stored
        bytes and the review's id (``requirements.md`` only)."""
        state = self._kernel.state
        require_mission(state, mission)
        try:
            mission_docs.check_name(name)
            data = mission_docs.encode(body.text)
        except mission_docs.DocError as exc:
            raise InvalidInputError(str(exc), "Fix the name or the text and retry") from exc
        if mission_docs.is_requirements(name):
            ask = ApprovalBody(
                kind=ApprovalKind.REQUIREMENTS_REVIEW,
                question=f"请审阅任务 {mission} 的需求文档 requirements.md",
                requirements=body.text,
            )
            event, approval = await self.request_approval(mission, ask, actor=actor)
            return event, hashlib.sha256(data).hexdigest(), approval
        try:
            authorize_command(
                mission, state.missions[mission], actor, what=f"write the document {name}"
            )
        except InvalidEventError as exc:
            raise await self.refuse(
                "docs.write", actor, mission, exc.reason, exc.hint, code=exc.code
            ) from exc
        digest = await self._doc_call(
            lambda: mission_docs.write_doc(self._docs_root(), mission, name, data)
        )
        draft = typed_draft(
            MissionDocWritten(name=name, sha256=digest, size=len(data)),
            actor=actor,
            mission=mission,
        )
        event = await self.execute("docs.write", draft)
        return event, digest, None

    async def deliver_task(self, task: TaskId, body: DeliverBody, *, actor: Actor) -> Event:
        """The commander says its own work on a self-run task is done (T-071); the kernel then
        commits the workspace and verifies it as it does an executor's delivery."""
        state = self._kernel.state
        require_task(state, task)
        record = state.tasks[task]
        draft = typed_draft(
            TaskDelivered(
                task=task,
                summary=body.summary,
                files_changed=body.files_changed,
                notes=body.notes,
                confidence=body.confidence,
            ),
            actor=actor,
            mission=record.spec.mission,
            branch=record.spec.branch,
        )
        return await self.execute("tasks.deliver", draft)

    async def update_plan(self, mission: MissionId, body: PlanBody, *, actor: Actor) -> Event:
        require_mission(self._kernel.state, mission)
        digest = hashlib.sha256(body.text.encode("utf-8")).hexdigest()
        draft = typed_draft(
            PlanUpdated(text=body.text, sha256=digest),
            actor=actor,
            mission=mission,
            branch=body.branch,
        )
        return await self.execute("plans.update", draft)

    async def change_scoreboard(
        self, mission: MissionId, body: ScoreboardBody, *, actor: Actor
    ) -> tuple[Event, str]:
        """One scoreboard change; returns the event and the id of the item it concerned."""
        require_mission(self._kernel.state, mission)
        item = body.item or ""

        def build(state: KernelState) -> EventDraft:
            nonlocal item
            if body.op == "add":
                record = state.missions[mission]
                item = f"s{record.scoreboard_counter + 1}"
                payload: Payload = ScoreboardItemAdded(
                    item=item, title=body.title or "", note=body.note
                )
            elif body.op == "update":
                payload = ScoreboardItemUpdated(
                    item=item, title=body.title, note=body.note, done=body.done
                )
            else:
                payload = ScoreboardItemRemoved(item=item)
            return typed_draft(payload, actor=actor, mission=mission)

        event = await self._allocated("scoreboard.change", build)
        return event, item

    # ------------------------------------------------------------------ unattended run

    async def plan_unattended(
        self, body: UnattendedBody, *, actor: Actor
    ) -> tuple[Event, ApprovalId]:
        """Put an unattended plan to the user (T-054a, T-060). Two commands, as for any approval
        that has a follow-up: the night-plan card (``approval.requested``), then
        ``unattended.planned`` with the drafts. Nothing is submitted: the work orders exist only
        after the user approves the card, and the approval also starts the run. Both events are
        checked against the state before the first is written, so a card never exists for a plan
        that cannot be recorded. The end time is worked out from the kernel's clock."""
        assert body.tasks is not None  # noqa: S101 - body checks
        drafts = body.tasks
        now = self._kernel.clock.now()
        ends_at = (
            body.ends_at
            if body.ends_at is not None
            else now + timedelta(minutes=body.ends_in_minutes or 0)
        )
        budget = (
            DEFAULT_UNATTENDED_BUDGET_PCT if body.budget_pct is None else float(body.budget_pct)
        )
        if ends_at <= now:
            raise await self.refuse(
                "unattended.plan",
                actor,
                None,
                f"the end time {ends_at.isoformat()} is not in the future (the kernel's time is "
                f"{now.isoformat()})",
                "Plan again with ends_in_minutes (the kernel adds it to its own clock)",
                code=RejectCode.INVALID_PAYLOAD,
            )
        await self._check_drafts(drafts, actor)

        def card(state: KernelState, approval: ApprovalId) -> EventDraft:
            return typed_draft(
                ApprovalRequested(
                    approval=approval,
                    kind=ApprovalKind.NIGHT_PLAN,
                    question=_night_plan_question(
                        len(drafts), budget, ends_at, now, body.ends_in_minutes
                    ),
                ),
                actor=actor,
            )

        def plan(approval: ApprovalId) -> EventDraft:
            return typed_draft(
                UnattendedPlanned(
                    approval=approval,
                    drafts=drafts,
                    budget_pct=budget,
                    ends_at=ends_at,
                    duration_minutes=body.ends_in_minutes,
                    thread=actor_thread(self._kernel.state, actor),
                ),
                actor=actor,
            )

        state = self._kernel.state
        dry = next_approval_id(state)
        first, second = card(state, dry), plan(dry)
        try:
            after_card = check(state, first)
        except InvalidEventError as exc:
            raise await self._rejected("unattended.plan", first, exc) from exc
        try:
            check(after_card, second)
        except InvalidEventError as exc:
            raise await self._rejected("unattended.plan", second, exc) from exc

        chosen: list[ApprovalId] = []

        def build(current: KernelState) -> EventDraft:
            approval = next_approval_id(current)
            chosen[:] = [approval]
            return card(current, approval)

        await self._allocated("approvals.night_plan", build)
        event = await self.execute("unattended.plan", plan(chosen[0]))
        return event, chosen[0]

    async def _check_drafts(self, drafts: tuple[TaskSubmission, ...], actor: Actor) -> None:
        """Refuse a plan whose draft could not be submitted as the planner (an unknown or
        inactive mission, or a mission the planner does not command): the user should not be
        asked to approve what cannot run. Nothing is written."""
        state = self._kernel.state
        for position, draft in enumerate(drafts, start=1):
            try:
                spec = settle_submission(state, draft)
                check(
                    state,
                    typed_draft(
                        TaskSubmitted(spec=spec),
                        actor=actor,
                        mission=spec.mission,
                        branch=spec.branch,
                    ),
                )
            except (InvalidEventError, ValueError) as exc:
                reason = exc.reason if isinstance(exc, InvalidEventError) else str(exc)
                hint = (
                    exc.hint
                    if isinstance(exc, InvalidEventError)
                    else "Fix the draft, as for task_dispatch"
                )
                raise await self.refuse(
                    "unattended.plan",
                    actor,
                    None,
                    f"draft {position} ({draft.title}) could not be submitted: {reason}",
                    hint,
                    code=exc.code
                    if isinstance(exc, InvalidEventError)
                    else RejectCode.INVALID_PAYLOAD,
                ) from exc

    async def _live_run(self, command: str, actor: Actor, wanted: str) -> UnattendedRun:
        run = self._kernel.state.unattended
        if run is None or run.status is UnattendedStatus.ENDED:
            raise await self.refuse(
                command,
                actor,
                None,
                f"there is no unattended plan or run to {wanted}",
                "Plan one first with the unattended tool (op=plan)",
                code=RejectCode.ILLEGAL_TRANSITION,
            )
        return run

    async def start_unattended(self, *, actor: Actor) -> tuple[Event, ApprovalId]:
        """Start the approved plan (T-054a). The reducer refuses a plan the user has not
        approved; here the end time must still lie ahead (reducers read no clock)."""
        run = await self._live_run("unattended.start", actor, "start")
        if run.drafts:
            raise await self.refuse(
                "unattended.start",
                actor,
                None,
                f"plan {run.approval} starts by itself when the user approves its card",
                "Nothing to start: ask the user to approve the plan; end it with op=end",
                code=RejectCode.ILLEGAL_TRANSITION,
            )
        if run.status is UnattendedStatus.PLANNED and run.ends_at <= self._kernel.clock.now():
            raise await self.refuse(
                "unattended.start",
                actor,
                None,
                f"the plan's end time {run.ends_at.isoformat()} has passed",
                "End the plan (op=end) and plan again with a later ends_at",
                code=RejectCode.ILLEGAL_TRANSITION,
            )
        state = self._kernel.state
        configs = self._configs
        baseline = (
            {} if configs is None else {v: pool_spent_weekly_pct(state, v, configs) for v in Vendor}
        )
        draft = typed_draft(
            UnattendedStarted(approval=run.approval, baseline=baseline), actor=actor
        )
        return await self.execute("unattended.start", draft), run.approval

    async def change_unattended_budget(
        self, body: UnattendedBody, *, actor: Actor
    ) -> tuple[Event, ApprovalId]:
        """Change the budget of the planned or active run, for this run only (T-054b). Since
        T-059 it takes effect at once whoever asked (the user, a commander for the user, or on
        its own): there is no card, because the plan card and the morning report already put the
        budget before the user. The change is listed in the report with the time and reason."""
        pct, reason = body.budget_pct, body.reason
        if pct is None or not reason:
            raise await self.refuse(
                "unattended.budget",
                actor,
                None,
                "budget needs budget_pct and reason",
                "Pass budget_pct (0-50) and reason (why the budget changes)",
                code=RejectCode.INVALID_PAYLOAD,
            )
        run = self._kernel.state.unattended
        if run is None:
            raise await self.refuse(
                "unattended.budget",
                actor,
                None,
                "there is no unattended plan or run to change the budget of",
                "Plan one first with the unattended tool (op=plan, budget_pct)",
                code=RejectCode.ILLEGAL_TRANSITION,
            )
        if run.status is UnattendedStatus.ENDED:
            raise await self.refuse(
                "unattended.budget",
                actor,
                None,
                f"the run of plan {run.approval} has ended; a budget change applies to one run",
                "Plan a new run (op=plan) with the budget wanted",
                code=RejectCode.ILLEGAL_TRANSITION,
            )
        if float(pct) == run.budget_pct:
            raise await self.refuse(
                "unattended.budget",
                actor,
                None,
                f"the budget of plan {run.approval} is already {run.budget_pct:g}%",
                "Nothing to change",
                code=RejectCode.INVALID_PAYLOAD,
            )
        draft = typed_draft(
            UnattendedBudgetChanged(
                approval=run.approval,
                previous_pct=run.budget_pct,
                budget_pct=float(pct),
                at=self._kernel.clock.now(),
                reason=reason,
            ),
            actor=actor,
        )
        return await self.execute("unattended.budget", draft), run.approval

    async def _apply_night_budget(
        self, card: ApprovalState, approval: ApprovalId, actor: Actor
    ) -> None:
        """After the user approved a ``night_budget`` card: write the change. No command makes
        such a card any more (T-059); this serves a card left pending in an older log."""
        proposal = card.night_budget
        run = self._kernel.state.unattended
        if (
            proposal is None
            or run is None
            or run.approval != proposal.plan
            or run.status is UnattendedStatus.ENDED
        ):
            return  # the run is over; the kernel closes such cards, so this is only a guard
        draft = typed_draft(
            UnattendedBudgetChanged(
                approval=run.approval,
                previous_pct=run.budget_pct,
                budget_pct=proposal.budget_pct,
                requested_by="commander",
                card=approval,
            ),
            actor=actor,
        )
        await self.execute("unattended.budget", draft)

    async def end_unattended(self, *, actor: Actor) -> tuple[Event, ApprovalId]:
        """End the run early, or withdraw a plan that has not started (T-054a)."""
        run = await self._live_run("unattended.end", actor, "end")
        draft = typed_draft(
            UnattendedEnded(
                approval=run.approval,
                reason="requested",
                spent=self.run_spent(self._kernel.state),
                started=run.status is UnattendedStatus.ACTIVE,
            ),
            actor=actor,
        )
        return await self.execute("unattended.end", draft), run.approval

    def run_spent(self, state: KernelState) -> dict[Vendor, float]:
        """What the active run has used per pool, for ``unattended.ended`` (empty without the
        configuration to estimate with)."""
        configs = self._configs
        return {} if configs is None else run_spent_by_pool(state, configs)


def _night_plan_question(
    count: int, budget_pct: float, ends_at: datetime, now: datetime, minutes: int | None = None
) -> str:
    """What the night-plan approval says: a line of facts, not the plan. The commander has
    explained the plan in the conversation. A plan written as a duration lasts that long from the
    moment the user approves (T-064); one written as a clock time ends then."""
    end = (
        f"从批准时起 {minutes} 分钟后结束"
        if minutes is not None
        else f"结束时间 {ends_at.isoformat(timespec='minutes')} (内核现在 "
        f"{now.isoformat(timespec='minutes')})"
    )
    return (
        f"批准无人值守计划: {count} 张工单 (可以只批准其中几张); 预算 每池周额度 "
        f"{budget_pct:g}%; {end}. 批准后立即开跑."
    )


def settle_submission(state: KernelState, submission: TaskSubmission) -> TaskSpec:
    """The complete spec of a submission: the next task number and the default branch (the first
    one the mission got, ``B-01`` when it has none yet) fill what the caller left out."""
    mission = state.missions.get(submission.mission)
    default_branch = next(iter(mission.branches), "B-01") if mission is not None else "B-01"
    fields = {name: getattr(submission, name) for name in TaskSubmission.model_fields}
    fields["id"] = submission.id or next_task_id(state.tasks)
    fields["branch"] = submission.branch or default_branch
    return TaskSpec.model_validate(fields)


def next_mission_id(state: KernelState) -> MissionId:
    """Allocate the next sequential ``M-xxxx`` id from the existing missions in ``state``."""
    highest = 0
    for mid in state.missions:
        if mid.startswith("M-"):
            suffix = mid[2:]
            if suffix.isdigit():
                highest = max(highest, int(suffix))
    return f"M-{highest + 1:04d}"


def budget_warnings_for(state: KernelState, budget: Budget) -> tuple[str, ...]:
    """Warn when any pool's proposed budget exceeds its current remaining weekly quota (PRJ-02)."""
    warnings: list[str] = []
    for vendor in Vendor:
        pool = state.vendors.get(vendor)
        if pool is None:
            continue
        weekly = next((w for w in pool.windows if w.name == "weekly"), None)
        if weekly is None:
            continue
        remaining = max(0.0, 100.0 - weekly.used_percent)
        requested = budget.for_vendor(vendor)
        if requested > remaining:
            warnings.append(f"{vendor.value} 预算 {requested:g}% 超过当前周剩余额度 {remaining:g}%")
    return tuple(warnings)


def _record_from(
    draft: DecisionDraft,
    decision: DecisionId,
    version: int,
    mission: MissionId,
    supersedes: DecisionRef | None,
) -> DecisionRecord:
    return DecisionRecord(
        id=decision,
        version=version,
        mission=mission,
        level=draft.level,
        title=draft.title,
        rationale=draft.rationale,
        alternatives=draft.alternatives,
        advisors=draft.advisors,
        resolution=draft.resolution,
        supersedes=supersedes,
        approval_qa=draft.approval_qa,
    )


def _asks_to_complete(approval: ApprovalState | None) -> bool:
    """A pending ``mission_lifecycle`` approval that asks to complete the mission."""
    return (
        approval is not None
        and approval.kind is ApprovalKind.MISSION_LIFECYCLE
        and approval.mission_lifecycle is not None
        and approval.mission_lifecycle.action == "complete"
    )


def conversation_busy(commanding: MissionId) -> tuple[str, str]:
    """Why a conversation cannot take the seat of a second active mission (T-049)."""
    return (
        f"本对话已在指挥 {commanding}",
        f"先结束 {commanding} 或交出它的指挥权, 再领取新的席位; 也可以在新的对话里领取",
    )


def held_note(mission: MissionId) -> str:
    """What a brain is told when it commands the mission it reopened or activated (T-075)."""
    return f"你现在是任务 {mission} 的总指挥, 不需要再认领"


def no_commander_note(mission: MissionId) -> str:
    """What the proposer of a mission is told when the mission got no commander (T-049)."""
    return f"已建好 {mission}, 现在没有总指挥; 新开一个对话说'接手 {mission}'即可"


def _order_list(state: KernelState, ids: Iterable[TaskId]) -> str:
    return ", ".join(
        f"{tid} 「{state.tasks[tid].spec.title}」({state.tasks[tid].status.value})" for tid in ids
    )


def describe_impact(state: KernelState, plan: CompletionImpact) -> str:
    """The effect of completing a mission, in words (the completion's refusal and the approval
    card both use it)."""
    parts: list[str] = []
    if plan.blocking:
        parts.append(f"be refused: still in progress: {_order_list(state, plan.blocking)}")
    if plan.withdrawn:
        parts.append(f"withdraw work orders {_order_list(state, plan.withdrawn)}")
    if plan.closed_approvals:
        closed = ", ".join(
            f"{aid} 「{state.approvals[aid].question}」" for aid in plan.closed_approvals
        )
        parts.append(f"close approvals {closed}")
    return "; ".join(parts) or "withdraw no work orders and close no approvals"


def _lifecycle_question(
    state: KernelState,
    action: str,
    mission: MissionId,
    title: str,
    impact: ExpectedImpact | None,
) -> str:
    """The approval card text for a mission lifecycle request (T-048, T-049)."""
    verb = {"activate": "重新激活", "complete": "结束"}.get(action, "重新打开")
    question = f"{verb}任务 {mission}「{title}」"
    if action == "complete":
        if impact is not None and impact.withdrawn_tasks:
            question += f"; 将撤回工单: {_order_list(state, impact.withdrawn_tasks)}"
        if impact is not None and impact.closed_approvals:
            closed = ", ".join(
                f"{aid} 「{state.approvals[aid].question}」" for aid in impact.closed_approvals
            )
            question += f"; 将关闭审批: {closed}"
        if impact is None or not (impact.withdrawn_tasks or impact.closed_approvals):
            question += "; 没有要撤回的工单或要关闭的审批"
    return question
