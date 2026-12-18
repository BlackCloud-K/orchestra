"""Reducers of the ``mainline.*`` events: merging an integration branch into the project's
mainline once the user approved it (T-069, UC-08, DEC-03).

The merge is the one thing the kernel does to the user's own branch, so it is tied to an
approved ``merge_main`` approval that names the mission. One approval allows one merge: the
approval keeps where that stands (:class:`~orchestra.kernel.reducers.state.MainlineMergeStatus`),
and the git work happens after ``mainline.merge_requested`` is committed.
"""

from orchestra.kernel.reducers.context import Ctx, authorize_command, get_mission
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    ApprovalState,
    ApprovalStatus,
    KernelState,
    MainlineMergeStatus,
)
from orchestra.schemas.common import ApprovalId
from orchestra.schemas.payloads import (
    ApprovalKind,
    MainlineMerged,
    MainlineMergeFailed,
    MainlineMergeRequested,
)


def _approval(state: KernelState, ctx: Ctx, approval_id: ApprovalId) -> ApprovalState:
    found = state.approvals.get(approval_id)
    mission_id, _ = get_mission(state, ctx)
    if found is None or found.mission != mission_id:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"approval {approval_id} does not exist in mission {mission_id}",
            "Check the approval id; the merge goes with the approval of the mission that asked",
        )
    if found.kind is not ApprovalKind.MERGE_MAIN:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {approval_id} is a {found.kind} approval, not a merge_main approval",
            "Ask the user with a merge_main approval that names the mission to merge",
        )
    return found


def _put(state: KernelState, approval_id: ApprovalId, approval: ApprovalState) -> KernelState:
    return state.model_copy(update={"approvals": {**state.approvals, approval_id: approval}})


def requested(state: KernelState, ctx: Ctx, p: MainlineMergeRequested) -> KernelState:
    approval = _approval(state, ctx, p.approval)
    mission_id, mission = get_mission(state, ctx)
    authorize_command(mission_id, mission, ctx.actor, what="merge into the mainline")
    if approval.status is ApprovalStatus.PENDING:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} has not been answered yet",
            "Wait for the user's answer; merging into the mainline needs their approval first",
        )
    if approval.status is not ApprovalStatus.APPROVED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {p.approval} was not granted (it is {approval.status})",
            "Merging into the mainline needs an approved merge_main approval; ask the user again "
            "with a new one if the merge is still wanted",
        )
    if approval.merge_mission is None or approval.merge_mission != p.mission:
        named = approval.merge_mission or "no mission"
        raise InvalidEventError(
            RejectCode.INVALID_PAYLOAD,
            f"approval {p.approval} was granted for {named}, not for {p.mission}",
            "Ask the user again with a merge_main approval that names the mission to merge "
            "(merge_mission)",
        )
    if approval.merge_status is MainlineMergeStatus.MERGED:
        raise InvalidEventError(
            RejectCode.DUPLICATE,
            f"approval {p.approval} was already used: {approval.merge_mission} is merged into the "
            f"mainline (commit {approval.merge_commit})",
            "One approval allows one merge; ask the user again with a new merge_main approval "
            "if more must be merged",
        )
    # A request that repeats one still under way asks again: the merge may have been cut short,
    # and merging what the mainline already holds changes nothing.
    return _put(
        state,
        p.approval,
        approval.model_copy(
            update={"merge_status": MainlineMergeStatus.REQUESTED, "merge_note": None}
        ),
    )


def _require_requested(approval: ApprovalState, approval_id: ApprovalId, what: str) -> None:
    if approval.merge_status is not MainlineMergeStatus.REQUESTED:
        raise InvalidEventError(
            RejectCode.ILLEGAL_TRANSITION,
            f"approval {approval_id} has no merge under way; {what} does not apply",
            "Request the merge first",
        )


def merged(state: KernelState, ctx: Ctx, p: MainlineMerged) -> KernelState:
    approval = _approval(state, ctx, p.approval)
    _require_requested(approval, p.approval, "mainline.merged")
    return _put(
        state,
        p.approval,
        approval.model_copy(
            update={
                "merge_status": MainlineMergeStatus.MERGED,
                "merge_commit": p.commit,
                "merge_note": None,
            }
        ),
    )


def merge_failed(state: KernelState, ctx: Ctx, p: MainlineMergeFailed) -> KernelState:
    approval = _approval(state, ctx, p.approval)
    _require_requested(approval, p.approval, "mainline.merge_failed")
    return _put(
        state,
        p.approval,
        approval.model_copy(
            update={"merge_status": MainlineMergeStatus.NONE, "merge_note": p.reason}
        ),
    )
