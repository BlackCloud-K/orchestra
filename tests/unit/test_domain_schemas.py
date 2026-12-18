"""Domain documents (architecture.md 4.4, 4.5, 4.7, DEC-01) and typed payloads (4.3)."""

import copy
import json

import pytest
from pydantic import JsonValue, ValidationError

from orchestra.schemas.common import Vendor
from orchestra.schemas.decision import DecisionRecord, render_markdown
from orchestra.schemas.events import EventType, KernelActor
from orchestra.schemas.mission import Budget, MissionSpec
from orchestra.schemas.payloads import (
    PAYLOAD_TYPES,
    UNTYPED_EVENT_TYPES,
    DecisionSuperseded,
    Disposition,
    MissionActivated,
    TaskQueued,
    UserConsent,
    parse_payload,
    typed_draft,
)
from orchestra.schemas.report import WorkerReport
from orchestra.schemas.spec import ReviewPolicy, SupersedeAction, TaskSpec

from support import decision

SPEC_EXAMPLE: dict[str, JsonValue] = {  # architecture.md 4.4, verbatim apart from the text
    "id": "T-0042",
    "mission": "M-0001",
    "branch": "B-01",
    "from_decision": {"id": "D-0007", "version": 2},
    "kind": "implement",
    "foundation": False,
    "title": "Add a cache to the data loader",
    "objective": "Loading the same file twice reads it once",
    "inputs": {"files": ["src/data/loader.py"], "upstream": ["T-0039"]},
    "constraints": {
        "paths_allowed": ["src/data/**", "tests/data/**"],
        "max_minutes": 90,
        "network": False,
        "extra_writable": [],
    },
    "checks": [{"name": "unit", "cmd": "pytest tests/data -q", "timeout_s": 600, "expect_exit": 0}],
    "routing": {"role": "execute", "pin_vendor": None, "min_tier": None},
    "size": "M",
    "continue_from": None,
    "review": "required",
    "on_superseded": "finish",
    "on_job_done": None,
    "idempotent": True,
    "declares": {"deletes_data": False, "external_ops": False},
}

REPORT_EXAMPLE: dict[str, JsonValue] = {  # architecture.md 4.5
    "task": "T-0042",
    "summary": "Added an LRU cache keyed by path and mtime",
    "files_changed": ["src/data/loader.py", "tests/data/test_cache.py"],
    "commands_run": ["pytest tests/data -q"],
    "self_check": {"passed": True, "notes": "all green"},
    "confidence": "high",
    "questions": [],
    "findings": ["upstream X raises on empty input; not changed, suggest a separate task"],
    "metrics": {},
    "attempt_log": "attempt.md",
}

# architecture.md 4.7, as a YAML loader would hand it over (no YAML library is a dependency)
MISSION_EXAMPLE: dict[str, JsonValue] = {
    "id": "M-0001",
    "title": "Reproduce and improve the baseline on dataset X",
    "profile": ["research"],
    "mode": "explore",
    "commander": {"brain": "claude", "model": "opus"},
    "goal": "Beat the published baseline",
    "success_criteria": ["val_acc above the paper's number"],
    "primary_metric": {"name": "val_acc", "direction": "max"},
    "metrics": ["val_acc", "train_time"],
    "budget": {"claude_weekly_pct": 30, "codex_weekly_pct": 50, "agy_weekly_pct": 40},
    "overrides": {"night_budget_pct": 15},
}

DECISION_EXAMPLE: dict[str, JsonValue] = {  # DEC-01
    "id": "D-0007",
    "version": 2,
    "mission": "M-0001",
    "level": "L2",
    "title": "Cache in the loader instead of preprocessing",
    "rationale": "Preprocessing doubles disk use",
    "alternatives": [{"title": "Preprocess once", "why_not": "disk"}],
    "advisors": [
        {
            "advisor": "agy",
            "position": "agree",
            "changed": True,
            "persuaded_by": "disk measurements",
        }
    ],
    "resolution": "user",
    "supersedes": {"id": "D-0007", "version": 1},
    "approval_qa": [{"question": "Switch to caching?", "answer": "Yes, switch."}],
}


def without(data: dict[str, JsonValue], key: str) -> dict[str, JsonValue]:
    out = copy.deepcopy(data)
    del out[key]
    return out


def with_(data: dict[str, JsonValue], **changes: JsonValue) -> dict[str, JsonValue]:
    out = copy.deepcopy(data)
    out.update(changes)
    return out


# ---------------------------------------------------------------------------- spec.json


def test_spec_example_validates_and_round_trips() -> None:
    spec = TaskSpec.model_validate(SPEC_EXAMPLE)
    assert spec.from_decision is not None
    assert str(spec.from_decision) == "D-0007 v2"
    assert TaskSpec.model_validate_json(spec.model_dump_json()) == spec
    # WP2.8 added review_of/fix_of, T-043 max_tier, T-071 self_run T-076 the cautious-model
    # pin fields and T-077 the effort; they default to off.
    routing = SPEC_EXAMPLE["routing"]
    assert isinstance(routing, dict)
    assert json.loads(spec.model_dump_json()) == {
        **SPEC_EXAMPLE,
        "routing": {
            **routing,
            "max_tier": None,
            "self_run": False,
            "pin_model": None,
            "effort": None,
            "confirm_cautious": False,
            "cautious_reason": None,
        },
        "review_of": None,
        "fix_of": None,
    }


@pytest.mark.parametrize("field", ["id", "mission", "branch", "kind", "title", "objective", "size"])
def test_spec_missing_required_field_is_named(field: str) -> None:
    with pytest.raises(ValidationError) as info:
        TaskSpec.model_validate(without(SPEC_EXAMPLE, field))
    assert field in str(info.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "T-42"},
        {"mission": "mission-1"},
        {"kind": "build"},
        {"size": "XL"},
        {"title": "   "},
        {"extra": 1},
        {"checks": [{"name": "u", "cmd": "x", "timeout_s": 0}]},
        {"checks": [{"name": "bad name", "cmd": "x", "timeout_s": 5}]},
        {"inputs": {"upstream": ["T-0039", "T-0039"]}},
        {"inputs": {"upstream": ["T-0042"]}},
        {"continue_from": "T-0042"},
        {"constraints": {"max_minutes": 0}},
        {"routing": {"role": "Execute!"}},
        {"routing": {"pin_vendor": "openai"}},
        {"on_job_done": {"action": "dispatch"}},
        {"on_job_done": {"action": "notify", "task": "T-0050"}},
        {"on_superseded": "pause"},
    ],
)
def test_spec_malformed_values_are_rejected(changes: dict[str, JsonValue]) -> None:
    with pytest.raises(ValidationError):
        TaskSpec.model_validate(with_(SPEC_EXAMPLE, **changes))


def test_spec_check_names_must_be_unique() -> None:
    check: JsonValue = {"name": "unit", "cmd": "x", "timeout_s": 5}
    with pytest.raises(ValidationError, match="unique name"):
        TaskSpec.model_validate(with_(SPEC_EXAMPLE, checks=[check, check]))


def test_implementation_needs_a_check_and_uncheckable_work_needs_none() -> None:
    with pytest.raises(ValidationError, match="at least one check"):
        TaskSpec.model_validate(with_(SPEC_EXAMPLE, checks=[]))
    # Since T-063 uncheckable work is no longer sent to review, whatever its review policy is.
    for policy in ("none", "auto", "required"):
        research = TaskSpec.model_validate(
            with_(SPEC_EXAMPLE, kind="research", checks=[], review=policy)
        )
        assert research.review.value == policy


def test_spec_defaults() -> None:
    minimal = {k: SPEC_EXAMPLE[k] for k in ("id", "mission", "branch", "kind", "title", "size")}
    spec = TaskSpec.model_validate({**minimal, "objective": "x", "checks": SPEC_EXAMPLE["checks"]})
    assert spec.review is ReviewPolicy.AUTO
    assert spec.on_superseded is SupersedeAction.FINISH
    assert spec.constraints.max_minutes == 90
    assert spec.from_decision is None


def test_on_job_done_dispatch_names_the_follow_up() -> None:
    spec = TaskSpec.model_validate(
        with_(SPEC_EXAMPLE, on_job_done={"action": "dispatch", "task": "T-0050"})
    )
    assert spec.on_job_done is not None
    assert spec.on_job_done.task == "T-0050"


# ---------------------------------------------------------------------------- report.json


def test_report_example_validates() -> None:
    report = WorkerReport.model_validate(REPORT_EXAMPLE)
    assert WorkerReport.model_validate_json(report.model_dump_json()) == report


@pytest.mark.parametrize("field", ["task", "summary", "self_check", "confidence"])
def test_report_missing_required_field(field: str) -> None:
    with pytest.raises(ValidationError) as info:
        WorkerReport.model_validate(without(REPORT_EXAMPLE, field))
    assert field in str(info.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"confidence": "very"},
        {"task": "T-1"},
        {"summary": ""},
        {"questions": [""]},
        {"self_check": {"notes": "x"}},
        {"surprise": True},
    ],
)
def test_report_malformed_values_are_rejected(changes: dict[str, JsonValue]) -> None:
    with pytest.raises(ValidationError):
        WorkerReport.model_validate(with_(REPORT_EXAMPLE, **changes))


# ---------------------------------------------------------------------------- mission.yaml


def test_mission_example_validates() -> None:
    spec = MissionSpec.model_validate(MISSION_EXAMPLE)
    assert spec.budget.for_vendor(Vendor.CODEX) == 50
    assert spec.budget.for_vendor(Vendor.CLAUDE) == 30
    assert spec.budget.for_vendor(Vendor.AGY) == 40
    assert MissionSpec.model_validate_json(spec.model_dump_json()) == spec


@pytest.mark.parametrize("field", ["id", "title", "mode", "goal", "success_criteria", "budget"])
def test_mission_missing_required_field(field: str) -> None:
    with pytest.raises(ValidationError) as info:
        MissionSpec.model_validate(without(MISSION_EXAMPLE, field))
    assert field in str(info.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"mode": "turbo"},
        {"success_criteria": []},
        {"commander": {"brain": "gemini", "model": "sol"}},
        {"budget": {"claude_weekly_pct": 101, "codex_weekly_pct": 0, "agy_weekly_pct": 0}},
        {"budget": {"claude_weekly_pct": 1, "codex_weekly_pct": 1}},
        {"budget": {"claude_pct": 1, "codex_weekly_pct": 1, "agy_weekly_pct": 1}},
        {"primary_metric": {"name": "loss", "direction": "min"}},
        {"primary_metric": {"name": "val_acc", "direction": "up"}},
        {"metrics": ["val_acc", "val_acc"]},
        {"profile": ["art"]},
        {"unknown": 1},
    ],
)
def test_mission_malformed_values_are_rejected(changes: dict[str, JsonValue]) -> None:
    with pytest.raises(ValidationError):
        MissionSpec.model_validate(with_(MISSION_EXAMPLE, **changes))


def test_budget_keys_match_the_vendor_enum() -> None:
    assert set(Budget.model_fields) == {f"{v.value}_weekly_pct" for v in Vendor}


# ---------------------------------------------------------------------------- decisions


def test_decision_example_validates_and_renders() -> None:
    record = DecisionRecord.model_validate(DECISION_EXAMPLE)
    text = render_markdown(record)
    assert text.startswith("# D-0007 v2: Cache in the loader instead of preprocessing\n")
    for fragment in (
        "Supersedes: D-0007 v1",
        "- Preprocess once: disk",
        "agy: agree (changed position; persuaded by: disk measurements)",
        "> Q: Switch to caching?",
        "> A: Yes, switch.",
    ):
        assert fragment in text


def test_minimal_decision_renders_without_optional_sections() -> None:
    text = render_markdown(decision())
    assert "## Alternatives" not in text
    assert "Supersedes" not in text
    assert text.endswith("because\n")


@pytest.mark.parametrize("field", ["id", "mission", "level", "title", "rationale", "resolution"])
def test_decision_missing_required_field(field: str) -> None:
    with pytest.raises(ValidationError) as info:
        DecisionRecord.model_validate(without(DECISION_EXAMPLE, field))
    assert field in str(info.value)


@pytest.mark.parametrize(
    "changes",
    [
        {"level": "L4"},
        {"resolution": "vote"},
        {"version": 0},
        {"supersedes": None},  # v2 must name what it supersedes
        {"supersedes": {"id": "D-0007", "version": 3}},
        {"supersedes": {"id": "D-0001", "version": 1}},  # a new id starts at v1
        {"advisors": [{"advisor": "agy", "position": "agree", "changed": True}]},
        {"id": "D-7"},
    ],
)
def test_decision_malformed_values_are_rejected(changes: dict[str, JsonValue]) -> None:
    with pytest.raises(ValidationError):
        DecisionRecord.model_validate(with_(DECISION_EXAMPLE, **changes))


def test_a_new_decision_may_supersede_another() -> None:
    record = DecisionRecord.model_validate(with_(DECISION_EXAMPLE, id="D-0009", version=1))
    assert record.ref.id == "D-0009"


# ---------------------------------------------------------------------------- payloads


def test_registry_matches_the_catalog() -> None:
    for event_type, model in PAYLOAD_TYPES.items():
        assert model.event_type is event_type
    assert set(PAYLOAD_TYPES) | UNTYPED_EVENT_TYPES == set(EventType)
    assert EventType.TASK_REJECTED in PAYLOAD_TYPES
    assert EventType.TIMER_FIRED in UNTYPED_EVENT_TYPES
    # WP4.5 typed the chat events.
    assert {EventType.CHAT_MESSAGE, EventType.CHAT_REVEALED} <= set(PAYLOAD_TYPES)
    # WP2.5 typed the quota events.
    assert {EventType.QUOTA_SNAPSHOT, EventType.VENDOR_PAUSED, EventType.VENDOR_RESUMED} <= set(
        PAYLOAD_TYPES
    )


def test_parse_payload() -> None:
    assert parse_payload(EventType.TIMER_FIRED, {"anything": [1, 2]}) is None
    assert parse_payload(EventType.TASK_QUEUED, {"task": "T-0001"}) == TaskQueued(task="T-0001")
    with pytest.raises(ValidationError):
        parse_payload(EventType.TASK_QUEUED, {"task": "T-0001", "extra": 1})


def test_typed_draft_fills_the_envelope() -> None:
    draft = typed_draft(MissionActivated(), actor=KernelActor(), mission="M-0001")
    assert draft.type is EventType.MISSION_ACTIVATED
    assert draft.payload == {}
    assert draft.mission == "M-0001"


def test_native_consent_needs_both_texts() -> None:
    with pytest.raises(ValidationError, match="verbatim"):
        UserConsent.model_validate({"channel": "native", "question": "ok?", "answer": " "})
    UserConsent.model_validate({"channel": "native", "question": "ok?", "answer": "yes"})
    UserConsent.model_validate({"channel": "console"})


def test_supersede_payload_shape() -> None:
    old = decision().ref
    with pytest.raises(ValidationError, match="supersedes"):
        DecisionSuperseded(record=decision("D-0002"))
    stop = Disposition(task="T-0001", action=SupersedeAction.STOP)
    with pytest.raises(ValidationError, match="twice"):
        DecisionSuperseded(record=decision("D-0001", 2, supersedes=old), dispositions=(stop, stop))
    assert DecisionSuperseded(record=decision("D-0001", 2, supersedes=old)).old == old
