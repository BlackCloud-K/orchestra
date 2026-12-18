"""agy ACP driver against a scripted fake ``agy`` (EXE-01, EXE-04, EXE-07, EXE-08, EXE-09)."""

import asyncio
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import JsonValue

from agy_support import (
    SESSION_ID,
    FakeAgy,
    all_dead,
    collect,
    fixture,
    make_spec,
    running,
)
from orchestra.drivers.agy import (
    AgyCommand,
    AgyCommandError,
    AgyDriver,
    AgyDriverError,
    KernelMcpServer,
)
from orchestra.drivers.base import (
    ErrorEvent,
    ExecutionError,
    Progress,
    RateLimitError,
    Session,
    SessionStarted,
    TurnCompleted,
    TurnInput,
)
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.context import render_contract
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import TaskDispatched
from process_support import force_kill, pid_alive

from support import poll_until, task_spec

NOW = datetime(2026, 1, 1, tzinfo=UTC)
RESET = datetime(2026, 12, 8, 7, 15, 9, tzinfo=UTC)
CONV_SESSION = Session(id=SESSION_ID)


def is_terminal(event: object) -> bool:
    return isinstance(event, TurnCompleted | ErrorEvent)


def kernel_server() -> KernelMcpServer:
    return KernelMcpServer(name="orchestra", command="python", args=("-m", "orc"))


# ------------------------------------------------------------------------------ launch


async def test_open_starts_agy_acp_in_worktree_with_expected_flags(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    fake = FakeAgy(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(worktree))
        assert session == CONV_SESSION
        (argv,) = fake.acp_argvs()
        gemini_dir = tmp_path / "gemini" / "T-0001"
        assert argv == [
            "acp",
            "--gemini_dir",
            str(gemini_dir),
            "--dangerously-skip-permissions",
        ]
        assert gemini_dir.is_dir()
        assert driver.gemini_dir(session) == gemini_dir
        assert Path(fake.cwds()[0]).resolve() == worktree.resolve()
        set_models = fake.methods("session/set_model", expect=1)
        assert set_models[0]["params"] == {
            "sessionId": SESSION_ID,
            "modelId": "gemini-4-hydrogen-low",
        }


async def test_model_follows_the_effort(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path) as driver:
        await driver.open(make_spec(tmp_path, effort="xhigh"))
        set_models = fake.methods("session/set_model", expect=1)
        assert set_models[0]["params"]["modelId"] == "gemini-4-hydrogen-xhigh"


async def test_unknown_effort_is_refused_with_the_valid_values(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path) as driver:
        with pytest.raises(AgyDriverError, match=r"low, medium, high, xhigh"):
            await driver.open(make_spec(tmp_path, effort="turbo"))
        with pytest.raises(AgyDriverError, match="Unknown agy session"):
            await driver.send(CONV_SESSION, TurnInput(text="x"))
    assert fake.pids() == []


async def test_permission_prompts_can_be_left_on(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path, skip_permissions=False) as driver:
        await driver.open(make_spec(tmp_path))
        assert "--dangerously-skip-permissions" not in fake.acp_argvs()[0]


async def test_resume_loads_the_given_session(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path) as driver:
        session = await driver.resume(SESSION_ID, make_spec(tmp_path))
        assert session == CONV_SESSION
        loads = fake.methods("session/load", expect=1)
        assert loads[0]["params"]["sessionId"] == SESSION_ID
        with pytest.raises(AgyDriverError, match="already open"):
            await driver.resume(SESSION_ID, make_spec(tmp_path))


async def test_each_task_gets_its_own_gemini_dir_and_a_task_cannot_share_one(
    tmp_path: Path,
) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_rpc(
        method="session/new",
        instance=1,
        result={"sessionId": "00000000-0000-4000-8000-0000000000c2"},
    )
    fake.add_rpc(
        method="session/new",
        instance=2,
        result={"sessionId": "00000000-0000-4000-8000-0000000000c3"},
    )
    async with running(fake, tmp_path) as driver:
        first = await driver.open(make_spec(tmp_path, task="T-0001"))
        second = await driver.open(make_spec(tmp_path, task="T-0002"))
        assert driver.gemini_dir(first) != driver.gemini_dir(second)
        with pytest.raises(AgyDriverError, match="must not share one --gemini_dir"):
            await driver.open(make_spec(tmp_path, task="T-0001"))
        await driver.close(first)
        again = await driver.open(make_spec(tmp_path, task="T-0001"))
        assert driver.gemini_dir(again) == driver.gemini_dir(first)


async def test_mcp_servers_are_passed_in_session_new_and_load(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path, kernel_mcp=kernel_server()) as driver:
        s = await driver.open(make_spec(tmp_path))
        news = fake.methods("session/new", expect=1)
        assert news[0]["params"]["mcpServers"] == [
            {"name": "orchestra", "command": "python", "args": ["-m", "orc"], "env": []}
        ]
        await driver.close(s)
        await driver.resume(SESSION_ID, make_spec(tmp_path))
        loads = fake.methods("session/load", expect=1)
        assert loads[0]["params"]["mcpServers"] == news[0]["params"]["mcpServers"]


async def test_a_bare_session_carries_no_mcp_server(tmp_path: Path) -> None:
    """The naming session (T-046) must not reach the kernel, even if the driver has a server."""
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path, kernel_mcp=kernel_server()) as driver:
        await driver.open(make_spec(tmp_path, bare=True))
        assert fake.methods("session/new", expect=1)[0]["params"]["mcpServers"] == []


async def test_a_bare_session_never_skips_permissions(tmp_path: Path) -> None:
    """T-184: a naming session has no tools, and its process is not started with the flag that
    allows every tool call (the driver's own default skips permissions for work sessions)."""
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path, kernel_mcp=kernel_server()) as driver:
        await driver.open(make_spec(tmp_path, bare=True))
        assert "--dangerously-skip-permissions" not in fake.acp_argvs()[0]
        assert fake.methods("session/new", expect=1)[0]["params"]["mcpServers"] == []
        await driver.open(make_spec(tmp_path, task="T-0002"))
        assert "--dangerously-skip-permissions" in fake.acp_argvs(2)[1]


async def test_instructions_lead_the_first_message_only_and_not_the_command_line(
    tmp_path: Path,
) -> None:
    text = '合同 "quoted" it\'s\nline two\r\nline three with 中文 and $VAR %PATH%\n'
    contract = render_contract(
        task_spec("T-0001"),
        TaskDispatched(task="T-0001", vendor=Vendor.AGY, model="worker", reason="test"),
    )
    text += contract
    fake = FakeAgy(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path, instructions=text))
        await driver.send(session, TurnInput(text="one"))
        await collect(driver, session, is_terminal)
        await driver.send(session, TurnInput(text="two"))
        await collect(driver, session, is_terminal)
    prompts = fake.prompt_texts(expect=2)
    assert prompts == [f"{text}\n\none", "two"]
    assert all("合同" not in flag for flag in fake.acp_argvs()[0])


async def test_images_are_named_in_the_message_text(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.standard()
    image = tmp_path / "shot.png"
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="one", images=(image,)))
        await collect(driver, session, is_terminal)
    assert str(image) in fake.prompt_texts(expect=1)[0]


async def test_missing_executable_gives_cause_and_next_step(tmp_path: Path) -> None:
    driver = AgyDriver(
        gemini_root=tmp_path / "gemini",
        command=AgyCommand(argv=(str(tmp_path / "missing-agy.exe"),)),
    )
    try:
        with pytest.raises(AgyDriverError, match=r"agy --version"):
            await driver.open(make_spec(tmp_path))
    finally:
        await driver.aclose()


# ------------------------------------------------------------------------------ turns & events


async def test_second_turn_reuses_the_process_and_numbers_turns(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        first = await driver.send(session, TurnInput(text="one"))
        await collect(driver, session, is_terminal)
        second = await driver.send(session, TurnInput(text="two"))
        await collect(driver, session, is_terminal)
    assert (first.id, second.id) == ("turn-0001", "turn-0002")
    assert len(fake.pids()) == 1


async def test_send_while_a_turn_runs_is_refused_with_advice(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(updates=[{"$sleep": 5}], result={"stopReason": "end_turn", "usage": {}})
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="slow"))
        with pytest.raises(AgyDriverError, match=r"still running.*send"):
            await driver.send(session, TurnInput(text="second"))


async def test_unknown_and_closed_sessions_are_refused(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path) as driver:
        with pytest.raises(AgyDriverError, match="Unknown agy session"):
            await driver.send(Session(id="nope"), TurnInput(text="x"))
        session = await driver.open(make_spec(tmp_path))
        await driver.close(session)
        await driver.close(session)  # idempotent
        with pytest.raises(AgyDriverError, match="closed"):
            await driver.send(session, TurnInput(text="x"))


async def test_progress_is_dropped_when_the_queue_is_full(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    updates = [
        {
            "sessionId": "$SID",
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"p{i}\n"},
            },
        }
        for i in range(6)
    ]
    fake.add_prompt(
        updates=updates,
        result={"stopReason": "end_turn", "usage": {"inputTokens": 1, "outputTokens": 1}},
    )
    async with running(fake, tmp_path, event_queue_size=3) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="many"))
        # Nobody reads yet, so the queue fills and later progress is dropped. Reading while the
        # fake writes would let a fast consumer keep up and make the drop depend on load.
        await poll_until(lambda: driver.dropped_progress(session) > 0)
        events = await collect(driver, session, is_terminal)
    assert driver.dropped_progress(session) > 0
    assert isinstance(events[-1], TurnCompleted)


# ------------------------------------------------------------------------------ steer & interrupt


async def test_steer_returns_false_and_writes_nothing(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="one"))
        await collect(driver, session, is_terminal)
        count_before = len(fake.received())
        assert await driver.steer(session, turn, TurnInput(text="extra")) is False
        assert len(fake.received()) == count_before


async def test_interrupt_sends_cancel_without_killing_process_and_next_send_continues(
    tmp_path: Path,
) -> None:
    cc = fixture("cancel_continue")
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        contains="slow",
        updates=cc["cancelled_turn"]["updates"],
        wait_cancel=True,
        cancel_result=cc["cancelled_turn"]["cancel_result"],
    )
    fake.add_prompt(contains="next", **cc["next_turn"])
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        pid = driver.process_pid(session)
        assert pid is not None
        turn = await driver.send(session, TurnInput(text="slow"))
        await collect(driver, session, lambda e: isinstance(e, Progress))
        await driver.interrupt(session, turn)
        assert driver.process_pid(session) == pid
        assert len(fake.methods("session/cancel", expect=1)) == 1
        assert len(fake.pids()) == 1

        next_turn = await driver.send(session, TurnInput(text="next"))
        events = await collect(driver, session, is_terminal)
    assert isinstance(events[-1], TurnCompleted)
    assert events[-1].turn == next_turn
    assert events[-1].text == "ALIVE\n"


async def test_interrupt_ends_the_process_tree_when_the_cli_ignores_the_cancel(
    tmp_path: Path,
) -> None:
    """T-050: the stop button must end the turn even if agy does not honour session/cancel."""
    fake = FakeAgy(tmp_path)
    fake.add_prompt(contains="stuck", updates=[], hang=True)
    fake.add_prompt(contains="next", result={"stopReason": "end_turn", "usage": {}})
    async with running(fake, tmp_path, shutdown_grace=0.5) as driver:
        session = await driver.open(make_spec(tmp_path))
        first_pid = driver.process_pid(session)
        assert first_pid is not None
        turn = await driver.send(session, TurnInput(text="stuck"))
        await driver.interrupt(session, turn)
        assert driver.process_pid(session) is None  # the process is gone
        await poll_until(lambda: not pid_alive(first_pid))
        again = await driver.send(session, TurnInput(text="next"))
        events = await collect(driver, session, is_terminal)
    assert isinstance(events[-1], TurnCompleted) and events[-1].turn == again


async def test_interrupt_of_a_finished_turn_is_ignored(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="one"))
        await collect(driver, session, is_terminal)
        pid = driver.process_pid(session)
        await driver.interrupt(session, turn)
        assert driver.process_pid(session) == pid


# ------------------------------------------------------------------------------ quota


async def test_read_quota_converts_both_windows(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.usage = {"stdout": json.dumps(fixture("usage"))}
    async with running(fake, tmp_path) as driver:
        reading = await driver.read_quota()
    assert reading.windows[0].name == "weekly" and reading.windows[0].used_percent == 3.1
    assert reading.windows[1].name == "five_hour" and reading.windows[1].used_percent == 7.8
    assert fake.argvs()[0] == ["-p", "/usage", "--output-format", "json"]


async def test_read_quota_can_use_its_own_gemini_dir(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.usage = {"stdout": json.dumps(fixture("usage"))}
    qdir = tmp_path / "quota_dir"
    async with running(fake, tmp_path, quota_gemini_dir=qdir) as driver:
        await driver.read_quota()
    assert fake.argvs()[0] == ["--gemini_dir", str(qdir), "-p", "/usage", "--output-format", "json"]


@pytest.mark.parametrize("usage", [{"exit": 1, "stderr": "not logged in"}, {"stdout": "not json"}])
async def test_read_quota_failure_explains_cause_and_next_step(
    tmp_path: Path, usage: dict[str, object]
) -> None:
    fake = FakeAgy(tmp_path)
    fake.usage = usage
    async with running(fake, tmp_path) as driver:
        with pytest.raises(AgyCommandError, match="/usage"):
            await driver.read_quota()


async def test_read_quota_timeout_ends_the_process_and_advises(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.usage = {"sleep": 10, "stdout": "{}"}
    async with running(fake, tmp_path, quota_timeout=0.3) as driver:
        with pytest.raises(AgyCommandError, match="did not finish `/usage` within"):
            await driver.read_quota()
    assert all_dead(fake.pids())


# ------------------------------------------------------------------------------ errors & crashes


async def test_rate_limit_result_with_a_dated_reset(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(error=fixture("errors")["rate_limit_dated"])
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="x"))
        events = await collect(driver, session, is_terminal)
    err = events[-1]
    assert isinstance(err, ErrorEvent) and isinstance(err.error, RateLimitError)
    assert err.error.resets_at == RESET


async def test_rate_limit_without_a_reset_is_estimated_from_the_clock(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(error=fixture("errors")["rate_limit"])
    async with running(fake, tmp_path, clock=ManualClock(NOW)) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="x"))
        events = await collect(driver, session, is_terminal)
    err = events[-1]
    assert isinstance(err, ErrorEvent) and isinstance(err.error, RateLimitError)
    assert err.error.resets_at == NOW + timedelta(hours=1)


@pytest.mark.parametrize(("name", "category"), [("transient", "transient"), ("fatal", "fatal")])
async def test_other_error_results_are_classified(tmp_path: Path, name: str, category: str) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(error=fixture("errors")[name])
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="x"))
        events = await collect(driver, session, is_terminal)
    err = events[-1]
    assert isinstance(err, ErrorEvent) and isinstance(err.error, ExecutionError)
    assert err.error.category == category


async def test_unexpected_exit_mid_turn_is_transient_and_next_send_reloads(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(instance=0, exit=7, stderr="boom")
    fake.add_prompt(instance=1, **fixture("normal_turns")["turn1"])
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn1 = await driver.send(session, TurnInput(text="x"))
        events1 = await collect(driver, session, is_terminal)
        turn2 = await driver.send(session, TurnInput(text="y"))
        events2 = await collect(driver, session, is_terminal)

    err = events1[-1]
    assert isinstance(err, ErrorEvent) and err.turn == turn1
    assert isinstance(err.error, ExecutionError) and err.error.category == "transient"
    assert "boom" in str(err.error.raw)
    assert isinstance(events2[-1], TurnCompleted) and events2[-1].turn == turn2
    assert len(fake.methods("session/load", expect=1)) == 1
    assert len(fake.pids()) == 2


async def test_exit_with_a_limit_message_on_stderr_is_a_rate_limit(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(exit=1, stderr="429 RESOURCE_EXHAUSTED, try again in 30 minutes")
    async with running(fake, tmp_path, clock=ManualClock(NOW)) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="x"))
        events = await collect(driver, session, is_terminal)
    err = events[-1]
    assert isinstance(err, ErrorEvent) and isinstance(err.error, RateLimitError)
    assert err.error.resets_at == NOW + timedelta(hours=1)


_Q062_QUOTA_TAIL = (
    "⚠ Individual quota reached. Please upgrade your subscription to increase your limits. "
    "Resets in 12m10s."
)


def _chunk_update(text: str) -> dict[str, JsonValue]:
    return {
        "sessionId": "$SID",
        "update": {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": text},
        },
    }


@pytest.mark.parametrize("trailing_newline", ["", "\n"])
async def test_prompt_result_with_quota_tail_line_after_progress_is_rate_limit(
    tmp_path: Path, trailing_newline: str
) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[
            _chunk_update("正常工作进展段落\n"),
            _chunk_update(f"{_Q062_QUOTA_TAIL}{trailing_newline}"),
        ],
        result={"stopReason": "end_turn", "usage": {}},
    )
    async with running(fake, tmp_path, clock=ManualClock(NOW)) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="x"))
        events = await collect(driver, session, is_terminal)
    progress = [e.text for e in events if isinstance(e, Progress)]
    assert progress == ["正常工作进展段落"]
    err = events[-1]
    assert isinstance(err, ErrorEvent) and isinstance(err.error, RateLimitError)
    assert err.error.resets_at == NOW + timedelta(minutes=12, seconds=10)


async def test_prompt_result_with_only_quota_tail_line_has_no_progress(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[_chunk_update(_Q062_QUOTA_TAIL)],
        result={"stopReason": "end_turn", "usage": {}},
    )
    async with running(fake, tmp_path, clock=ManualClock(NOW)) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="x"))
        events = await collect(driver, session, is_terminal)
    assert [e for e in events if isinstance(e, Progress)] == []
    err = events[-1]
    assert isinstance(err, ErrorEvent) and isinstance(err.error, RateLimitError)
    assert err.error.resets_at == NOW + timedelta(minutes=12, seconds=10)


async def test_prompt_result_with_structured_rate_limit_signal_is_rate_limit(
    tmp_path: Path,
) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[_chunk_update("step 1\n")],
        result={"stopReason": "rate_limit", "resets_in_seconds": 730, "usage": {}},
    )
    async with running(fake, tmp_path, clock=ManualClock(NOW)) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="x"))
        events = await collect(driver, session, is_terminal)
    assert [e.text for e in events if isinstance(e, Progress)] == ["step 1"]
    err = events[-1]
    assert isinstance(err, ErrorEvent) and isinstance(err.error, RateLimitError)
    assert err.error.resets_at == NOW + timedelta(seconds=730)


@pytest.mark.parametrize(
    "body",
    [
        "If you see Individual quota reached. Resets in 12m10s., wait for reset.",
        f"> {_Q062_QUOTA_TAIL}",
        f"Example:\n```\n{_Q062_QUOTA_TAIL}\n```",
        f"    {_Q062_QUOTA_TAIL}",
        f"CLI printed: {_Q062_QUOTA_TAIL}",
        f"{_Q062_QUOTA_TAIL}\nContinuing with normal answer.",
    ],
)
async def test_prompt_discussing_quota_or_quoting_notice_is_not_rate_limit(
    tmp_path: Path, body: str
) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[_chunk_update(body)],
        result={"stopReason": "end_turn", "usage": {}},
    )
    async with running(fake, tmp_path, clock=ManualClock(NOW)) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="x"))
        events = await collect(driver, session, is_terminal)
    done = events[-1]
    assert isinstance(done, TurnCompleted)
    assert done.text == body


async def test_tool_output_mentioning_quota_is_not_rate_limit(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[
            {
                "sessionId": "$SID",
                "update": {
                    "sessionUpdate": "tool_call",
                    "toolCallId": "tc-1",
                    "title": "read_file",
                    "kind": "read",
                    "rawInput": {"path": "log.txt"},
                },
            },
            {
                "sessionId": "$SID",
                "update": {
                    "sessionUpdate": "tool_call_update",
                    "toolCallId": "tc-1",
                    "status": "completed",
                    "rawOutput": _Q062_QUOTA_TAIL,
                },
            },
            _chunk_update("Done."),
        ],
        result={"stopReason": "end_turn", "usage": {}},
    )
    async with running(fake, tmp_path, clock=ManualClock(NOW)) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="x"))
        events = await collect(driver, session, is_terminal)
    done = events[-1]
    assert isinstance(done, TurnCompleted)
    assert done.text == "Done."


async def test_exit_while_idle_emits_an_error_without_a_turn_and_send_restarts(
    tmp_path: Path,
) -> None:
    fake = FakeAgy(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="one"))
        await collect(driver, session, is_terminal)
        pid = driver.process_pid(session)
        assert pid is not None
        force_kill(pid)
        events = await collect(driver, session, lambda e: isinstance(e, ErrorEvent))
        assert isinstance(events[-1], ErrorEvent) and events[-1].turn is None
        await driver.send(session, TurnInput(text="two"))
        done = await collect(driver, session, is_terminal)
    assert isinstance(done[-1], TurnCompleted)
    assert len(fake.pids()) == 2


# ------------------------------------------------------------------------------ shutdown


async def test_close_leaves_no_fake_agy_process_and_ends_the_event_stream(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        pid = driver.process_pid(session)
        assert pid is not None and pid_alive(pid)
        await driver.close(session)
        assert driver.process_pid(session) is None
        assert all_dead([pid])
        stream_events = [e async for e in driver.events(session)]
        assert stream_events == [SessionStarted(session=session)]


async def test_aclose_closes_every_session_and_refuses_new_ones(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_rpc(
        method="session/new",
        instance=1,
        result={"sessionId": "00000000-0000-4000-8000-0000000000c2"},
    )
    driver = AgyDriver(gemini_root=tmp_path / "gemini", command=fake.command(), shutdown_grace=3.0)
    try:
        s1 = await driver.open(make_spec(tmp_path, task="T-0001"))
        s2 = await driver.open(make_spec(tmp_path, task="T-0002"))
        pids = [driver.process_pid(s1), driver.process_pid(s2)]
        assert all(p is not None for p in pids)
        await driver.aclose()
        assert all_dead([p for p in pids if p is not None])
        with pytest.raises(AgyDriverError, match="driver is closed"):
            await driver.open(make_spec(tmp_path, task="T-0003"))
    finally:
        for pid in fake.pids():
            force_kill(pid)


async def test_close_during_a_turn_does_not_report_an_error(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(updates=[{"$sleep": 5}], result={"stopReason": "end_turn", "usage": {}})
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="slow"))
        await asyncio.sleep(0.1)
        await driver.close(session)
        seen = [e async for e in driver.events(session)]
    assert not any(isinstance(e, ErrorEvent) for e in seen)


async def test_default_clock_and_job_are_created_when_not_given(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    driver = AgyDriver(gemini_root=tmp_path / "gemini", command=fake.command())
    try:
        await driver.open(make_spec(tmp_path))
        await driver.aclose()
    finally:
        for pid in fake.pids():
            force_kill(pid)


# ------------------------------------------------------------------------------ brain tools


async def _permission_answers(tmp_path: Path, **driver_kwargs: object) -> list[dict[str, object]]:
    """Replay a real brain turn (agy asks to call ``orchestra.mission_status``) and return what
    the driver answered to the permission request."""
    turn = fixture("brain_mcp_permission")
    fake = FakeAgy(tmp_path)
    fake.add_prompt(updates=turn["updates"], result=turn["result"])
    async with running(fake, tmp_path, skip_permissions=False, **driver_kwargs) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="status please"))
        events = await collect(driver, session, is_terminal)
        assert isinstance(events[-1], TurnCompleted)
        fake.methods("session/prompt", expect=1)
        return [m for m in fake.received() if "result" in m or "error" in m]


async def test_brain_may_call_its_own_orchestra_tools_without_a_permission_bypass(
    tmp_path: Path,
) -> None:
    answers = await _permission_answers(tmp_path, allow_mcp_servers=("orchestra",))
    assert [a.get("result") for a in answers] == [
        {"outcome": {"outcome": "selected", "optionId": "allow"}}
    ]


async def test_without_the_allow_list_the_tool_call_is_refused(tmp_path: Path) -> None:
    """T-079: refused by selecting the reject option, not with an "Unsupported" error."""
    answers = await _permission_answers(tmp_path)
    assert len(answers) == 1 and "error" not in answers[0]
    assert answers[0]["result"] == {"outcome": {"outcome": "selected", "optionId": "deny"}}


async def test_other_mcp_servers_stay_refused(tmp_path: Path) -> None:
    answers = await _permission_answers(tmp_path, allow_mcp_servers=("elsewhere",))
    assert len(answers) == 1 and "error" not in answers[0]
    assert answers[0]["result"] == {"outcome": {"outcome": "selected", "optionId": "deny"}}


async def test_a_permission_handler_decides_the_requests_the_driver_does_not_approve(
    tmp_path: Path,
) -> None:
    seen: list[object] = []

    async def deny(params: Mapping[str, JsonValue]) -> bool:
        seen.append(params)
        return False

    async def allow(params: Mapping[str, JsonValue]) -> bool:
        seen.append(params)
        return True

    refused = {"outcome": {"outcome": "selected", "optionId": "deny"}}
    selected = {"outcome": {"outcome": "selected", "optionId": "allow"}}
    for handler, expected in ((deny, refused), (allow, selected)):
        directory = tmp_path / str(expected["outcome"]["optionId"])
        directory.mkdir()
        turn = fixture("brain_mcp_permission")
        fake = FakeAgy(directory)
        fake.add_prompt(updates=turn["updates"], result=turn["result"])
        async with running(fake, directory, skip_permissions=False) as driver:
            driver.set_permission_handler(handler)
            session = await driver.open(make_spec(directory))
            await driver.send(session, TurnInput(text="status please"))
            await collect(driver, session, is_terminal)
            answers = [m for m in fake.received() if "result" in m or "error" in m]
        assert answers[0]["result"] == expected
    assert len(seen) == 2


async def test_a_turn_reports_the_tokens_of_the_json_rpc_result(tmp_path: Path) -> None:
    """Hydrogen's usage (T-046): the prompt includes cache reads; the thought tokens are inside
    ``outputTokens`` (``totalTokens`` is input + output) and are not added a second time."""
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[],
        result={
            "stopReason": "end_turn",
            "usage": {
                "inputTokens": 2000,
                "cachedReadTokens": 9000,
                "outputTokens": 91,
                "thoughtTokens": 49,
                "totalTokens": 11091,
            },
        },
    )
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="hi"))
        events = await collect(driver, session, is_terminal)
        done = events[-1]
        assert isinstance(done, TurnCompleted)
        assert done.usage.model_dump() == {
            "input_tokens": 11000,
            "cached_input_tokens": 9000,
            "output_tokens": 91,
        }


# ------------------------------------------------------------------------------ session env (T-088)

SESSION_ENV = {"ORCHESTRA_TASK_TOKEN": "tok-agy", "ORCHESTRA_PROJECT": "proj-agy"}


async def test_session_env_reaches_the_process_on_open_and_after_a_restart(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path, env=SESSION_ENV))
        await driver.send(session, TurnInput(text="one"))
        await collect(driver, session, is_terminal)
        pid = driver.process_pid(session)
        assert pid is not None
        force_kill(pid)
        await collect(driver, session, lambda e: isinstance(e, ErrorEvent))
        await driver.send(session, TurnInput(text="two"))  # restarts and reloads the session
        done = await collect(driver, session, is_terminal)
        assert isinstance(done[-1], TurnCompleted)
        first, second = fake.envs(2)
    assert first == SESSION_ENV
    assert second == SESSION_ENV


async def test_session_env_reaches_a_resumed_process(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    async with running(fake, tmp_path) as driver:
        await driver.resume(SESSION_ID, make_spec(tmp_path, env=SESSION_ENV))
        (env,) = fake.envs()
    assert env == SESSION_ENV


def _server(name: str) -> KernelMcpServer:
    return KernelMcpServer(name=name, command="python", args=("-m", name))


async def test_blocked_servers_are_left_out_and_others_kept(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    extra = (_server("orchestra-dev"), _server("github"))
    async with running(
        fake, tmp_path, extra_mcp=extra, blocked_mcp_servers=("Orchestra_Dev",)
    ) as driver:
        await driver.open(make_spec(tmp_path))
        (new,) = fake.methods("session/new", expect=1)
    assert [s["name"] for s in new["params"]["mcpServers"]] == ["github"]


@pytest.mark.parametrize(
    ("kernel", "extra"),
    [
        (_server("orchestra"), (_server("Orchestra"),)),
        (None, (_server("github"), _server("GitHub"))),
    ],
)
def test_two_servers_with_one_name_are_refused_with_a_next_step(
    tmp_path: Path, kernel: KernelMcpServer | None, extra: tuple[KernelMcpServer, ...]
) -> None:
    with pytest.raises(AgyDriverError, match="same name") as info:
        AgyDriver(gemini_root=tmp_path, clock=ManualClock(), kernel_mcp=kernel, extra_mcp=extra)
    assert "rename" in str(info.value) or "remove" in str(info.value)


async def test_delegate_job_closes_on_handshake_failure_and_stop_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import orchestra.drivers.agy.driver as agy_mod  # noqa: PLC0415

    class FakeJob:
        def __init__(self) -> None:
            self.closed = 0
            created.append(self)

        def close(self) -> None:
            self.closed += 1

    created: list[FakeJob] = []

    monkeypatch.setattr(agy_mod, "JobObject", FakeJob)

    class FailingHandshakeClient:
        alive = True

        async def request(self, _method: str, _params: object) -> object:
            raise RuntimeError("handshake failed")

        async def kill(self) -> None:
            return None

    async def start_failing(*_args: object, **_kwargs: object) -> object:
        return FailingHandshakeClient()

    monkeypatch.setattr(agy_mod.AcpClient, "start", start_failing)
    driver = AgyDriver(
        gemini_root=tmp_path / "gemini",
        command=FakeAgy(tmp_path).command(),
        skip_permissions=False,
        delegate=True,
    )
    with pytest.raises(RuntimeError, match="handshake failed"):
        await driver.open(make_spec(tmp_path))
    assert len(created) == 2
    assert created[1].closed == 1

    class StopErrorClient:
        alive = True

        async def request(self, method: str, _params: object) -> object:
            if method == "session/new":
                return {"sessionId": "s-1"}
            return {}

        async def stop(self, _grace: float) -> None:
            raise RuntimeError("stop failed")

    async def start_stop_error(*_args: object, **_kwargs: object) -> object:
        return StopErrorClient()

    monkeypatch.setattr(agy_mod.AcpClient, "start", start_stop_error)
    session = await driver.open(make_spec(tmp_path, task="T-0002"))
    with pytest.raises(RuntimeError, match="stop failed"):
        await driver.close(session)
    assert created[2].closed == 1
    await driver.aclose()
    assert created[0].closed == 1


async def test_native_policy_denial_in_tool_call_update_is_recorded_as_policy(
    tmp_path: Path,
) -> None:
    fake = FakeAgy(tmp_path)
    updates: list[dict[str, JsonValue]] = [
        {
            "sessionId": SESSION_ID,
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "call-denied-1",
                "name": "run_command",
                "status": "failed",
                "rawInput": {"CommandLine": "git push origin main"},
                "rawOutput": 'permission check failed for command "git push origin main": denied',
            },
        },
        {
            "sessionId": SESSION_ID,
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {
                    "type": "text",
                    "text": "permission check failed was mentioned in prose only",
                },
            },
        },
    ]
    fake.add_prompt(updates=updates, result={"stopReason": "end_turn", "usage": {}})
    async with running(fake, tmp_path, skip_permissions=False, delegate=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="push"))
        await collect(driver, session, is_terminal)
        seen = await driver.observe(session, final=True)
    assert len(seen.denied) == 1
    assert seen.denied[0].kind == "policy"
    assert "git push origin main" in seen.denied[0].action


async def test_refused_permission_request_followed_by_failed_tool_update_is_not_duplicated(
    tmp_path: Path,
) -> None:
    turn = fixture("brain_mcp_permission")
    fake = FakeAgy(tmp_path)
    fake.add_prompt(updates=turn["updates"], result=turn["result"])
    async with running(fake, tmp_path, skip_permissions=False, delegate=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="status"))
        await collect(driver, session, is_terminal)
        seen = await driver.observe(session, final=True)
    assert len(seen.denied) == 1
    assert seen.denied[0].kind != "policy"
