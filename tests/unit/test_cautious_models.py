"""Cautious models and explicit model pins (T-076, 12-11).

The kernel bans no model. The router never picks a cautious one; a work order that pins one needs
``routing.confirm_cautious`` and the user's words, and the words stay in the event.
"""

from pathlib import Path

import pytest
from pydantic import ValidationError

from effects_support import load_policy
from orchestra.kernel.cautious import auto_ladder, refusal_for_submission, resolve_pin
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.model_catalog import model_catalog
from orchestra.kernel.reducers import KernelState, initial_state, replay
from orchestra.kernel.scheduler import describe_next_route, schedule
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BranchCreated,
    MissionActivated,
    MissionCreated,
    TaskDispatched,
    TaskQueued,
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

USER_WORDS = "use Astra for this one"


def spec_of(routing: RoutingHint, task_id: str = "T-0001") -> TaskSpec:
    return TaskSpec(
        id=task_id,
        mission="M-0001",
        branch="B-01",
        kind=TaskKind.IMPLEMENT,
        title="a task",
        objective="do work",
        inputs=TaskInputs(),
        checks=(CheckSpec(name="unit", cmd="pytest -q", timeout_s=60),),
        routing=routing,
        size=TaskSize.S,
    )


def ready_state(spec: TaskSpec) -> KernelState:
    events = [
        commit(draft, seq)
        for seq, draft in enumerate(
            (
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
            ),
            start=1,
        )
    ]
    return replay(events, initial_state())


def dispatch(configs: LoadedConfigs, routing: RoutingHint) -> list[TaskDispatched]:
    state = ready_state(spec_of(routing))
    return [
        TaskDispatched.model_validate(d.payload)
        for d in schedule(state, configs)
        if d.type is EventType.TASK_DISPATCHED
    ]


def held_back(configs: LoadedConfigs, routing: RoutingHint) -> str:
    """The reason the scheduler gives for not placing a work order."""
    drafts = schedule(ready_state(spec_of(routing)), configs)
    assert not any(d.type is EventType.TASK_DISPATCHED for d in drafts)
    return " ".join(str(d.payload.get("reason", "")) for d in drafts)


def with_ladder(configs: LoadedConfigs, vendor: Vendor, rungs: list[str]) -> LoadedConfigs:
    ladders = {**configs.routing.ladders, vendor: tuple(rungs)}
    return configs.model_copy(
        update={"routing": configs.routing.model_copy(update={"ladders": ladders})}
    )


def with_models(configs: LoadedConfigs, vendor: Vendor, **models: tuple[str, int]) -> LoadedConfigs:
    from orchestra.schemas.config import ModelEntry  # noqa: PLC0415

    vendors = dict(configs.global_config.vendors)
    block = vendors[vendor]
    added = {
        alias: ModelEntry(id=model_id, tier=tier) for alias, (model_id, tier) in models.items()
    }
    vendors[vendor] = block.model_copy(update={"models": {**block.models, **added}})
    glob: GlobalConfig = configs.global_config.model_copy(update={"vendors": vendors})
    return configs.model_copy(update={"global_config": glob})


@pytest.fixture
def configs(tmp_path: Path) -> LoadedConfigs:
    return load_policy(tmp_path / "config")


# ---------------------------------------------------------------------------- the router


def test_the_default_ladders_hold_no_cautious_model(configs: LoadedConfigs) -> None:
    for vendor, ladder in configs.routing.ladders.items():
        assert auto_ladder(ladder, configs, vendor) == tuple(ladder)


def test_a_cautious_rung_is_left_out_of_the_ladder_the_router_walks(configs: LoadedConfigs) -> None:
    tuned = with_models(configs, Vendor.CODEX, astra=("gpt-6.2-astra", 3))
    tuned = with_ladder(tuned, Vendor.CODEX, ["luna/low", "sol/high", "astra/high"])
    assert auto_ladder(tuned.routing.ladders[Vendor.CODEX], tuned, Vendor.CODEX) == (
        "luna/low",
        "sol/high",
    )
    # A foundation task starts at the top rung: that is Sol now, never Astra.
    spec = spec_of(RoutingHint(pin_vendor=Vendor.CODEX)).model_copy(update={"foundation": True})
    state = ready_state(spec)
    (drafts,) = (schedule(state, tuned),)
    model = TaskDispatched.model_validate(drafts[0].payload).model
    assert model == "gpt-6.2-sol"
    # ... and the same for a task that asks for the highest tier.
    (top,) = dispatch(tuned, RoutingHint(pin_vendor=Vendor.CODEX, min_tier=Tier.HIGH))
    assert "astra" not in top.model


def test_a_ladder_of_cautious_models_alone_is_explained(configs: LoadedConfigs) -> None:
    tuned = with_models(configs, Vendor.CODEX, astra=("gpt-6.2-astra", 3))
    tuned = with_ladder(tuned, Vendor.CODEX, ["astra/high"])
    state = ready_state(spec_of(RoutingHint(pin_vendor=Vendor.CODEX)))
    assert "cautious" in held_back(tuned, RoutingHint(pin_vendor=Vendor.CODEX))
    text, _ = describe_next_route(state.tasks["T-0001"], tuned, asked_to_escalate=False)
    assert "cautious" in text and "routing.pin_model" in text  # ... and the reason says why


def test_the_catalog_shows_the_ladder_without_the_cautious_rungs(configs: LoadedConfigs) -> None:
    tuned = with_models(configs, Vendor.CODEX, astra=("gpt-6.2-astra", 3))
    tuned = with_ladder(tuned, Vendor.CODEX, ["luna/low", "sol/high", "astra/high"])
    codex = next(v for v in model_catalog(tuned).vendors if v.vendor is Vendor.CODEX)
    assert codex.ladder == ("luna/low", "sol/high")
    assert next(m for m in codex.models if m.alias == "astra").cautious


# ---------------------------------------------------------------------------- explicit pins


def test_a_pin_to_a_cautious_model_is_refused_without_the_users_words(
    configs: LoadedConfigs,
) -> None:
    for name in ("fable", "claude/fable", "FABLE"):
        verdict = resolve_pin(RoutingHint(pin_model=name), configs)
        assert isinstance(verdict, str), name
        assert "is a cautious model" in verdict and "routing.confirm_cautious" in verdict
        assert "user's own words" in verdict
    astra = RoutingHint(pin_vendor=Vendor.CODEX, pin_model="gpt-6.2-astra")
    assert refusal_for_submission(astra, configs) is not None
    assert "is a cautious model" in held_back(configs, astra)  # the scheduler places nothing


def test_a_confirmed_pin_is_dispatched_on_the_model_asked_for_with_the_words_in_the_reason(
    configs: LoadedConfigs,
) -> None:
    routing = RoutingHint(
        pin_vendor=Vendor.CODEX,
        pin_model="gpt-6.2-astra",
        confirm_cautious=True,
        cautious_reason=USER_WORDS,
    )
    assert refusal_for_submission(routing, configs) is None
    (sent,) = dispatch(configs, routing)
    assert (sent.vendor, sent.model) == (Vendor.CODEX, "gpt-6.2-astra")
    assert "tier unknown" in sent.reason and USER_WORDS in sent.reason
    assert "cautious_model_confirmed" in sent.reason

    configured = RoutingHint(pin_model="fable", confirm_cautious=True, cautious_reason=USER_WORDS)
    (fable,) = dispatch(configs, configured)
    assert (fable.vendor, fable.model) == (Vendor.CLAUDE, "fable")  # no brain guard on a pin
    assert "pinned model fable (tier 3)" in fable.reason


def test_a_pin_to_a_model_that_is_not_cautious_needs_no_confirmation(
    configs: LoadedConfigs,
) -> None:
    (sent,) = dispatch(configs, RoutingHint(pin_model="sonnet"))
    assert (sent.vendor, sent.model) == (Vendor.CLAUDE, "claude-sonnet-5-5")
    (unlisted,) = dispatch(configs, RoutingHint(pin_vendor=Vendor.AGY, pin_model="gemini-4-neon"))
    assert (unlisted.vendor, unlisted.model) == (Vendor.AGY, "gemini-4-neon")
    assert "tier unknown" in unlisted.reason  # new to the configuration: dispatched, tier unknown


def test_a_model_the_configuration_does_not_know_needs_its_vendor(configs: LoadedConfigs) -> None:
    verdict = resolve_pin(RoutingHint(pin_model="mystery-1"), configs)
    assert isinstance(verdict, str) and "pin_vendor" in verdict


def test_a_pin_that_names_one_model_of_two_vendors_asks_for_the_vendor(
    configs: LoadedConfigs,
) -> None:
    tuned = with_models(configs, Vendor.AGY, sonnet=("gemini-sonnet", 2))
    verdict = resolve_pin(RoutingHint(pin_model="sonnet"), tuned)
    assert isinstance(verdict, str) and "more than one vendor" in verdict
    assert not isinstance(
        resolve_pin(RoutingHint(pin_model="sonnet", pin_vendor=Vendor.AGY), tuned), str
    )


def test_a_pinned_model_gets_no_fallback_executor(configs: LoadedConfigs) -> None:
    """The user asked for this model: another vendor's model is no substitute."""
    routing = RoutingHint(pin_vendor=Vendor.CODEX, pin_model="luna")
    (sent,) = dispatch(configs, routing)
    assert sent.vendor is Vendor.CODEX and "fallback" not in sent.reason


def test_the_confirmation_needs_the_words_and_the_words_need_the_confirmation() -> None:
    with pytest.raises(ValidationError, match=r"needs routing\.cautious_reason"):
        RoutingHint(pin_model="fable", confirm_cautious=True)
    with pytest.raises(ValidationError, match=r"needs routing\.cautious_reason"):
        RoutingHint(pin_model="fable", confirm_cautious=True, cautious_reason="  ")
    with pytest.raises(ValidationError, match="confirms nothing"):
        RoutingHint(pin_model="fable", cautious_reason=USER_WORDS)


def test_old_work_orders_without_the_new_fields_still_load() -> None:
    hint = RoutingHint.model_validate({"role": "execute", "pin_vendor": "codex"})
    assert hint.pin_model is None and not hint.confirm_cautious and hint.cautious_reason is None


# ---------------------------------------------------------------------------- the words are kept


def test_the_event_keeps_the_words_and_a_replay_shows_them(configs: LoadedConfigs) -> None:
    routing = RoutingHint(
        pin_vendor=Vendor.CODEX,
        pin_model="gpt-6.2-astra",
        confirm_cautious=True,
        cautious_reason=USER_WORDS,
    )
    state = ready_state(spec_of(routing))
    recorded = state.tasks["T-0001"].spec.routing
    assert recorded.confirm_cautious and recorded.cautious_reason == USER_WORDS
    from orchestra.kernel.views import task_summary  # noqa: PLC0415

    summary = task_summary(state.tasks["T-0001"])
    assert (summary.pin_model, summary.confirm_cautious) == ("gpt-6.2-astra", True)
    assert summary.cautious_reason == USER_WORDS


def test_the_morning_report_names_the_cautious_model_and_the_words() -> None:
    from orchestra.kernel.morning_report import _cautious  # noqa: PLC0415  # pyright: ignore[reportPrivateUsage]

    routing = RoutingHint(
        pin_vendor=Vendor.CODEX,
        pin_model="gpt-6.2-astra",
        confirm_cautious=True,
        cautious_reason=USER_WORDS,
    )
    state = ready_state(spec_of(routing))
    text = _cautious(state, "T-0001")
    assert "gpt-6.2-astra" in text and USER_WORDS in text and "谨慎模型" in text
    plain = ready_state(spec_of(RoutingHint(pin_model="sonnet")))
    assert _cautious(plain, "T-0001") == ""
    assert _cautious(plain, "T-9999") == ""
