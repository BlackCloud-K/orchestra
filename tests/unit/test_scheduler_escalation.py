from pathlib import Path

import pytest

from effects_support import load_policy, runnable
from orchestra.kernel.reducers.state import TaskRecord, TaskStatus
from orchestra.kernel.scheduler import (
    brain_guard_cap,
    describe_next_route,
    escalated_rung,
    schedule,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import TaskDispatched
from orchestra.schemas.spec import RoutingHint, TaskKind, Tier

from support import Run

CODEX_LADDER = ("luna/low", "sol/low", "sol/medium", "sol/high")
CLAUDE_LADDER = ("haiku/medium", "sonnet/medium", "opus/medium", "opus/high")


@pytest.mark.parametrize(
    ("escalations", "expected"),
    [(0, 0), (1, 1), (2, 2), (3, 3), (4, 3), (9, 3)],
)
def test_escalated_rung_moves_up_one_per_request_and_stops_at_top(
    escalations: int, expected: int
) -> None:
    assert escalated_rung(0, escalations, 3) == expected


def test_escalated_rung_never_lowers_and_ignores_negative_failures() -> None:
    assert escalated_rung(2, 0, 3) == 2
    assert escalated_rung(2, -5, 3) == 2
    assert escalated_rung(3, 2, 3) == 3


def test_brain_guard_cap_only_holds_claude_executors_below_opus() -> None:
    assert brain_guard_cap(CLAUDE_LADDER, Vendor.CLAUDE, "execute") == 1
    assert brain_guard_cap(CLAUDE_LADDER, Vendor.CLAUDE, "research") == 1
    assert brain_guard_cap(CLAUDE_LADDER, Vendor.CLAUDE, "plan") is None
    assert brain_guard_cap(CLAUDE_LADDER, Vendor.CLAUDE, "review") is None
    assert brain_guard_cap(CODEX_LADDER, Vendor.CODEX, "execute") is None
    assert brain_guard_cap(("opus/high",), Vendor.CLAUDE, "execute") is None


def _dispatch(
    tmp_path: Path,
    *,
    attempts: int = 0,
    failures: int | None = None,
    escalations: int = 0,
    kind: TaskKind = TaskKind.EXPLORE,
    foundation: bool = False,
    routing: RoutingHint | None = None,
) -> TaskDispatched:
    config = load_policy(tmp_path)
    run = Run()
    run.mission()
    spec = runnable("T-0001").model_copy(
        update={
            "kind": kind,
            "foundation": foundation,
            "routing": routing or RoutingHint(),
        }
    )
    record = TaskRecord(
        spec=spec,
        status=TaskStatus.READY,
        submitted_seq=7,
        attempts=attempts,
        failures=attempts if failures is None else failures,
        escalations=escalations,
    )
    state = run.state.model_copy(update={"tasks": {spec.id: record}})
    (draft,) = schedule(state, config)
    return TaskDispatched.model_validate(draft.payload)


@pytest.mark.parametrize(
    ("attempts", "rung"),
    [(0, "luna/low"), (1, "sol/low"), (2, "sol/medium"), (3, "sol/high"), (6, "sol/high")],
)
def test_task_is_dispatched_one_rung_higher_for_each_escalation_asked(
    tmp_path: Path, attempts: int, rung: str
) -> None:
    dispatched = _dispatch(tmp_path, attempts=attempts, escalations=attempts)
    assert dispatched.vendor is Vendor.CODEX
    model_alias, effort = rung.split("/")
    codex_models = load_policy(tmp_path).global_config.vendors[Vendor.CODEX].models
    assert dispatched.effort == effort
    assert dispatched.model == codex_models[model_alias].id
    assert ("escalated_by_commander" in dispatched.reason) is (attempts > 0)


@pytest.mark.parametrize("failures", [1, 2, 5])
def test_failures_alone_do_not_raise_the_rung(tmp_path: Path, failures: int) -> None:
    """T-072: a retry keeps its tier unless the commander asked for one rung up."""
    dispatched = _dispatch(tmp_path, attempts=failures, failures=failures)
    assert dispatched.effort == "low"
    assert "luna" in dispatched.model
    assert "escalated_by_commander" not in dispatched.reason


def test_foundation_task_starts_on_top_and_stays_there(tmp_path: Path) -> None:
    first = _dispatch(tmp_path, foundation=True, kind=TaskKind.IMPLEMENT)
    again = _dispatch(tmp_path, foundation=True, kind=TaskKind.IMPLEMENT, escalations=2)
    assert (first.model, first.effort) == (again.model, again.effort)
    assert first.effort == "high"
    assert "escalated_by_commander" not in again.reason


def test_explicit_tier_bounds_still_hold_when_escalating(tmp_path: Path) -> None:
    capped = _dispatch(tmp_path, escalations=3, routing=RoutingHint(max_tier=Tier.LOW))
    assert capped.effort == "low"
    assert "capped to rung" in capped.reason
    floored = _dispatch(tmp_path, escalations=3, routing=RoutingHint(min_tier=Tier.HIGH))
    assert floored.effort == "high"


def test_claude_executor_is_not_placed_on_opus_by_default(tmp_path: Path) -> None:
    for attempts in (0, 1, 2, 5):
        for foundation in (False, True):
            dispatched = _dispatch(
                tmp_path,
                escalations=attempts,
                kind=TaskKind.IMPLEMENT,
                foundation=foundation,
                routing=RoutingHint(pin_vendor=Vendor.CLAUDE),
            )
            assert dispatched.vendor is Vendor.CLAUDE
            assert "opus" not in dispatched.model
            assert dispatched.effort == "medium"
    held = _dispatch(
        tmp_path,
        foundation=True,
        kind=TaskKind.IMPLEMENT,
        routing=RoutingHint(pin_vendor=Vendor.CLAUDE),
    )
    assert "brain_guard" in held.reason


def test_claude_executor_reaches_opus_only_when_the_floor_asks_for_it(tmp_path: Path) -> None:
    mid = _dispatch(tmp_path, routing=RoutingHint(pin_vendor=Vendor.CLAUDE, min_tier=Tier.MID))
    assert "sonnet" in mid.model  # the middle of the claude ladder is sonnet (T-060)
    top = _dispatch(tmp_path, routing=RoutingHint(pin_vendor=Vendor.CLAUDE, min_tier=Tier.HIGH))
    assert "opus" in top.model
    assert top.effort == "high"


def test_plan_role_is_not_held_back_from_opus(tmp_path: Path) -> None:
    plan = _dispatch(tmp_path, routing=RoutingHint(role="plan"), kind=TaskKind.IMPLEMENT)
    assert plan.vendor is Vendor.CLAUDE
    assert "sonnet" in plan.model  # the default start is the middle rung (T-060)
    assert "brain_guard" not in plan.reason
    top = _dispatch(
        tmp_path, routing=RoutingHint(role="plan", min_tier=Tier.HIGH), kind=TaskKind.IMPLEMENT
    )
    assert "opus" in top.model


def test_review_role_routing_is_unchanged(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    run = Run()
    run.mission()
    work = runnable("T-0001")
    review = runnable("T-0002").model_copy(
        update={
            "routing": RoutingHint(role="review", pin_vendor=Vendor.CLAUDE),
            "review_of": "T-0001",
            "kind": TaskKind.REVIEW,
        }
    )
    state = run.state.model_copy(
        update={
            "tasks": {
                work.id: TaskRecord(
                    spec=work, status=TaskStatus.VERIFIED, submitted_seq=5, vendor=Vendor.CODEX
                ),
                review.id: TaskRecord(
                    spec=review,
                    status=TaskStatus.READY,
                    submitted_seq=6,
                    attempts=2,
                    failures=2,
                    escalations=1,
                ),
            }
        }
    )
    drafts = [TaskDispatched.model_validate(d.payload) for d in schedule(state, config)]
    (dispatched,) = [d for d in drafts if d.task == "T-0002"]
    assert dispatched.vendor is Vendor.CLAUDE
    assert "opus" in dispatched.model


@pytest.mark.parametrize(
    ("vendor", "alias", "effort"),
    [
        (Vendor.CLAUDE, "sonnet", "medium"),
        (Vendor.CODEX, "sol", "low"),
        (Vendor.AGY, "hydrogen", "medium"),
    ],
)
def test_the_middle_rung_is_below_the_top_for_every_ladder(
    tmp_path: Path, vendor: Vendor, alias: str, effort: str
) -> None:
    """``mid`` and the default ``middle`` start are ``(len - 1) // 2`` (T-060): for claude
    (4 rungs) that is sonnet, not opus."""
    models = load_policy(tmp_path).global_config.vendors[vendor].models
    for routing in (
        RoutingHint(pin_vendor=vendor, min_tier=Tier.MID, max_tier=Tier.MID),
        RoutingHint(pin_vendor=vendor),  # the default start is the middle rung
    ):
        dispatched = _dispatch(tmp_path, kind=TaskKind.IMPLEMENT, routing=routing)
        assert dispatched.vendor is vendor
        assert dispatched.model == models[alias].id
        assert dispatched.effort == effort


def test_a_retried_claude_order_climbs_to_sonnet_and_no_further(tmp_path: Path) -> None:
    """The same order, failed again and again, goes up one rung each time: haiku, then sonnet,
    where the brain guard stops it (T-060)."""
    pinned = RoutingHint(pin_vendor=Vendor.CLAUDE)
    seen = [
        _dispatch(tmp_path, escalations=failures, routing=pinned).model.split("-")[1]
        for failures in (0, 1, 2, 5)
    ]
    assert seen == ["haiku", "sonnet", "sonnet", "sonnet"]


# ---------------------------------------------------------------- what a retry tells (T-072)


def _record(routing: RoutingHint | None = None, *, escalations: int = 0) -> TaskRecord:
    spec = runnable("T-0001").model_copy(
        update={"kind": TaskKind.EXPLORE, "routing": routing or RoutingHint()}
    )
    return TaskRecord(spec=spec, status=TaskStatus.READY, submitted_seq=7, escalations=escalations)


def test_a_retry_without_a_request_says_it_keeps_its_tier(tmp_path: Path) -> None:
    text, escalated = describe_next_route(_record(), load_policy(tmp_path), asked_to_escalate=False)
    assert not escalated
    assert "luna" in text and "No escalation was asked for" in text


def test_an_asked_escalation_names_the_higher_rung(tmp_path: Path) -> None:
    text, escalated = describe_next_route(
        _record(escalations=1), load_policy(tmp_path), asked_to_escalate=True
    )
    assert escalated
    assert "Escalated one rung" in text and "sol" in text


def test_an_escalation_stopped_by_max_tier_says_so_and_how_to_pass_it(tmp_path: Path) -> None:
    text, escalated = describe_next_route(
        _record(RoutingHint(max_tier=Tier.LOW), escalations=1),
        load_policy(tmp_path),
        asked_to_escalate=True,
    )
    assert not escalated
    assert "Not escalated" in text and "max_tier" in text


def test_an_escalation_on_the_top_rung_says_so(tmp_path: Path) -> None:
    text, escalated = describe_next_route(
        _record(escalations=9), load_policy(tmp_path), asked_to_escalate=True
    )
    assert not escalated and "top rung" in text


def test_an_escalation_stopped_by_the_brain_guard_says_so(tmp_path: Path) -> None:
    text, escalated = describe_next_route(
        _record(RoutingHint(pin_vendor=Vendor.CLAUDE), escalations=9),
        load_policy(tmp_path),
        asked_to_escalate=True,
    )
    assert not escalated and "brain guard" in text
