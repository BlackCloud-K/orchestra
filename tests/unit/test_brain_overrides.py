"""T-075: the reducer's rules for a conversation's own model and effort, and what an old log
means."""

import json

import pytest

from orchestra.kernel.identity import actual_commander
from orchestra.kernel.reducers import RejectCode, replay
from orchestra.kernel.reducers.state import STATE_VERSION, BrainOverride
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, Event
from orchestra.schemas.payloads import (
    BrainConfigured,
    BrainSessionStarted,
    ChatMember,
    ChatThreadCreated,
)

from support import KERNEL, Run

CLAUDE = ChatMember.CLAUDE
CLAUDE_VENDOR = Vendor.CLAUDE


def make() -> Run:
    run = Run()
    run.do(ChatThreadCreated(thread="thread-2", title="two"), mission=None)
    return run


def test_the_state_shape_changed_so_the_version_moved() -> None:
    assert STATE_VERSION >= 35


def test_an_event_with_a_thread_sets_that_conversations_choice_and_not_the_default() -> None:
    run = make()
    run.do(BrainConfigured(member=CLAUDE, model="sonnet", effort="low", thread="thread-2"))
    record = run.state.chat.brains[CLAUDE]
    assert record.overrides == {"thread-2": BrainOverride(model="sonnet", effort="low")}
    assert record.model is None and record.effort is None
    run.do(BrainConfigured(member=CLAUDE, model="haiku", effort="high"))
    record = run.state.chat.brains[CLAUDE]
    assert (record.model, record.effort) == ("haiku", "high")
    assert record.overrides["thread-2"].model == "sonnet"  # the default does not reach it


def test_a_reset_drops_the_choice_and_asks_for_a_thread() -> None:
    run = make()
    run.do(BrainConfigured(member=CLAUDE, model="sonnet", effort="low", thread="thread-2"))
    run.do(
        BrainConfigured(member=CLAUDE, model="opus", effort="high", thread="thread-2", reset=True)
    )
    assert run.state.chat.brains[CLAUDE].overrides == {}
    with pytest.raises(ValueError, match="conversation"):
        BrainConfigured(member=CLAUDE, model="opus", effort="high", reset=True)


def test_a_choice_for_an_unknown_conversation_or_by_a_brain_is_rejected() -> None:
    run = make()
    err = run.reject(BrainConfigured(member=CLAUDE, model="opus", effort="high", thread="thread-9"))
    assert err.code is RejectCode.UNKNOWN_OBJECT
    brain = BrainActor(vendor=CLAUDE_VENDOR, session="s")
    err = run.reject(
        BrainConfigured(member=CLAUDE, model="opus", effort="high", thread="thread-2"), actor=brain
    )
    assert err.code is RejectCode.NOT_AUTHORIZED


def test_a_log_from_before_conversations_had_choices_replays_as_the_default() -> None:
    run = make()
    run.do(BrainConfigured(member=CLAUDE, model="sonnet", effort="low"))
    old: list[Event] = []
    for event in run.events:
        keep = {"thread", "reset"} if event.type.value == "brain.configured" else set[str]()
        payload = {k: v for k, v in event.payload.items() if k not in keep}
        old.append(event.model_copy(update={"payload": payload}))
    configured = next(e for e in old if e.type.value == "brain.configured")
    assert "thread" not in json.dumps(configured.payload)
    record = replay(old).chat.brains[CLAUDE]
    assert (record.model, record.effort, record.overrides) == ("sonnet", "low", {})


def test_a_new_mission_is_commanded_with_the_model_its_conversation_runs_on() -> None:
    run = make()
    run.do(BrainConfigured(member=CLAUDE, model="haiku", effort="low", thread="thread-2"))
    run.do(BrainConfigured(member=CLAUDE, model="opus", effort="high"))
    run.do(
        BrainSessionStarted(
            member=CLAUDE,
            session_id="s-1",
            thread="thread-2",
            model="haiku",
            effort="low",
            instructions="v",
        ),
        actor=KERNEL,
    )
    found = actual_commander(run.state, BrainActor(vendor=CLAUDE_VENDOR, session="s-1"))
    assert found is not None and found.model == "haiku"
