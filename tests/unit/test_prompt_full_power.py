"""T-079: the system instructions and the commander skill describe a brain that works like the
same CLI used alone, asks the user for the sensitive steps, and does not stop when refused."""

from importlib.resources import files

from orchestra.kernel.brains import BRAINS, INSTRUCTIONS
from orchestra.schemas.payloads import ChatMember

NAMES = {ChatMember.CLAUDE: "Claude", ChatMember.GEMINI: "Gemini", ChatMember.CODEX: "Codex"}


def skill() -> str:
    return (
        files("orchestra.defaults")
        .joinpath("skills", "orchestra-commander", "SKILL.md")
        .read_text(encoding="utf-8")
    )


def flat(text: str) -> str:
    return " ".join(text.replace("\\\n", "").split())


def test_the_old_rule_that_forbade_editing_the_project_is_gone() -> None:
    for text in (flat(INSTRUCTIONS), flat(skill())):
        assert "never edit project files directly" not in text.lower()
        assert "Delegate, don't implement" not in text
        assert "You have no shell" not in text


def test_small_things_are_done_directly_and_big_or_parallel_work_is_dispatched() -> None:
    text = flat(INSTRUCTIONS)
    assert "Do small things yourself with no order" in text
    assert "a commit, merging into the integration branch" in text
    assert "Big work, or work that can run in parallel, goes to executors as orders" in text
    assert "say why that beats doing it yourself" in text
    long = flat(skill())
    assert "Do small things yourself; give big or parallel work to executors" in long
    assert "tell the user why that beats doing it yourself" in long


def test_sensitive_steps_go_to_the_user_and_a_refusal_never_stops_the_work() -> None:
    text = flat(INSTRUCTIONS)
    for step in ("git push", "merging into the mainline", "git reset --hard"):
        assert step in text
    assert "no reason to stop" in text and "carry on with work that does not depend on it" in text
    assert "awaiting confirmation in your final report" in text
    assert '"[用户: 不在"' in text and "Never work around a refusal" in text
    long = flat(skill())
    assert "no reason to stop" in long and "awaits confirmation" in long
    assert "installing dependencies is not" in long
    assert "If you are told they approved a step later" in long


def test_both_say_to_leave_the_state_folders_alone() -> None:
    text = flat(INSTRUCTIONS)
    assert ".orchestra/" in text and "%LOCALAPPDATA%\\Orchestra" in text
    long = flat(skill())
    assert ".orchestra/" in long and "%LOCALAPPDATA%\\Orchestra" in long


def test_every_brain_still_gets_the_same_words_apart_from_its_name() -> None:
    members = ", ".join(NAMES[m] for m in BRAINS)
    shown = {m: INSTRUCTIONS.format(name=NAMES[m], members=members) for m in BRAINS}
    bodies = {shown[m].replace(f"You are {NAMES[m]},", "You are <me>,") for m in BRAINS}
    assert len(bodies) == 1


def test_the_instructions_do_not_grow_much() -> None:
    """They are read on every session start: T-079 changed them from 5 058 characters to about
    5 600; staying near that keeps the cost of a turn."""
    assert len(INSTRUCTIONS) <= 5_700
