"""T-093: the Claude driver as the host of personal delegates (fake stream-json CLI).

The user's permission mode plus ``--permission-prompts none``; refusals from the
``permission_denied`` messages and ``result.permission_denials`` (the result itself still says
success); Orchestra's tools hidden on every start and resume; the model from ``system/init``."""

import copy
from pathlib import Path
from typing import Any

from claude_support import FakeClaude, collect, fixture, make_spec, running
from orchestra.drivers.base import ErrorEvent, TurnCompleted, TurnInput
from orchestra.drivers.delegate import DelegateObserver
from orchestra.drivers.delegate_env import DELEGATED_ENV, delegate_env

DELEGATE: dict[str, Any] = {
    "skip_permissions": False,
    "permission_prompts": "none",
    "blocked_mcp_servers": ("orchestra",),
}
MARK = delegate_env({"PATH": "x"})


def lines(*, denied: bool, text: str = "Wrote what I could.") -> list[dict[str, Any]]:
    data = fixture("normal_turn")
    init = copy.deepcopy(data["init"])
    init["permissionMode"] = "acceptEdits"
    tool = copy.deepcopy(data["tool_use"])
    tool["message"]["content"][0]["input"] = {"command": "curl https://example.invalid"}
    answer = copy.deepcopy(data["text"])
    answer["message"]["content"][1]["text"] = text
    result = copy.deepcopy(data["result"])
    result["result"] = text
    out = [init, tool]
    if denied:
        out.append(
            {
                "type": "system",
                "subtype": "permission_denied",
                "tool_name": "Bash",
                "tool_use_id": "toolu_0001",
                "decision_reason_type": "mode",
                "decision_reason": "prompts are off",
                "message": "Permission to use Bash has been denied.",
            }
        )
        result["permission_denials"] = [
            {
                "tool_name": "Bash",
                "tool_use_id": "toolu_0001",
                "tool_input": {"command": "curl https://example.invalid"},
            },
            {
                "tool_name": "Write",
                "tool_use_id": "toolu_0002",
                "tool_input": {"file_path": "C:/x"},
            },
        ]
    return [*out, answer, result]


async def test_a_delegate_keeps_the_user_mode_refuses_prompts_and_hides_orchestra(
    tmp_path: Path,
) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard(lines(denied=False))
    async with running(fake, tmp_path, **DELEGATE) as driver:
        session = await driver.open(make_spec(tmp_path, task="Q-1", env=MARK))
        await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        await driver.close(session)
        again = await driver.resume(session.id, make_spec(tmp_path, task="Q-1", env=MARK))
        await driver.send(again, TurnInput(text="more"))
        await collect(driver, again, lambda e: isinstance(e, TurnCompleted))
        argvs = fake.argvs(expect=2)
        envs = fake.envs(expect=2)
    assert len(argvs) == 2
    for argv in argvs:
        assert "--dangerously-skip-permissions" not in argv
        assert "--permission-mode" not in argv
        assert argv[argv.index("--permission-prompts") + 1] == "none"
        blocked = argv[argv.index("--disallowedTools") + 1 :]
        assert "mcp__orchestra__*" in blocked
        assert "mcp__plugin_orchestra_*" in blocked
        assert "--strict-mcp-config" not in argv
    assert "--resume" in argvs[1]
    assert all(env.get(DELEGATED_ENV) == "1" for env in envs)


async def test_denials_come_from_the_messages_not_the_exit_code(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard(lines(denied=True))
    async with running(fake, tmp_path, **DELEGATE) as driver:
        assert isinstance(driver, DelegateObserver)
        session = await driver.open(make_spec(tmp_path, task="Q-1"))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        seen = await driver.observe(session, final=True)
    assert isinstance(events[-1], TurnCompleted)
    assert events[-1].text == "Wrote what I could."
    assert [d.action for d in seen.denied] == [
        "Bash: curl https://example.invalid",
        "Write: C:/x",
    ]
    assert seen.model == "claude-haiku-5-5"
    assert not seen.model_not_found


async def test_no_denial_is_made_up(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard(lines(denied=False))
    async with running(fake, tmp_path, **DELEGATE) as driver:
        session = await driver.open(make_spec(tmp_path, task="Q-1"))
        await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        seen = await driver.observe(session, final=True)
    assert seen.denied == ()


async def test_an_unknown_model_is_observed(tmp_path: Path) -> None:
    data = fixture("normal_turn")
    result = {
        **data["result"],
        "subtype": "success",
        "is_error": True,
        "api_error_status": 404,
        "result": "model not found",
    }
    fake = FakeClaude(tmp_path)
    fake.standard([data["init"], result])
    async with running(fake, tmp_path, **DELEGATE) as driver:
        session = await driver.open(make_spec(tmp_path, task="Q-1", model="claude-nope"))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, ErrorEvent))
        seen = await driver.observe(session, final=True)
    assert isinstance(events[-1], ErrorEvent)
    assert seen.model_not_found


async def test_an_empty_model_passes_no_model_flag(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard(lines(denied=False))
    async with running(fake, tmp_path, **DELEGATE) as driver:
        session = await driver.open(make_spec(tmp_path, task="Q-1", model=""))
        await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        (argv,) = fake.argvs()
    assert "--model" not in argv
