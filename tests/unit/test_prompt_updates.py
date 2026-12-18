"""T-050: the prompts and tool texts for ending a mission and for "new mission" requests."""

from dataclasses import replace
from pathlib import Path

import pytest

from orchestra.kernel import brain_version
from orchestra.kernel.brains import INSTRUCTIONS
from orchestra.mcp.tools import TOOLS_BY_NAME

SKILL = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "orchestra"
    / "defaults"
    / "skills"
    / "orchestra-commander"
    / "SKILL.md"
)


def test_a_non_commander_opens_the_approval_and_then_asks_the_user_in_chat() -> None:
    """T-064: an approval is only the user's yes, so the user is always asked in the chat and
    nothing says where else to click."""
    text = INSTRUCTIONS.replace("\\\n", "")
    assert 'do what its "Next step" says' in text  # the rule lives in the preview's output
    assert "ask the user as above" in text
    skill = SKILL.read_text(encoding="utf-8")
    assert "it opens an approval, then ask the user" in skill.replace("\n", " ")
    description = TOOLS_BY_NAME["mission_complete"].description
    assert "ask the user in chat, then approval_record" in description


def test_nobody_is_asked_whether_to_mark_the_mission_completed() -> None:
    text = INSTRUCTIONS.replace("\\\n", "")
    assert "never ask whether to mark the mission completed" in text
    skill = SKILL.read_text(encoding="utf-8")
    assert "Never\nask whether to mark the mission completed" in skill
    assert "only after the user agreed" not in TOOLS_BY_NAME["mission_complete"].description


def test_a_new_mission_request_is_a_mission_not_an_order() -> None:
    text = INSTRUCTIONS.replace("\\\n", "")
    assert "新建任务" in text and "mission_propose" in text
    assert "新建任务" in TOOLS_BY_NAME["mission_propose"].description
    assert "新建任务" in SKILL.read_text(encoding="utf-8")


def test_the_proposal_tool_no_longer_takes_a_commander() -> None:
    properties = TOOLS_BY_NAME["mission_propose"].input_schema["properties"]
    assert "commander" not in properties


def test_the_instruction_version_follows_instructions_skill_and_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base = brain_version.instructions_version(INSTRUCTIONS)
    assert base == brain_version.instructions_version(INSTRUCTIONS)  # stable
    assert base != brain_version.instructions_version(INSTRUCTIONS + " more")
    monkeypatch.setattr(brain_version, "commander_skill_text", lambda: "other skill")
    assert brain_version.instructions_version(INSTRUCTIONS) != base
    monkeypatch.undo()
    spec = TOOLS_BY_NAME["task_cancel"]
    changed = tuple(
        replace(s, description=s.description + "!") if s.name == spec.name else s
        for s in brain_version.TOOL_SPECS
    )
    monkeypatch.setattr(brain_version, "TOOL_SPECS", changed)
    assert brain_version.instructions_version(INSTRUCTIONS) != base


def test_the_prompts_say_plan_in_chat_then_ask_then_retry_instead_of_a_new_order() -> None:
    """T-060, T-064: the commander explains the plan in the conversation, asks the user's yes
    there, and a failed order is retried (same tier unless escalated) rather than re-opened."""
    text = INSTRUCTIONS.replace("\\\n", "")
    assert "explain the plan in the chat" in text and "unattended op=plan" in text
    assert "ends_in_minutes" in text and "需要你批准:" in text
    assert "never dispatch these orders yourself first" in text
    assert "task_retry" in text and "Never open a new order" in text
    assert "min_tier/max_tier only when the user names a tier" in text
    skill = SKILL.read_text(encoding="utf-8")
    assert "Explain the plan in the conversation first" in skill and "ends_in_minutes" in skill
    assert "Do not open a new order for it" in skill
    tool = TOOLS_BY_NAME["unattended"]
    assert "Explain the plan in chat first" in tool.description
    assert "ends_in_minutes" in tool.input_schema["properties"]
    assert "tickets" not in tool.input_schema["properties"]
    retry = TOOLS_BY_NAME["task_retry"].description
    assert "same tier unless escalate=true" in retry


def test_the_instructions_name_no_member_and_tie_no_role_to_one() -> None:
    """T-075: commanding is a state (holding the seat), not an identity."""
    text = INSTRUCTIONS.replace("\\\n", "")
    for name in ("Claude", "Gemini", "Hydrogen", "Codex", "two AI", "your teammate's"):
        assert name not in text, name
    assert "{members}" in text and "{name}" in text  # the members come from the member set
    assert "whoever holds the seat" in text and "do not dispatch" in text
    assert "kernel refuses" in text  # self_run is a capability the kernel enforces


def test_every_brain_gets_the_same_instructions_apart_from_its_own_name() -> None:
    from orchestra.kernel.brains import BRAINS  # noqa: PLC0415
    from orchestra.schemas.payloads import ChatMember  # noqa: PLC0415

    _NAMES = {  # noqa: N806
        ChatMember.CLAUDE: "Claude",
        ChatMember.GEMINI: "Gemini",
        ChatMember.CODEX: "Codex",
    }

    members = ", ".join(_NAMES[m] for m in BRAINS)
    shown = {m: INSTRUCTIONS.format(name=_NAMES[m], members=members) for m in BRAINS}
    bodies = {shown[m].replace(f"You are {_NAMES[m]},", "You are <me>,") for m in BRAINS}
    assert len(bodies) == 1
    assert all(_NAMES[m] in shown[BRAINS[0]] for m in BRAINS)  # the list names every member


def test_the_commander_skill_opens_conditionally() -> None:
    from importlib.resources import files  # noqa: PLC0415

    skill = (
        files("orchestra.defaults")
        .joinpath("skills", "orchestra-commander", "SKILL.md")
        .read_text(encoding="utf-8")
    )
    assert "You are the **commander**" not in skill
    assert "When you hold the command seat" in skill
