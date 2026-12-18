"""RTE-02, T-063: a review prefers a vendor other than the author's, on the cheapest tier."""

from pathlib import Path

import pytest

from effects_support import load_policy
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.reducers.state import KernelState, TaskRecord, TaskStatus
from orchestra.kernel.review import build_review_spec
from orchestra.kernel.scheduler import schedule
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ReviewRoute
from orchestra.schemas.payloads import TaskDeferred, TaskDispatched
from orchestra.schemas.spec import ReviewPolicy

from support import Run, task_spec

AUTHOR = "T-0001"
REVIEW = "T-0002"


def with_candidates(
    config: LoadedConfigs, *candidates: str, rule: str | None = None
) -> LoadedConfigs:
    review = ReviewRoute(candidates=candidates, rule=rule or config.routing.roles.review.rule)
    roles = config.routing.roles.model_copy(update={"review": review})
    return config.model_copy(update={"routing": config.routing.model_copy(update={"roles": roles})})


def waiting_review(author: Vendor, *, pin: Vendor | None = None) -> KernelState:
    """A mission where ``author`` delivered T-0001 and its review task T-0002 is ready."""
    run = Run()
    run.mission()
    spec = task_spec(AUTHOR, review=ReviewPolicy.REQUIRED)
    verifying = TaskRecord(
        spec=spec,
        status=TaskStatus.VERIFYING,
        submitted_seq=3,
        vendor=author,
        review_pending=True,
        review_round=1,
    )
    review_spec = build_review_spec(verifying, REVIEW, pin)
    review = TaskRecord(spec=review_spec, status=TaskStatus.READY, submitted_seq=4)
    return run.state.model_copy(update={"tasks": {AUTHOR: verifying, REVIEW: review}})


@pytest.mark.parametrize(
    ("author", "reviewer"),
    [
        (Vendor.CODEX, Vendor.CLAUDE),  # the first candidate is claude
        (Vendor.CLAUDE, Vendor.AGY),  # claude did it: skip to the next candidate
        (Vendor.AGY, Vendor.CLAUDE),
    ],
)
def test_the_reviewer_is_the_first_candidate_from_another_vendor(
    tmp_path: Path, author: Vendor, reviewer: Vendor
) -> None:
    config = load_policy(tmp_path)
    (draft,) = schedule(waiting_review(author), config)
    route = TaskDispatched.model_validate(draft.payload)
    assert (route.task, route.vendor) == (REVIEW, reviewer)
    assert "primary route" in route.reason


@pytest.mark.parametrize(
    ("author", "model", "effort"),
    [
        (Vendor.CODEX, "claude-haiku-5-5", "medium"),
        (Vendor.CLAUDE, "gemini-4-hydrogen", "low"),
    ],
)
def test_the_review_runs_on_the_cheapest_rung_of_the_reviewers_ladder(
    tmp_path: Path, author: Vendor, model: str, effort: str
) -> None:
    config = load_policy(tmp_path)
    (draft,) = schedule(waiting_review(author), config)
    route = TaskDispatched.model_validate(draft.payload)
    assert (route.model, route.effort) == (model, effort)
    assert "max_tier=low" in route.reason


def test_candidates_of_the_authors_vendor_come_after_the_others(tmp_path: Path) -> None:
    config = with_candidates(load_policy(tmp_path), "claude/sonnet", "claude/opus", "codex/sol")
    (draft,) = schedule(waiting_review(Vendor.CLAUDE), config)
    assert TaskDispatched.model_validate(draft.payload).vendor is Vendor.CODEX


def test_the_same_vendor_reviews_when_it_is_the_only_one_listed(tmp_path: Path) -> None:
    config = with_candidates(load_policy(tmp_path), "codex/sol", "codex/luna")
    (draft,) = schedule(waiting_review(Vendor.CODEX), config)
    route = TaskDispatched.model_validate(draft.payload)
    assert route.vendor is Vendor.CODEX  # T-063: no other vendor found: the same one reviews


def test_a_review_pinned_by_the_commander_goes_to_that_vendor_even_the_authors(
    tmp_path: Path,
) -> None:
    config = load_policy(tmp_path)
    (draft,) = schedule(waiting_review(Vendor.CODEX, pin=Vendor.CODEX), config)
    assert TaskDispatched.model_validate(draft.payload).vendor is Vendor.CODEX
    (draft,) = schedule(waiting_review(Vendor.CODEX, pin=Vendor.AGY), config)
    assert TaskDispatched.model_validate(draft.payload).vendor is Vendor.AGY


def test_an_unknown_review_rule_defers_with_advice(tmp_path: Path) -> None:
    config = with_candidates(load_policy(tmp_path), "claude/sonnet", rule="anyone")
    (draft,) = schedule(waiting_review(Vendor.CODEX), config)
    reason = TaskDeferred.model_validate(draft.payload).reason
    assert "Unsupported review rule 'anyone'" in reason and "vendor_differs_from_author" in reason


def test_a_review_without_a_known_author_takes_the_first_candidate(tmp_path: Path) -> None:
    state = waiting_review(Vendor.CODEX)
    spec = state.tasks[REVIEW].spec.model_copy(update={"review_of": None})
    state = state.model_copy(
        update={"tasks": {REVIEW: state.tasks[REVIEW].model_copy(update={"spec": spec})}}
    )
    (draft,) = schedule(state, load_policy(tmp_path))
    assert TaskDispatched.model_validate(draft.payload).vendor is Vendor.CLAUDE
