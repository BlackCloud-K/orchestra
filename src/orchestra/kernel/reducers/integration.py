"""Reducers of the ``integration.*`` events (architecture.md 3.13, REV-03, REV-04).

A verified task is merged into the mission's integration branch at most once. The task record
keeps where that stands (:class:`~orchestra.kernel.reducers.state.IntegrationStatus`); the
git work happens in an effect after ``integration.requested`` is committed.
"""

from orchestra.kernel.reducers.context import Ctx, authorize_command, get_task
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    IntegrationStatus,
    KernelState,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.reducers.tasks import put_task
from orchestra.schemas.payloads import (
    IntegrationConflict,
    IntegrationMerged,
    IntegrationRequested,
)
from orchestra.schemas.spec import TaskKind

_DEAD = frozenset({TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REJECTED})


def _refuse(state: KernelState, task: TaskRecord) -> None:
    """Raise why ``task`` cannot be merged now; every reason names the next step (NFR-20)."""
    task_id = task.spec.id
    if task.status is not TaskStatus.VERIFIED:
        raise InvalidEventError(
            RejectCode.NOT_VERIFIABLE,
            f"task {task_id} is {task.status}; only a verified task can be merged",
            "Wait until the task is verified (its checks and review passed), then integrate it",
        )
    if task.spec.kind is TaskKind.REVIEW:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {task_id} is a review and changes no code",
            f"Integrate the reviewed task {task.spec.review_of} instead",
        )
    if task.integration is IntegrationStatus.MERGED:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"task {task_id} is already merged (commit {task.merge_commit})",
            "Nothing to do; downstream tasks start from the integration branch",
        )
    if task.integration is IntegrationStatus.CONFLICT and task.conflict_task is not None:
        resolver = state.tasks.get(task.conflict_task)
        if resolver is not None and resolver.status not in _DEAD:
            raise InvalidEventError(
                RejectCode.ILLEGAL_TRANSITION,
                f"task {task_id} has a merge conflict that {task.conflict_task} is resolving",
                f"Wait for {task.conflict_task} to be verified and integrate that task",
            )


def requested(state: KernelState, ctx: Ctx, p: IntegrationRequested) -> KernelState:
    task = get_task(state, ctx, p.task)
    _refuse(state, task)
    mission_id = task.spec.mission
    mission = state.missions[mission_id]
    authorize_command(
        mission_id,
        mission,
        ctx.actor,
        branch=mission.branches.get(task.spec.branch),
        what="integrate tasks",
    )
    # A request that repeats one still under way asks again, e.g. after a merge that failed.
    return put_task(
        state,
        p.task,
        task.model_copy(
            update={"integration": IntegrationStatus.REQUESTED, "integration_note": None}
        ),
    )


def _require_requested(task: TaskRecord, what: str) -> None:
    if task.integration is not IntegrationStatus.REQUESTED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"task {task.spec.id} has no merge under way; {what} does not apply",
            "Request the merge first",
        )


def merged(state: KernelState, ctx: Ctx, p: IntegrationMerged) -> KernelState:
    task = get_task(state, ctx, p.task)
    _require_requested(task, "integration.merged")
    update: dict[str, object] = {
        "integration": IntegrationStatus.MERGED,
        "merge_commit": p.commit,
        "conflict_files": (),
        "integration_note": None,
    }
    state = put_task(state, p.task, task.model_copy(update=update))
    # A conflict task carries the work of the task it resolves: that task is merged with it.
    current = task
    while current.spec.kind is TaskKind.CONFLICT and current.spec.continue_from is not None:
        origin = state.tasks.get(current.spec.continue_from)
        if origin is None or origin.integration is not IntegrationStatus.CONFLICT:
            break
        state = put_task(state, origin.spec.id, origin.model_copy(update=update))
        current = origin
    return state


def conflict(state: KernelState, ctx: Ctx, p: IntegrationConflict) -> KernelState:
    task = get_task(state, ctx, p.task)
    _require_requested(task, "integration.conflict")
    if p.resolution_task is not None:
        resolver = get_task(state, ctx, p.resolution_task)
        if resolver.spec.kind is not TaskKind.CONFLICT:
            raise InvalidEventError(
                RejectCode.INVALID_PAYLOAD,
                f"task {p.resolution_task} is not a conflict task",
                "Name the conflict task submitted for this merge",
            )
    return put_task(
        state,
        p.task,
        task.model_copy(
            update={
                "integration": IntegrationStatus.CONFLICT,
                "conflict_files": p.files,
                "conflict_task": p.resolution_task,
                "integration_note": p.reason or None,
            }
        ),
    )
