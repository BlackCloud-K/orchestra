"""T-094: the permission anomaly matrix of the three delegate drivers (fake CLIs only).

For each vendor: a permission mode that is not available fails with the vendor's words and is
never retried wider; a process that ends mid-turn is observed as ended (and Codex starts no new
server to read the model); a step refused inside a longer turn is recorded while the turn goes
on; nothing the vendor did not report is made up; a resume keeps the permissions and the
blocks; and what a delegate session started ends when that session closes."""

from pathlib import Path
from typing import Any

import pytest

import agy_support
import claude_support
import codex_support
from orchestra.drivers.base import ErrorEvent, SessionSpec, TurnCompleted, TurnInput
from orchestra.drivers.delegate_env import delegate_env
from process_support import force_kill, pid_alive

from support import poll_until

MARK = delegate_env({"PATH": "x"})
CODEX = {"delegate": True, "block_orchestra_mcp": True}
CLAUDE: dict[str, Any] = {
    "skip_permissions": False,
    "permission_prompts": "none",
    "blocked_mcp_servers": ("orchestra",),
}
AGY: dict[str, Any] = {"delegate": True, "skip_permissions": False}


def done(event: object) -> bool:
    return isinstance(event, TurnCompleted | ErrorEvent)


async def grandchild_of(record: Path) -> int:
    await poll_until(lambda: record.exists() and record.read_text(encoding="utf-8") != "")
    return int(record.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ Codex


def codex_spec(tmp_path: Path, **kwargs: object) -> SessionSpec:
    values: dict[str, object] = {"task": "Q-1", "model": "gpt-6-luna", "worktree": tmp_path}
    return SessionSpec.model_validate({**values, "env": MARK, **kwargs})


def codex_rules(fake: codex_support.FakeCodex, **turn: Any) -> None:
    data = codex_support.fixture("normal_turn")
    fake.add("config/read", result={"config": {"mcp_servers": {}}})
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("thread/resume", result=data["thread_start_result"])
    fake.add("thread/read", result={"thread": {"id": codex_support.THREAD}})
    fake.add("turn/start", result=data["turn_start_result"], **turn)


def codex_done(text: str = "done") -> dict[str, Any]:
    items = [{"type": "agentMessage", "id": "m-1", "text": text}] if text else []
    body = {"id": codex_support.TURN, "status": "completed", "items": items}
    return codex_support.note("turn/completed", threadId=codex_support.THREAD, turn=body)


async def test_codex_a_refused_mode_fails_with_its_words_and_is_not_widened(
    tmp_path: Path,
) -> None:
    fake = codex_support.FakeCodex(tmp_path)
    fake.add("config/read", result={"config": {"mcp_servers": {}}})
    fake.add("thread/start", error={"code": -32600, "message": "approvalPolicy not supported"})
    async with codex_support.running(fake, **CODEX) as driver:
        with pytest.raises(Exception, match="approvalPolicy not supported"):
            await driver.open(codex_spec(tmp_path))
        starts = fake.requests("thread/start")
    assert len(starts) == 1
    assert starts[0]["params"]["approvalPolicy"] == "on-request"
    assert starts[0]["params"]["sandbox"] == "workspace-write"


async def test_codex_a_server_that_exits_mid_turn_is_observed_without_a_new_server(
    tmp_path: Path,
) -> None:
    fake = codex_support.FakeCodex(tmp_path)
    codex_rules(fake, exit=True)
    async with codex_support.running(fake, **CODEX) as driver:
        session = await driver.open(codex_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await codex_support.collect(driver, session, done)
        seen = await driver.observe(session, final=True)
        pids = fake.pids()
        reads = fake.requests("thread/read")
    assert isinstance(events[-1], ErrorEvent)
    assert seen.process_ended
    assert seen.model is None  # unknown after the crash, never guessed
    assert reads == []
    assert len(pids) == 1


async def test_codex_a_turn_that_ended_normally_is_not_marked_ended(tmp_path: Path) -> None:
    fake = codex_support.FakeCodex(tmp_path)
    codex_rules(fake, after=[codex_done("ok")])
    async with codex_support.running(fake, **CODEX) as driver:
        session = await driver.open(codex_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        await codex_support.collect(driver, session, done)
        seen = await driver.observe(session, final=True)
    assert not seen.process_ended
    assert seen.model is None  # thread/read named no model
    assert seen.denied == ()


async def test_codex_what_a_delegate_started_ends_when_its_session_closes(
    tmp_path: Path,
) -> None:
    record = tmp_path / "grandchild.txt"
    fake = codex_support.FakeCodex(tmp_path)
    codex_rules(fake, spawn=str(record), after=[codex_done()])
    grandchild = 0
    async with codex_support.running(fake, **CODEX) as driver:
        try:
            session = await driver.open(codex_spec(tmp_path))
            await driver.send(session, TurnInput(text="go"))
            await codex_support.collect(driver, session, done)
            grandchild = await grandchild_of(record)
            assert pid_alive(grandchild)
            await driver.close(session)
            await poll_until(lambda: not pid_alive(grandchild))
        finally:
            if grandchild:
                force_kill(grandchild)


# ------------------------------------------------------------------ Claude


def claude_spec(tmp_path: Path) -> SessionSpec:
    return claude_support.make_spec(tmp_path, task="Q-1", env=MARK)


async def test_claude_a_refused_mode_fails_with_its_words_and_is_not_widened(
    tmp_path: Path,
) -> None:
    fake = claude_support.FakeClaude(tmp_path)
    fake.add("user", stderr="error: unknown option '--permission-prompts'", exit=2)
    async with claude_support.running(fake, tmp_path, **CLAUDE) as driver:
        session = await driver.open(claude_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await claude_support.collect(driver, session, done)
        seen = await driver.observe(session, final=True)
        argvs = fake.argvs()
    assert isinstance(events[-1], ErrorEvent)
    assert "--permission-prompts" in str(events[-1].error.raw)
    assert seen.process_ended
    assert len(argvs) == 1
    assert "--dangerously-skip-permissions" not in argvs[0]
    assert "--permission-mode" not in argvs[0]


async def test_claude_a_process_that_exits_mid_turn_keeps_what_it_was_refused(
    tmp_path: Path,
) -> None:
    data = claude_support.fixture("normal_turn")
    tool = data["tool_use"]
    refused = {
        "type": "system",
        "subtype": "permission_denied",
        "tool_name": "Bash",
        "tool_use_id": "toolu_0001",
        "message": "Permission to use Bash has been denied.",
    }
    fake = claude_support.FakeClaude(tmp_path)
    fake.add("user", emit=[data["init"], tool, refused, data["text"], {"$sleep": 0.2}], exit=1)
    async with claude_support.running(fake, tmp_path, **CLAUDE) as driver:
        session = await driver.open(claude_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await claude_support.collect(driver, session, done)
        seen = await driver.observe(session, final=True)
    assert isinstance(events[-1], ErrorEvent)
    assert seen.process_ended
    assert len(seen.denied) == 1
    assert seen.denied[0].action.startswith("Bash")


async def test_claude_no_model_reported_stays_unknown(tmp_path: Path) -> None:
    data = claude_support.fixture("normal_turn")
    init = {k: v for k, v in data["init"].items() if k != "model"}
    fake = claude_support.FakeClaude(tmp_path)
    fake.standard([init, data["text"], data["result"]])
    async with claude_support.running(fake, tmp_path, **CLAUDE) as driver:
        session = await driver.open(claude_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        await claude_support.collect(driver, session, done)
        seen = await driver.observe(session, final=True)
    assert seen.model is None
    assert not seen.process_ended


async def test_claude_what_a_delegate_started_ends_when_its_session_closes(
    tmp_path: Path,
) -> None:
    record = tmp_path / "grandchild.txt"
    fake = claude_support.FakeClaude(tmp_path)
    fake.add("user", spawn=str(record), emit=claude_support.normal_turn_lines())
    grandchild = 0
    async with claude_support.running(fake, tmp_path, **CLAUDE) as driver:
        try:
            session = await driver.open(claude_spec(tmp_path))
            await driver.send(session, TurnInput(text="go"))
            await claude_support.collect(driver, session, done)
            grandchild = await grandchild_of(record)
            assert pid_alive(grandchild)
            await driver.close(session)
            await poll_until(lambda: not pid_alive(grandchild))
        finally:
            if grandchild:
                force_kill(grandchild)


# ------------------------------------------------------------------ agy


def agy_spec(tmp_path: Path) -> SessionSpec:
    return agy_support.make_spec(tmp_path, task="Q-1", model="", effort=None, env=MARK)


def refusal(command: str) -> dict[str, Any]:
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
                {"optionId": "allow", "kind": "allow_once", "name": "Allow"},
                {"optionId": "deny", "kind": "reject_once", "name": "Deny"},
            ],
        }
    }


def words(text: str) -> dict[str, Any]:
    return {
        "sessionId": "$SID",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": text},
        },
    }


async def test_agy_a_refused_mode_fails_with_its_words_and_is_not_widened(
    tmp_path: Path,
) -> None:
    fake = agy_support.FakeAgy(tmp_path)
    fake.add_rpc(method="session/new", error={"code": -32603, "message": "permission mode off"})
    async with agy_support.running(fake, tmp_path, **AGY) as driver:
        with pytest.raises(Exception, match="permission mode off"):
            await driver.open(agy_spec(tmp_path))
        argvs = fake.acp_argvs()
    assert len(argvs) == 1
    assert "--dangerously-skip-permissions" not in argvs[0]
    assert "--gemini_dir" not in argvs[0]


async def test_agy_a_step_refused_inside_a_longer_turn_is_recorded(tmp_path: Path) -> None:
    fake = agy_support.FakeAgy(tmp_path)
    fake.add_prompt(updates=[words("step 1 done. "), refusal("git push"), words("step 3 done.")])
    async with agy_support.running(fake, tmp_path, **AGY) as driver:
        session = await driver.open(agy_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await agy_support.collect(driver, session, done)
        seen = await driver.observe(session, final=True)
        (reply,) = [m for m in fake.received() if m.get("id") == 1001]
    assert isinstance(events[-1], TurnCompleted)
    assert events[-1].text == "step 1 done. step 3 done."
    assert [d.action for d in seen.denied] == ["run_command: git push"]
    assert reply["result"]["outcome"] != {"outcome": "selected", "optionId": "allow"}
    assert seen.model is None  # session/new named no model and none was asked
    assert not seen.process_ended


async def test_agy_a_process_that_exits_mid_turn_is_observed(tmp_path: Path) -> None:
    fake = agy_support.FakeAgy(tmp_path)
    fake.add_prompt(updates=[words("half")], exit=3)
    async with agy_support.running(fake, tmp_path, **AGY) as driver:
        session = await driver.open(agy_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await agy_support.collect(driver, session, done)
        await poll_until(lambda: driver.process_pid(session) is None)
        seen = await driver.observe(session, final=True)
    assert isinstance(events[-1], ErrorEvent)
    assert seen.process_ended


async def test_agy_a_resume_by_session_load_keeps_permissions(tmp_path: Path) -> None:
    fake = agy_support.FakeAgy(tmp_path)
    fake.add_prompt(updates=[refusal("rm -rf build")])
    async with agy_support.running(fake, tmp_path, **AGY) as driver:
        session = await driver.open(agy_spec(tmp_path))
        await driver.close(session)
        again = await driver.resume(session.id, agy_spec(tmp_path))
        await driver.send(again, TurnInput(text="go"))
        await agy_support.collect(driver, again, done)
        seen = await driver.observe(again, final=True)
        argvs = fake.acp_argvs(expect=2)
        loads = fake.methods("session/load", expect=1)
    assert len(loads) == 1
    for argv in argvs:
        assert "--dangerously-skip-permissions" not in argv
        assert "--gemini_dir" not in argv
    assert len(seen.denied) == 1


async def test_agy_what_a_delegate_started_ends_when_its_session_closes(
    tmp_path: Path,
) -> None:
    record = tmp_path / "grandchild.txt"
    fake = agy_support.FakeAgy(tmp_path)
    fake.add_prompt(spawn=str(record), updates=[words("ok")])
    grandchild = 0
    async with agy_support.running(fake, tmp_path, **AGY) as driver:
        try:
            session = await driver.open(agy_spec(tmp_path))
            await driver.send(session, TurnInput(text="go"))
            await agy_support.collect(driver, session, done)
            grandchild = await grandchild_of(record)
            assert pid_alive(grandchild)
            await driver.close(session)
            await poll_until(lambda: not pid_alive(grandchild))
        finally:
            if grandchild:
                force_kill(grandchild)
