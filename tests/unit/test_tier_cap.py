"""Tests for routing.max_tier cap and dispatch reason (Part 2 of T-043)."""

from pathlib import Path

import pytest
from pydantic import ValidationError

from effects_support import load_policy
from orchestra.kernel.reducers import KernelState, initial_state, replay
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.scheduler import schedule
from orchestra.mcp.tools import TOOL_SPECS
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BranchCreated,
    MissionActivated,
    MissionCreated,
    TaskDispatched,
    TaskQueued,
    TaskReady,
    TaskSubmitted,
    typed_draft,
)
from orchestra.schemas.spec import (
    CheckSpec,
    RoutingHint,
    TaskInputs,
    TaskKind,
    TaskSize,
    TaskSpec,
    Tier,
)

from support import commit, mission_spec


def _implement_spec(
    task_id: str = "T-0001",
    *,
    pin_vendor: Vendor | None = Vendor.CLAUDE,
    min_tier: Tier | None = None,
    max_tier: Tier | None = None,
    foundation: bool = False,
) -> TaskSpec:
    return TaskSpec(
        id=task_id,
        mission="M-0001",
        branch="B-01",
        kind=TaskKind.IMPLEMENT,
        foundation=foundation,
        title=f"task {task_id}",
        objective="do work",
        inputs=TaskInputs(),
        checks=(CheckSpec(name="unit", cmd="pytest -q", timeout_s=60),),
        routing=RoutingHint(
            role="execute",
            pin_vendor=pin_vendor,
            min_tier=min_tier,
            max_tier=max_tier,
        ),
        size=TaskSize.S,
    )


def _ready_state(spec: TaskSpec) -> tuple[KernelState, list[Event]]:
    seq = 1
    events: list[Event] = []
    for draft in (
        typed_draft(
            MissionCreated(spec=mission_spec()),
            actor=UserActor(entry="cli"),
            mission="M-0001",
        ),
        typed_draft(MissionActivated(), actor=UserActor(entry="cli"), mission="M-0001"),
        typed_draft(
            BranchCreated(title="main"),
            actor=UserActor(entry="cli"),
            mission="M-0001",
            branch="B-01",
        ),
        typed_draft(
            TaskSubmitted(spec=spec),
            actor=UserActor(entry="cli"),
            mission="M-0001",
            branch="B-01",
        ),
        typed_draft(
            TaskQueued(task=spec.id),
            actor=KernelActor(),
            mission="M-0001",
            branch="B-01",
        ),
    ):
        events.append(commit(draft, seq))
        seq += 1
    return replay(events, initial_state()), events


def test_min_tier_above_max_tier_rejected() -> None:
    with pytest.raises(ValidationError, match="lower min_tier or raise max_tier"):
        RoutingHint(pin_vendor=Vendor.CLAUDE, min_tier=Tier.HIGH, max_tier=Tier.LOW)
    with pytest.raises(ValidationError, match="cannot be higher than"):
        RoutingHint(min_tier=Tier.MID, max_tier=Tier.LOW)


def test_max_tier_low_selects_haiku_for_claude(tmp_path: Path) -> None:
    configs = load_policy(tmp_path / "config")

    # min_tier=low alone still starts at the middle rung, which is sonnet (T-060)
    spec_min_only = _implement_spec("T-0001", min_tier=Tier.LOW, max_tier=None)
    state_min, _ = _ready_state(spec_min_only)
    drafts_min = schedule(state_min, configs)
    assert len(drafts_min) == 1
    dispatched_min = TaskDispatched.model_validate(drafts_min[0].payload)
    assert "sonnet" in dispatched_min.model
    assert "brain_guard" not in dispatched_min.reason
    assert "min_tier=low (no raise)" in dispatched_min.reason
    assert "max_tier=none" in dispatched_min.reason

    # min_tier=low + max_tier=low caps to bottom rung (haiku)
    spec_capped = _implement_spec("T-0002", min_tier=Tier.LOW, max_tier=Tier.LOW)
    state_capped, _ = _ready_state(spec_capped)
    drafts_capped = schedule(state_capped, configs)
    assert len(drafts_capped) == 1
    dispatched_capped = TaskDispatched.model_validate(drafts_capped[0].payload)
    assert "haiku" in dispatched_capped.model
    assert "max_tier=low (capped to rung 0)" in dispatched_capped.reason


def test_foundation_and_retry_respect_max_tier(tmp_path: Path) -> None:
    configs = load_policy(tmp_path / "config")
    spec = _implement_spec("T-0001", min_tier=None, max_tier=Tier.MID, foundation=True)
    state, events = _ready_state(spec)

    # First dispatch: foundation starts at top (rung 3); the brain guard holds a claude executor
    # at sonnet (rung 1), so the mid cap (rung 2) is not reached (RTE-05)
    drafts1 = schedule(state, configs)
    assert len(drafts1) == 1
    d1 = TaskDispatched.model_validate(drafts1[0].payload)
    assert "sonnet" in d1.model
    assert d1.effort == "medium"
    assert "max_tier=mid (within cap)" in d1.reason

    # Simulate failure/interrupt and retry: still capped to mid
    events.append(commit(drafts1[0], len(events) + 1))
    events.append(
        commit(
            typed_draft(
                TaskReady(task="T-0001", reason="retry"),
                actor=UserActor(entry="cli"),
                mission="M-0001",
                branch="B-01",
            ),
            len(events) + 1,
        )
    )
    # Use a fresh ready task with attempts > 0 to verify retry routing never exceeds max_tier
    state2 = replay(events[:-1], initial_state())
    rec = state2.tasks["T-0001"].model_copy(update={"status": TaskStatus.READY})
    state_retry = state2.model_copy(update={"tasks": {**state2.tasks, "T-0001": rec}})
    drafts2 = schedule(state_retry, configs)
    assert len(drafts2) == 1
    d2 = TaskDispatched.model_validate(drafts2[0].payload)
    assert "sonnet" in d2.model
    assert d2.effort == "medium"


def test_old_event_without_max_tier_replays_as_uncapped() -> None:
    raw_spec = {
        "id": "T-0001",
        "mission": "M-0001",
        "branch": "B-01",
        "kind": "implement",
        "title": "old task",
        "objective": "legacy event",
        "checks": [{"name": "unit", "cmd": "pytest -q", "timeout_s": 60}],
        "routing": {"role": "execute", "pin_vendor": "claude", "min_tier": "low"},
        "size": "S",
    }
    parsed = TaskSpec.model_validate(raw_spec)
    assert parsed.routing.max_tier is None


def test_task_dispatch_tool_description_explains_tier_bounds() -> None:
    tool = next(spec for spec in TOOL_SPECS if spec.name == "task_dispatch")
    assert "min_tier" in tool.description
    assert "max_tier" in tool.description
    assert "routing.yaml" in tool.description
