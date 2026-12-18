"""Pieces every domain reducer uses: the event context, scope lookups and authority."""

from dataclasses import dataclass

from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    BranchState,
    KernelState,
    MissionState,
    MissionStatus,
    TaskRecord,
)
from orchestra.schemas.common import BranchId, MissionId, TaskId
from orchestra.schemas.events import Actor, BrainActor, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import SessionIdentity
from orchestra.schemas.spec import DecisionRef

MISSION_FINISHED = frozenset({MissionStatus.COMPLETED})


@dataclass(frozen=True, slots=True)
class Ctx:
    """The envelope fields of the event being applied (everything but the payload)."""

    type: EventType
    actor: Actor
    mission: MissionId | None
    branch: BranchId | None
    seq: int


def need_mission_id(ctx: Ctx) -> MissionId:
    if ctx.mission is None:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"{ctx.type} must name its mission in the event envelope",
            "Set 'mission' on the event to the mission it belongs to",
        )
    return ctx.mission


def get_mission(state: KernelState, ctx: Ctx) -> tuple[MissionId, MissionState]:
    """The envelope's mission, which must exist."""
    mission_id = need_mission_id(ctx)
    mission = state.missions.get(mission_id)
    if mission is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"mission {mission_id} does not exist",
            "Create it first, or check the mission id",
        )
    return mission_id, mission


def get_open_mission(state: KernelState, ctx: Ctx) -> tuple[MissionId, MissionState]:
    """The envelope's mission, which must exist and not be completed or abandoned."""
    mission_id, mission = get_mission(state, ctx)
    if mission.status in MISSION_FINISHED:
        raise InvalidEventError(
            RejectCode.MISSION_NOT_ACTIVE,
            f"mission {mission_id} is {mission.status} and accepts no further changes",
            "Create a new mission for further work",
        )
    return mission_id, mission


def get_branch(mission_id: MissionId, mission: MissionState, branch: BranchId) -> BranchState:
    found = mission.branches.get(branch)
    if found is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"branch {branch} does not exist in mission {mission_id}",
            "Create the branch first, or check the branch id",
        )
    return found


def get_task(state: KernelState, ctx: Ctx, task_id: TaskId) -> TaskRecord:
    """A task of the envelope's mission."""
    mission_id = need_mission_id(ctx)
    task = state.tasks.get(task_id)
    if task is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"task {task_id} does not exist",
            "Check the task id; list the mission's tasks to find it",
        )
    if task.spec.mission != mission_id:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"task {task_id} belongs to mission {task.spec.mission}, not {mission_id}",
            "Set the event's mission to the task's own mission",
        )
    return task


def require_active_decision(state: KernelState, mission_id: MissionId, ref: DecisionRef) -> None:
    """INT-03: work may only follow a decision version that is still in force."""
    version = state.decision_version(ref)
    if version is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"decision {ref} does not exist",
            "Record the decision first, or check its id and version",
        )
    if version.record.mission != mission_id:
        raise InvalidEventError(
            RejectCode.MISSING_SCOPE,
            f"decision {ref} belongs to mission {version.record.mission}, not {mission_id}",
            "Use a decision of the same mission",
        )
    if version.superseded_by is not None:
        raise InvalidEventError(
            RejectCode.DECISION_SUPERSEDED,
            f"decision {ref} was superseded by {version.superseded_by}",
            "Base the task on the decision version now in force, or cancel it",
        )


def same_session(actor: BrainActor, identity: SessionIdentity) -> bool:
    return actor.vendor is identity.harness and actor.session == identity.session_key


def describe(identity: SessionIdentity) -> str:
    return f"{identity.entry} session {identity.session_key} ({identity.harness})"


def authorize_command(
    mission_id: MissionId,
    mission: MissionState,
    actor: Actor,
    *,
    branch: BranchState | None = None,
    what: str,
) -> None:
    """Commander-class operations (AUT-02) come from the user, the kernel itself, or the
    session that owns the branch (the seat holder, unless the branch was handed over)."""
    if isinstance(actor, UserActor | KernelActor):
        return
    if branch is not None and branch.owner is not None:
        if isinstance(actor, BrainActor) and same_session(actor, branch.owner):
            return
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the owner of branch {branch.id} may {what}; it was handed over to "
            f"{describe(branch.owner)}",
            "Ask that session to do it, or ask the user to hand the branch back",
        )
    seat = mission.seat
    if seat is None:
        raise InvalidEventError(
            RejectCode.NOT_AUTHORIZED,
            f"only the commander of mission {mission_id} may {what}, and nobody holds its seat",
            "Claim the command seat first",
        )
    if isinstance(actor, BrainActor) and same_session(actor, seat.holder):
        return
    raise InvalidEventError(
        RejectCode.NOT_AUTHORIZED,
        f"only the commander of mission {mission_id} may {what}; the seat is held by "
        f"{describe(seat.holder)}",
        "Ask the commander to do it; to move the seat, the user must transfer it in the "
        "console or explicitly agree to a transfer",
    )
