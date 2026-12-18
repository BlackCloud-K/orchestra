"""T-093: the agy driver as the host of personal delegates (fake ACP CLI).

The user's own agy configuration (no ``--gemini_dir``), no skipped permissions, every
``session/request_permission`` refused and recorded, the recursion mark in the process
environment, and the model the session reports."""

from pathlib import Path
from typing import Any

import pytest

from agy_support import FakeAgy, collect, make_spec, running
from orchestra.drivers.agy import AgyDriver
from orchestra.drivers.base import TurnCompleted, TurnInput
from orchestra.drivers.delegate import DelegateModelError, DelegateObserver
from orchestra.drivers.delegate_env import DELEGATED_ENV, delegate_env

DELEGATE: dict[str, Any] = {"delegate": True, "skip_permissions": False}
MARK = delegate_env({"PATH": "x"})


def permission(command: str) -> dict[str, Any]:
    return {
        "$permission_request": {
            "sessionId": "$SID",
            "toolCall": {
                "toolCallId": "call-1",
                "name": "run_command",
                "title": "Run command",
                "rawInput": {"CommandLine": command},
            },
            "options": [
                {"optionId": "allow", "kind": "allow_always", "name": "Allow"},
                {"optionId": "allow_once", "kind": "allow_once", "name": "Allow once"},
                {"optionId": "deny", "kind": "reject_always", "name": "Deny"},
                {"optionId": "reject_once", "kind": "reject_once", "name": "Reject once"},
            ],
        }
    }


def chunk(text: str) -> dict[str, Any]:
    return {
        "sessionId": "$SID",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": text},
        },
    }


async def test_a_delegate_uses_the_user_config_and_carries_the_mark(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_rpc(
        method="session/new",
        result={"sessionId": "$SID", "models": {"currentModelId": "gemini-4-hydrogen-medium"}},
    )
    fake.add_prompt(updates=[chunk("hello")])
    async with running(fake, tmp_path, **DELEGATE) as driver:
        assert isinstance(driver, DelegateObserver)
        session = await driver.open(
            make_spec(tmp_path, task="Q-1", model="", effort=None, env=MARK)
        )
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        seen = await driver.observe(session, final=True)
        (argv,) = fake.acp_argvs()
        (env,) = fake.envs()
        assert driver.gemini_dir(session) is None
    assert "--gemini_dir" not in argv
    assert "--dangerously-skip-permissions" not in argv
    assert env[DELEGATED_ENV] == "1"
    assert fake.methods("session/set_model") == []  # no model asked: agy's own default
    assert seen.model == "gemini-4-hydrogen-medium"
    assert isinstance(events[-1], TurnCompleted)
    assert events[-1].text == "hello"
    (new,) = fake.methods("session/new")
    assert new["params"]["mcpServers"] == []


async def test_a_permission_request_is_refused_and_recorded(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(updates=[chunk("partial notes. "), permission("curl https://example.invalid")])
    async with running(fake, tmp_path, **DELEGATE) as driver:
        session = await driver.open(make_spec(tmp_path, task="Q-1"))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        seen = await driver.observe(session, final=True)
    answers = [m for m in fake.received() if m.get("id") == 1001 and "result" in m]
    (answer,) = answers
    assert answer["result"]["outcome"]["optionId"] in {"deny", "reject_once"}
    assert [d.action for d in seen.denied] == ["run_command: curl https://example.invalid"]
    assert seen.model == "gemini-4-hydrogen-low"  # the model it was set to
    assert isinstance(events[-1], TurnCompleted)
    assert events[-1].text == "partial notes. "


async def test_a_refusal_followed_by_silence_is_observed_with_no_text(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(updates=[permission("rm -rf build")])
    async with running(fake, tmp_path, **DELEGATE) as driver:
        session = await driver.open(make_spec(tmp_path, task="Q-1"))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        seen = await driver.observe(session, final=True)
    assert isinstance(events[-1], TurnCompleted)
    assert events[-1].text == ""
    assert len(seen.denied) == 1


async def test_a_refused_model_fails_explicitly(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_rpc(method="session/set_model", error={"code": -32602, "message": "unknown model"})
    async with running(fake, tmp_path, **DELEGATE) as driver:
        with pytest.raises(DelegateModelError, match="ask_models"):
            await driver.open(make_spec(tmp_path, task="Q-1", model="gemini-nope", effort=None))


def test_a_delegate_keeps_permissions_and_takes_no_kernel_server(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="skip_permissions=False"):
        AgyDriver(gemini_root=tmp_path, delegate=True)
