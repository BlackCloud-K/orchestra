"""T-093: the pure rules of personal requests: ids, keys, models, visibility, outcomes."""

from datetime import UTC, datetime
from typing import Any

import pytest

from orchestra.kernel.personal_asks import (
    AskError,
    ModelLookup,
    TurnOutcome,
    answer_of,
    can_see,
    classify_denied,
    denial_kind,
    input_hash,
    judge,
    next_ask_ids,
    public_denied,
    resolve_model,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.models import ModelOption
from orchestra.schemas.personal import (
    AskDefaults,
    AskRequest,
    AskSource,
    AskStatus,
    DefaultModelChoice,
    DeniedAction,
    ModelReport,
)

NOW = datetime(2026, 1, 1, tzinfo=UTC)
SOL = ModelOption(key="sol", id="gpt-6.2-sol", name="Sol")
BIG = ModelOption(key="big", id="gpt-big", name="Big", cautious=True)


def defaults(model: str, *, confirmed: bool = False) -> AskDefaults:
    choice = DefaultModelChoice(model=model, cautious_confirmed=confirmed, set_at=NOW)
    return AskDefaults(default_models={Vendor.CODEX: choice})


def test_ids_follow_the_highest_one() -> None:
    assert next_ask_ids([], 2) == ("Q-001", "Q-002")
    assert next_ask_ids(["Q-009", "Q-1000", "bogus"], 1) == ("Q-1001",)


def test_the_input_hash_ignores_the_wait_but_not_the_message() -> None:
    a = AskRequest(target=Vendor.CODEX, prompt="x", wait_seconds=0)
    b = AskRequest(target=Vendor.CODEX, prompt="x", wait_seconds=50)
    c = AskRequest(target=Vendor.CODEX, prompt="y")
    assert input_hash(a, "/w") == input_hash(b, "/w")
    assert input_hash(a, "/w") != input_hash(c, "/w")
    assert input_hash(a, "/w") != input_hash(a, "/v")


def test_a_named_model_resolves_through_the_directory_or_stays_as_named() -> None:
    lookup = {"sol": ModelLookup(SOL), "nope": ModelLookup(None)}
    assert resolve_model(Vendor.CODEX, "sol", AskDefaults(), lookup) == ModelReport(
        requested="sol", resolved="gpt-6.2-sol"
    )
    assert resolve_model(Vendor.CODEX, "nope", AskDefaults(), lookup).resolved == "nope"
    assert resolve_model(Vendor.CODEX, "raw", AskDefaults(), {}).resolved == "raw"


def test_the_saved_default_is_used_or_refused_never_replaced() -> None:
    assert resolve_model(Vendor.CODEX, None, AskDefaults(), {}) == ModelReport()
    used = resolve_model(Vendor.CODEX, None, defaults("sol"), {"sol": ModelLookup(SOL)})
    assert used == ModelReport(resolved="gpt-6.2-sol")
    assert resolve_model(Vendor.CODEX, None, defaults("sol"), {}).resolved == "sol"
    with pytest.raises(AskError, match="not among its models"):
        resolve_model(Vendor.CODEX, None, defaults("gone"), {"gone": ModelLookup(None)})
    with pytest.raises(AskError, match="cautious"):
        resolve_model(Vendor.CODEX, None, defaults("big"), {"big": ModelLookup(BIG)})
    confirmed = defaults("big", confirmed=True)
    assert resolve_model(Vendor.CODEX, None, confirmed, {"big": ModelLookup(BIG)}).resolved == (
        "gpt-big"
    )


def test_mcp_callers_see_their_own_session_only() -> None:
    mine = AskSource(entry="mcp", vendor=Vendor.CODEX, session="s")
    assert can_see(mine, mine)
    assert can_see(mine, AskSource(entry="cli"))
    assert not can_see(mine, AskSource(entry="mcp", vendor=Vendor.CODEX, session="t"))
    assert not can_see(mine, AskSource(entry="mcp", vendor=Vendor.CODEX))
    assert not can_see(AskSource(entry="cli"), mine)
    nobody = AskSource(entry="mcp", vendor=Vendor.CODEX)
    assert not can_see(nobody, nobody)


def test_the_log_keeps_the_kind_of_a_refused_action_only() -> None:
    full = (DeniedAction(action="command: rm -rf C:/secret", reason="r"), DeniedAction(action=":"))
    assert [d.action for d in public_denied(full)] == ["command", "action"]


@pytest.mark.parametrize(
    ("outcome", "status"),
    [
        (TurnOutcome("completed", text="ok", denied=(DeniedAction(action="x"),)), "succeeded"),
        (TurnOutcome("completed", produced=True, denied=(DeniedAction(action="x"),)), "partial"),
        (TurnOutcome("completed", denied=(DeniedAction(action="x"),)), "failed"),
        (TurnOutcome("completed", text=" "), "failed"),
        (TurnOutcome("lost", text="half"), "interrupted"),
        (TurnOutcome("cancelled"), "cancelled"),
        (TurnOutcome("error", rate_limited=True), "failed"),
        (TurnOutcome("start_failed"), "failed"),
        (TurnOutcome("error", model_not_found=True), "failed"),
        (TurnOutcome("error", produced=True), "partial"),
        (TurnOutcome("error", rate_limited=True, produced=True), "partial"),
        (TurnOutcome("error", process_ended=True), "failed"),
        (TurnOutcome("error", process_ended=True, produced=True), "partial"),
        (TurnOutcome("timed_out", limit_minutes=90), "failed"),
        (TurnOutcome("timed_out", produced=True), "partial"),
        (TurnOutcome("unsent"), "interrupted"),
    ],
)
def test_outcomes(outcome: TurnOutcome, status: str) -> None:
    verdict = judge(outcome, "m")
    assert verdict.status is AskStatus(status)
    if verdict.status is not AskStatus.SUCCEEDED:
        assert verdict.reason
        assert verdict.hint


def test_an_answer_with_refusals_succeeds_but_says_what_to_check() -> None:
    refused = TurnOutcome("completed", text="could not", denied=(DeniedAction(action="Write: a"),))
    verdict = judge(refused, None)
    assert verdict.status is AskStatus.SUCCEEDED
    assert verdict.reason
    assert verdict.hint
    assert "refused" in verdict.hint
    clean = judge(TurnOutcome("completed", text="ok"), None)
    assert clean.reason is None
    assert clean.hint is None


def test_an_early_end_keeps_what_was_said_and_names_its_cause() -> None:
    crashed = TurnOutcome("error", produced=True, said="half", process_ended=True)
    verdict = judge(crashed, None)
    assert verdict.reason is not None
    assert "ended unexpectedly" in verdict.reason
    assert answer_of(crashed, verdict) == "half"
    timed = TurnOutcome("timed_out", limit_minutes=90)
    verdict = judge(timed, None)
    assert verdict.reason is not None
    assert "time limit of 90 minutes" in verdict.reason
    assert verdict.hint is not None
    assert "task_max_minutes" in verdict.hint
    lost = TurnOutcome("lost", produced=True, said="half")
    assert answer_of(lost, judge(lost, None)) is None  # unknown: nothing is presented as done
    refused = TurnOutcome(
        "completed", produced=True, said="notes", denied=(DeniedAction(action="x"),)
    )
    assert answer_of(refused, judge(refused, None)) is None


# -- refusals by kind and continuations (T-106)


def test_refusals_are_classified_by_the_driver_that_refused_them() -> None:
    raw = (DeniedAction(action="command: x"), DeniedAction(action="y", kind="policy"))
    assert [d.kind for d in classify_denied(Vendor.CODEX, raw)] == ["no_approval", "policy"]
    assert [d.kind for d in classify_denied(Vendor.AGY, raw[:1])] == ["no_approval"]
    assert [d.kind for d in classify_denied(Vendor.CLAUDE, raw[:1])] == ["policy"]
    assert denial_kind(classify_denied(Vendor.AGY, raw[:1])) == "no_approval"
    assert denial_kind(raw) == "policy"  # mixed, or an older record without a kind: stricter
    assert [d.kind for d in public_denied(classify_denied(Vendor.AGY, raw))] == [
        "no_approval",
        "policy",
    ]


@pytest.mark.parametrize("ended", ["answered", "produced", "nothing"])
def test_the_hint_after_refusals_depends_on_their_kind(ended: str) -> None:
    fields: dict[str, Any] = {
        "answered": {"text": "did 1 and 3"},
        "produced": {"produced": True},
        "nothing": {},
    }[ended]
    hints: dict[str, str] = {}
    for kind in ("no_approval", "policy"):
        denied = (DeniedAction(action="command: x", kind=kind),)
        verdict = judge(TurnOutcome("completed", denied=denied, **fields), None, ask_id="Q-7")
        assert verdict.hint is not None
        assert verdict.reason is not None
        assert "yourself" not in verdict.hint
        assert 'continue_from="Q-7"' in verdict.hint
        hints[kind] = verdict.hint
    assert "within your own permissions" in hints["no_approval"]
    assert "Do not carry them out" in hints["policy"]
    assert "get round" in hints["policy"]
    assert "within your own permissions" not in hints["policy"]
    assert len(hints["no_approval"]) < 300
    assert len(hints["policy"]) < 300


def test_a_session_that_could_not_be_resumed_never_says_it_was_opened() -> None:
    verdict = judge(TurnOutcome("start_failed"), None, resumed=True)
    assert verdict.status is AskStatus.FAILED
    assert verdict.reason is not None
    assert "could not be resumed" in verdict.reason
    assert verdict.hint is not None
    assert "without continue_from" in verdict.hint
    assert "could not be resumed" not in (judge(TurnOutcome("start_failed"), None).reason or "")


def test_the_input_hash_counts_a_continuation_only_when_given() -> None:
    plain = AskRequest(target=Vendor.CODEX, prompt="p")
    assert input_hash(plain, "C:/w") == input_hash(plain.model_copy(), "C:/w")
    first = AskRequest(continue_from="Q-1", prompt="p")
    second = AskRequest(continue_from="Q-2", prompt="p")
    assert input_hash(first, "") != input_hash(second, "")
    assert input_hash(first, "") != input_hash(AskRequest(target=Vendor.CODEX, prompt="p"), "")


def test_a_continuation_request_may_omit_its_target_but_a_fresh_one_may_not() -> None:
    assert AskRequest(continue_from="Q-1", prompt="p").vendors() == ()
    with pytest.raises(ValueError, match="target"):
        AskRequest(prompt="p")
    with pytest.raises(ValueError, match="continue_from"):
        AskRequest.model_validate(
            {"continue_from": "Q-1", "prompt": "p", "targets": ["codex", "agy"]}
        )
