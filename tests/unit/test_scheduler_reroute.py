"""RTE-02, QTA-03: a review whose preferred vendor has no quota goes to the next candidate."""

from datetime import UTC, datetime
from pathlib import Path

from effects_support import load_policy
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.reducers.state import KernelState, TaskRecord, TaskStatus, VendorState
from orchestra.kernel.review import build_review_spec
from orchestra.kernel.scheduler import schedule
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ReviewRoute
from orchestra.schemas.payloads import TaskDeferred, TaskDispatched
from orchestra.schemas.spec import ReviewPolicy

from support import Run, task_spec

AUTHOR = "T-0001"
REVIEW = "T-0002"
RESUME = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)


def paused(*vendors: Vendor) -> dict[Vendor, VendorState]:
    return {v: VendorState(paused_until=RESUME, resume_at=RESUME) for v in vendors}


def with_candidates(config: LoadedConfigs, *candidates: str) -> LoadedConfigs:
    review = ReviewRoute(candidates=candidates, rule=config.routing.roles.review.rule)
    roles = config.routing.roles.model_copy(update={"review": review})
    return config.model_copy(update={"routing": config.routing.model_copy(update={"roles": roles})})


def state_with(author: Vendor, vendors: dict[Vendor, VendorState]) -> KernelState:
    run = Run()
    run.mission()
    spec = task_spec(AUTHOR, review=ReviewPolicy.REQUIRED)
    done = TaskRecord(
        spec=spec,
        status=TaskStatus.VERIFYING,
        submitted_seq=3,
        vendor=author,
        review_pending=True,
        review_round=1,
    )
    review = TaskRecord(
        spec=build_review_spec(done, REVIEW), status=TaskStatus.READY, submitted_seq=4
    )
    tasks = {AUTHOR: done, REVIEW: review}
    return run.state.model_copy(update={"tasks": tasks, "vendors": vendors})


def test_the_preferred_reviewer_without_quota_is_replaced_by_the_next_candidate(
    tmp_path: Path,
) -> None:
    config = load_policy(tmp_path)  # candidates: claude first, then agy
    (draft,) = schedule(state_with(Vendor.CODEX, paused(Vendor.CLAUDE)), config)
    route = TaskDispatched.model_validate(draft.payload)
    assert (route.task, route.vendor) == (REVIEW, Vendor.AGY)
    assert "preferred reviewer had no quota" in route.reason
    assert "agy reviews instead" in route.reason


def test_the_author_is_the_last_resort_when_no_other_vendor_can_review(tmp_path: Path) -> None:
    config = with_candidates(load_policy(tmp_path), "claude/sonnet", "codex/sol")
    (draft,) = schedule(state_with(Vendor.CODEX, paused(Vendor.CLAUDE)), config)
    route = TaskDispatched.model_validate(draft.payload)
    assert route.vendor is Vendor.CODEX  # T-063: the same vendor reviews rather than nobody
    assert "claude hit its usage limit" in route.reason


def test_when_every_candidate_lacks_quota_the_review_waits_with_advice(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    state = state_with(Vendor.CODEX, paused(Vendor.CLAUDE, Vendor.AGY, Vendor.CODEX))
    (draft,) = schedule(state, config)
    reason = TaskDeferred.model_validate(draft.payload).reason
    assert "claude hit its usage limit" in reason and "agy hit its usage limit" in reason
    assert "codex hit its usage limit" in reason
    assert "add a reviewer from another vendor" in reason
    # The same reason is not written twice.
    review = state.tasks[REVIEW].model_copy(update={"deferred_reason": reason})
    again = state.model_copy(update={"tasks": {**state.tasks, REVIEW: review}})
    assert schedule(again, config) == ()


def test_the_preferred_reviewer_is_used_while_it_has_quota(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    (draft,) = schedule(state_with(Vendor.CODEX, paused(Vendor.AGY)), config)
    route = TaskDispatched.model_validate(draft.payload)
    assert route.vendor is Vendor.CLAUDE and "instead" not in route.reason
