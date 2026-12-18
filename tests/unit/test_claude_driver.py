"""Claude driver against a scripted fake ``claude`` (EXE-01, EXE-03, EXE-07, EXE-08, EXE-09)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from claude_support import (
    SESSION,
    FakeClaude,
    all_dead,
    await_until,
    collect,
    fixture,
    make_spec,
    normal_turn_lines,
    running,
)
from orchestra.drivers.base import (
    ErrorEvent,
    ExecutionError,
    Progress,
    QuotaUpdated,
    RateLimitError,
    Session,
    TurnCompleted,
    TurnInput,
)
from orchestra.drivers.claude import (
    ClaudeDriver,
    ClaudeDriverError,
    ClaudeNotFoundError,
    KernelMcpServer,
    LeanMode,
)
from orchestra.kernel.context import render_contract
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import TaskDispatched
from process_support import pid_alive

from support import task_spec

NOW = datetime(2026, 1, 1, tzinfo=UTC)
RESET = datetime(2026, 12, 8, 3, 20, tzinfo=UTC)  # unix 1796700000


def is_terminal(event: object) -> bool:
    return isinstance(event, TurnCompleted | ErrorEvent)


def result_with(**changes: Any) -> dict[str, Any]:
    data: dict[str, Any] = fixture("normal_turn")["result"]
    return {**data, **changes}


# ------------------------------------------------------------------------------ launch


async def test_open_starts_claude_in_the_worktree_with_the_expected_flags(tmp_path: Path) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    fake = FakeClaude(tmp_path)
    fake.standard()
    spec = make_spec(worktree, effort="low", instructions="Contract.")
    async with running(fake, tmp_path) as driver:
        session = await driver.open(spec)
        assert session == Session(id=SESSION)
        (argv,) = fake.argvs()
        assert argv[:7] == [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--model",
            "haiku",
        ]
        assert argv[argv.index("--effort") + 1] == "low"
        assert argv[argv.index("--session-id") + 1] == SESSION
        assert "--resume" not in argv
        assert "--dangerously-skip-permissions" in argv
        assert "--strict-mcp-config" not in argv
        assert Path(fake.cwds()[0]).resolve() == worktree.resolve()


async def test_contract_reaches_the_file_byte_for_byte(tmp_path: Path) -> None:
    text = '合同 "quoted" it\'s\nline two\r\nline three with 中文 and $VAR %PATH%\n'
    contract = render_contract(
        task_spec("T-0001"),
        TaskDispatched(task="T-0001", vendor=Vendor.CLAUDE, model="worker", reason="test"),
    )
    text += contract
    fake = FakeClaude(tmp_path)
    async with running(fake, tmp_path) as driver:
        await driver.open(make_spec(tmp_path, instructions=text))
        (argv,) = fake.argvs()
        path = Path(argv[argv.index("--append-system-prompt-file") + 1])
        assert path.read_bytes() == text.encode("utf-8")
        assert text not in " ".join(argv)


async def test_no_instructions_means_no_contract_flag(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    async with running(fake, tmp_path) as driver:
        await driver.open(make_spec(tmp_path))
        assert "--append-system-prompt-file" not in fake.argvs()[0]


async def test_lean_mode_limits_mcp_to_the_kernel_server(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    kernel = KernelMcpServer(name="orchestra", command="python", args=("-m", "orc"))
    lean = LeanMode(kernel_mcp=kernel, extra_args=("--some-flag",))
    async with running(fake, tmp_path, lean=lean) as driver:
        await driver.open(make_spec(tmp_path))
        (argv,) = fake.argvs()
        assert "--strict-mcp-config" in argv
        config = Path(argv[argv.index("--mcp-config") + 1])
        assert '"orchestra"' in config.read_text(encoding="utf-8")
        assert argv[-3] == "--some-flag" and argv[-2] == "--settings"  # no attribution


async def test_a_bare_session_never_gets_the_kernel_server(tmp_path: Path) -> None:
    """Naming a conversation once claimed a seat and asked for an approval (T-046): the config a
    bare session starts with lists no MCP server, though its driver carries the kernel's."""
    fake = FakeClaude(tmp_path)
    kernel = KernelMcpServer(name="orchestra", command="python", args=("-m", "orc"))
    lean = LeanMode(kernel_mcp=kernel, extra_args=("--allowedTools", "mcp__orchestra"))
    async with running(fake, tmp_path, lean=lean) as driver:
        await driver.open(make_spec(tmp_path, bare=True, instructions="Name it."))
        (argv,) = fake.argvs()
        config = Path(argv[argv.index("--mcp-config") + 1])
        assert json.loads(config.read_text(encoding="utf-8")) == {"mcpServers": {}}
        assert "mcp__orchestra" not in argv and argv[argv.index("--tools") + 1] == ""


async def test_permission_prompts_can_be_left_on(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    async with running(fake, tmp_path, skip_permissions=False) as driver:
        await driver.open(make_spec(tmp_path))
        assert "--dangerously-skip-permissions" not in fake.argvs()[0]


async def test_resume_uses_the_given_session_id(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    async with running(fake, tmp_path) as driver:
        session = await driver.resume("11111111-1111-4111-8111-111111111111", make_spec(tmp_path))
        (argv,) = fake.argvs()
        assert argv[argv.index("--resume") + 1] == session.id
        assert "--session-id" not in argv
        with pytest.raises(ClaudeDriverError, match="already open"):
            await driver.resume(session.id, make_spec(tmp_path))


async def test_missing_executable_gives_cause_and_next_step(tmp_path: Path) -> None:
    from orchestra.drivers.claude import ClaudeCommand  # noqa: PLC0415

    command = ClaudeCommand(argv=(str(tmp_path / "no-such-claude.exe"),))
    driver = ClaudeDriver(command=command, runtime_dir=tmp_path / "rt")
    try:
        with pytest.raises(ClaudeDriverError, match=r"claude --version"):
            await driver.open(make_spec(tmp_path))
    finally:
        await driver.aclose()


def test_locate_error_is_a_driver_error() -> None:
    assert issubclass(ClaudeNotFoundError, ClaudeDriverError)


# ------------------------------------------------------------------------------ turns


async def test_session_started_is_emitted_once_and_init_info_is_exposed(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        assert driver.init_info(session) is None
        for _ in range(2):
            await driver.send(session, TurnInput(text="go"))
            await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        info = driver.init_info(session)
        assert info is not None
        assert info.mcp_servers == ("orchestra",)
        assert (info.skill_count, info.plugin_count) == (3, 2)
        assert info.model == "claude-haiku-5-5"
        # Both turns were consumed above; nothing but the first init announced the session.
        await driver.close(session)
        assert [e async for e in driver.events(session)] == []


async def test_second_turn_reuses_the_process_and_numbers_turns(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        pid = driver.process_pid(session)
        first = await driver.send(session, TurnInput(text="one"))
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        second = await driver.send(session, TurnInput(text="two"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        assert (first.id, second.id) == ("turn-0001", "turn-0002")
        assert driver.process_pid(session) == pid
        assert fake.user_texts() == ["one", "two"]
        assert len(fake.argvs()) == 1
        assert isinstance(events[-1], TurnCompleted)
        assert events[-1].turn == second


async def test_message_text_is_written_as_a_stream_json_user_message(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    text = '带 "引号"\n和换行'
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text=text))
        await collect(driver, session, is_terminal)
    (message,) = [m for m in fake.received() if m["type"] == "user"]
    uuid = message.pop("uuid")  # the receipt id (T-156)
    assert isinstance(uuid, str) and uuid
    assert message == {"type": "user", "message": {"role": "user", "content": text}}


async def test_images_are_named_in_the_message_text(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    image = tmp_path / "shot.png"
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="Look.", images=(image,)))
        await collect(driver, session, is_terminal)
    (text,) = fake.user_texts(1)
    assert text.startswith("Look.") and str(image) in text


async def test_send_while_a_turn_runs_is_refused_with_advice(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.add("user", emit=[fixture("normal_turn")["init"]])  # never finishes
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="slow"))
        with pytest.raises(ClaudeDriverError, match="steer"):
            await driver.send(session, TurnInput(text="another"))


async def test_unknown_and_closed_sessions_are_refused(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    async with running(fake, tmp_path) as driver:
        with pytest.raises(ClaudeDriverError, match="Unknown Claude session"):
            await driver.send(Session(id="nope"), TurnInput(text="x"))
        session = await driver.open(make_spec(tmp_path))
        await driver.close(session)
        await driver.close(session)  # a second close is harmless
        with pytest.raises(ClaudeDriverError, match="closed"):
            await driver.send(session, TurnInput(text="x"))
        with pytest.raises(ClaudeDriverError, match="Unknown"):
            driver.events(Session(id="nope"))


async def test_large_init_line_does_not_break_the_reader(tmp_path: Path) -> None:
    lines = normal_turn_lines()
    lines[0] = {**lines[0], "_pad": 300_000}
    fake = FakeClaude(tmp_path)
    fake.standard(lines)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
    assert isinstance(events[-1], TurnCompleted)


async def test_noise_lines_are_ignored_and_claude_requests_are_refused(tmp_path: Path) -> None:
    lines: list[dict[str, Any]] = [
        {"$raw": "not json at all"},
        {"$raw": "[1, 2]"},
        {"type": "control_request", "request_id": "perm-1", "request": {"subtype": "can_use_tool"}},
        {"type": "assistant", "message": {"content": "malformed"}},
        *normal_turn_lines(),
    ]
    fake = FakeClaude(tmp_path)
    fake.standard(lines)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        assert isinstance(events[-1], TurnCompleted)
        assert await await_until(
            lambda: any(m.get("type") == "control_response" for m in fake.received())
        )
    (reply,) = [m for m in fake.received() if m.get("type") == "control_response"]
    assert reply["response"]["request_id"] == "perm-1"
    assert reply["response"]["subtype"] == "error"


async def test_progress_is_dropped_when_the_queue_is_full(tmp_path: Path) -> None:
    lines = normal_turn_lines()[:1]
    texts = [
        {**normal_turn_lines()[5], "message": {"content": [{"type": "text", "text": f"t{i}"}]}}
        for i in range(5)
    ]
    fake = FakeClaude(tmp_path)
    fake.standard([*lines, *texts, normal_turn_lines()[-1]])
    async with running(fake, tmp_path, event_queue_size=2) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        assert await await_until(lambda: driver.dropped_progress(session) == 5)
        events = await collect(driver, session, is_terminal)
    assert [e.kind for e in events] == ["turn.started", "session.started", "turn.completed"]


async def test_subagent_text_is_not_progress(tmp_path: Path) -> None:
    sub = {**normal_turn_lines()[5], "parent_tool_use_id": "toolu_0009"}
    lines = [*normal_turn_lines()[:5], sub, normal_turn_lines()[-1]]
    fake = FakeClaude(tmp_path)
    fake.standard(lines)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
    assert not any(isinstance(e, Progress) for e in events)


# ------------------------------------------------------------------------------ steer


def steer_scenario(fake: FakeClaude) -> None:
    data = fixture("normal_turn")
    fake.add("user", contains="slow", times=1, emit=[data["init"], data["tool_use"]])
    final = {**data["text"], "message": {"content": [{"type": "text", "text": "DONE\n\nBANANA"}]}}
    fake.add(
        "user",
        contains="BANANA",
        emit=[final, {**data["result"], "result": "DONE\n\nBANANA", "num_turns": 3}],
    )


async def test_steer_writes_a_second_message_into_the_running_turn(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    steer_scenario(fake)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        events = await collect(driver, session, lambda e: e.kind == "tool_step")
        assert events[-1].kind == "tool_step"
        assert await driver.steer(session, turn, TurnInput(text="end with BANANA")) is True
        events = await collect(driver, session, is_terminal)
        done = events[-1]
        assert isinstance(done, TurnCompleted)
        assert done.text == "DONE\n\nBANANA"
        assert fake.user_texts() == ["run slow thing", "end with BANANA"]
        # After the turn is over, steering is refused and writes nothing.
        assert await driver.steer(session, turn, TurnInput(text="late")) is False
        assert len(fake.user_texts()) == 2


async def test_steer_for_another_turn_is_refused(tmp_path: Path) -> None:
    from orchestra.drivers.base import Turn  # noqa: PLC0415

    fake = FakeClaude(tmp_path)
    steer_scenario(fake)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="run slow thing"))
        assert await driver.steer(session, Turn(id="turn-9999"), TurnInput(text="BANANA")) is False
        assert len(fake.user_texts(1)) == 1


# ------------------------------------------------------------------------------ interrupt


def interrupt_scenario(fake: FakeClaude, *, answer: str) -> None:
    data = fixture("normal_turn")
    fake.add("user", contains="slow", times=1, emit=[data["init"], data["tool_use"]])
    body: dict[str, Any] = {"subtype": answer, "request_id": "$REQ"}
    reply = {"type": "control_response", "response": body}
    if answer == "error":
        body["error"] = "unsupported"
        fake.add("control", subtype="interrupt", emit=[reply])
    elif answer == "success":
        aborted = result_with(is_error=True, subtype="error_during_execution", result="")
        fake.add("control", subtype="interrupt", emit=[reply, aborted])
    fake.add("user", contains="again", emit=normal_turn_lines()[1:])


async def test_interrupt_sends_a_control_request_and_the_session_continues(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    interrupt_scenario(fake, answer="success")
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        await collect(driver, session, lambda e: e.kind == "tool_step")
        pid = driver.process_pid(session)
        await driver.interrupt(session, turn)
        (request,) = fake.controls("interrupt")
        assert request["request"] == {"subtype": "interrupt"}
        assert driver.process_pid(session) == pid
        await driver.send(session, TurnInput(text="again"))
        events = await collect(driver, session, is_terminal)
        assert isinstance(events[-1], TurnCompleted)
        assert not any(isinstance(e, ErrorEvent) for e in events)  # no error for the interrupt
        assert len(fake.argvs()) == 1


@pytest.mark.parametrize("answer", ["silent", "error"])
async def test_interrupt_that_is_not_honoured_ends_the_process_tree(
    tmp_path: Path, answer: str
) -> None:
    fake = FakeClaude(tmp_path)
    interrupt_scenario(fake, answer=answer)
    async with running(fake, tmp_path, interrupt_timeout=0.5) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="run slow thing"))
        await collect(driver, session, lambda e: e.kind == "tool_step")
        (pid,) = fake.pids()
        await driver.interrupt(session, turn)
        assert all_dead([pid])
        assert driver.process_pid(session) is None
        # The next turn starts a new process that resumes the same session.
        await driver.send(session, TurnInput(text="again"))
        events = await collect(driver, session, is_terminal)
        assert isinstance(events[-1], TurnCompleted)
        assert not any(isinstance(e, ErrorEvent) for e in events)
        first, second = fake.argvs(2)
        assert "--session-id" in first and "--resume" not in first
        assert second[second.index("--resume") + 1] == SESSION


async def test_interrupt_of_a_finished_turn_is_ignored(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, is_terminal)
        await driver.interrupt(session, turn)
        assert fake.controls("interrupt") == []


# ------------------------------------------------------------------------------ quota


async def test_read_quota_uses_the_open_session_process(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        await driver.open(make_spec(tmp_path))
        reading = await driver.read_quota()
        assert len(fake.pids()) == 1
    assert [(w.name, w.used_percent) for w in reading.windows] == [
        ("five_hour", 71.9),
        ("weekly", 47.7),
    ]
    assert reading.windows[0].resets_at == datetime(2026, 12, 8, 3, 20, 0, 247604, tzinfo=UTC)


async def test_read_quota_without_a_session_starts_and_stops_a_temporary_process(
    tmp_path: Path,
) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        reading = await driver.read_quota()
        (pid,) = fake.pids()
        assert all_dead([pid])
        (argv,) = fake.argvs()
        assert "--model" not in argv and "--session-id" not in argv
    assert [w.name for w in reading.windows] == ["five_hour", "weekly"]


async def test_read_quota_rounds_to_one_decimal_and_skips_missing_windows(tmp_path: Path) -> None:
    usage = fixture("get_usage")
    limits = usage["response"]["response"]["rate_limits"]
    limits["five_hour"]["utilization_precise"] = 12.3456
    limits["seven_day"] = None
    fake = FakeClaude(tmp_path)
    fake.add("control", subtype="get_usage", emit=[usage])
    async with running(fake, tmp_path) as driver:
        reading = await driver.read_quota()
    assert [(w.name, w.used_percent) for w in reading.windows] == [("five_hour", 12.3)]


async def test_read_quota_failure_explains_cause_and_next_step(tmp_path: Path) -> None:
    error = {
        "type": "control_response",
        "response": {"subtype": "error", "request_id": "$REQ", "error": "not logged in"},
    }
    fake = FakeClaude(tmp_path)
    fake.add("control", subtype="get_usage", emit=[error])
    async with running(fake, tmp_path) as driver:
        with pytest.raises(ClaudeDriverError, match="not logged in") as info:
            await driver.read_quota()
    assert "retry" in str(info.value)


async def test_read_quota_request_timeout(tmp_path: Path) -> None:
    from orchestra.drivers.claude import ClaudeRequestTimeoutError  # noqa: PLC0415

    fake = FakeClaude(tmp_path)  # no rule: get_usage is never answered
    async with running(fake, tmp_path, quota_timeout=0.5) as driver:
        with pytest.raises(ClaudeRequestTimeoutError, match="get_usage"):
            await driver.read_quota()
        (pid,) = fake.pids()
        assert all_dead([pid])


async def test_rate_limit_event_becomes_quota_updated_once_per_change(tmp_path: Path) -> None:
    data = fixture("normal_turn")
    changed = {**data["rate_limit_event"]}
    info = {**changed["rate_limit_info"]}
    windows = {k: {**v} for k, v in info["unifiedWindows"].items()}
    windows["five_hour"]["utilization"] = 0.8
    changed["rate_limit_info"] = {**info, "unifiedWindows": windows}
    lines = [
        data["init"],
        data["rate_limit_event"],
        data["rate_limit_event"],  # unchanged: no second event
        changed,
        data["result"],
    ]
    fake = FakeClaude(tmp_path)
    fake.standard(lines)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
    quotas = [e for e in events if isinstance(e, QuotaUpdated)]
    assert [q.reading.windows[0].used_percent for q in quotas] == [72.0, 80.0]


# ------------------------------------------------------------------------------ errors


async def run_error_turn(tmp_path: Path, lines: list[dict[str, Any]]) -> ErrorEvent:
    fake = FakeClaude(tmp_path)
    fake.standard(lines)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
    event = events[-1]
    assert isinstance(event, ErrorEvent)
    assert event.turn == turn
    return event


async def test_rate_limit_result_carries_the_reset_time(tmp_path: Path) -> None:
    errors = fixture("errors")
    event = await run_error_turn(tmp_path, [errors["rate_limit"]])
    assert isinstance(event.error, RateLimitError)
    assert event.error.resets_at == RESET


async def test_rate_limit_without_a_reset_uses_the_last_known_window_reset(
    tmp_path: Path,
) -> None:
    data = fixture("normal_turn")
    blocked = {**data["rate_limit_event"]}
    blocked["rate_limit_info"] = {**blocked["rate_limit_info"], "status": "rejected"}
    lines = [blocked, fixture("errors")["rate_limit_text"]]
    event = await run_error_turn(tmp_path, lines)
    assert isinstance(event.error, RateLimitError)
    assert event.error.resets_at == RESET


async def test_rate_limit_without_any_reset_is_estimated_from_the_clock(tmp_path: Path) -> None:
    event = await run_error_turn(tmp_path, [fixture("errors")["rate_limit_text"]])
    assert isinstance(event.error, RateLimitError)
    assert event.error.resets_at == NOW + timedelta(minutes=60)


@pytest.mark.parametrize(
    ("name", "category"),
    [("overloaded", "transient"), ("fatal", "fatal"), ("max_turns", "fatal")],
)
async def test_other_error_results_are_classified(tmp_path: Path, name: str, category: str) -> None:
    event = await run_error_turn(tmp_path, [fixture("errors")[name]])
    assert isinstance(event.error, ExecutionError)
    assert event.error.category == category


async def test_unexpected_exit_mid_turn_is_a_transient_error_and_the_session_resumes(
    tmp_path: Path,
) -> None:
    data = fixture("normal_turn")
    fake = FakeClaude(tmp_path)
    fake.add("user", instance=0, emit=[data["init"]], stderr="boom: something broke", exit=3)
    fake.add("user", emit=normal_turn_lines())
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="first"))
        events = await collect(driver, session, is_terminal)
        error = events[-1]
        assert isinstance(error, ErrorEvent)
        assert error.turn == turn
        assert isinstance(error.error, ExecutionError)
        assert error.error.category == "transient"
        raw = str(error.error.raw)
        assert "exited unexpectedly" in raw and "boom" in raw and "Retry" in raw
        assert driver.process_pid(session) is None
        await driver.send(session, TurnInput(text="second"))
        events = await collect(driver, session, is_terminal)
        assert isinstance(events[-1], TurnCompleted)
        first, second = fake.argvs(2)
        assert "--session-id" in first
        assert second[second.index("--resume") + 1] == SESSION


async def test_exit_with_a_limit_message_on_stderr_is_a_rate_limit(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.add("user", stderr="Claude AI usage limit reached|1796700000", exit=1)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
    error = events[-1]
    assert isinstance(error, ErrorEvent)
    assert isinstance(error.error, RateLimitError)
    assert error.error.resets_at == RESET


async def test_idle_exit_emits_an_error_without_a_turn(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.add("user", exit=0)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
    error = events[-1]
    assert isinstance(error, ErrorEvent)


async def test_failed_start_does_not_leave_a_session_behind(tmp_path: Path) -> None:
    from orchestra.drivers.claude import ClaudeCommand  # noqa: PLC0415

    command = ClaudeCommand(argv=(str(tmp_path / "missing.exe"),))
    driver = ClaudeDriver(command=command, runtime_dir=tmp_path / "rt", id_factory=lambda: SESSION)
    try:
        with pytest.raises(ClaudeDriverError):
            await driver.open(make_spec(tmp_path))
        with pytest.raises(ClaudeDriverError, match="Unknown"):
            await driver.send(Session(id=SESSION), TurnInput(text="x"))
    finally:
        await driver.aclose()


# ------------------------------------------------------------------------------ shutdown


async def test_close_leaves_no_fake_claude_process_and_ends_the_event_stream(
    tmp_path: Path,
) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, is_terminal)
        pids = fake.pids()
        assert pids and all(pid_alive(p) for p in pids)
        stream = driver.events(session)
        await driver.close(session)
        assert all_dead(pids)
        assert driver.process_pid(session) is None
        assert [e async for e in stream] == []


async def test_aclose_closes_every_session_and_refuses_new_ones(tmp_path: Path) -> None:
    ids = iter(["a-1", "a-2", "a-3"])
    fake = FakeClaude(tmp_path)
    async with running(fake, tmp_path, id_factory=lambda: next(ids)) as driver:
        first = await driver.open(make_spec(tmp_path))
        second = await driver.open(make_spec(tmp_path))
        pids = fake.wait_pids(2)
        assert len(pids) == 2
        await driver.aclose()
        assert all_dead(pids)
        for s in (first, second):
            assert [e async for e in driver.events(s)] == []
        with pytest.raises(ClaudeDriverError, match="closed"):
            await driver.open(make_spec(tmp_path))


async def test_close_during_a_turn_does_not_report_an_error(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.add("user", emit=[fixture("normal_turn")["init"]])
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="slow"))
        events_task = asyncio.create_task(collect(driver, session, lambda _e: False))
        await asyncio.sleep(0.5)
        await driver.close(session)
        events = await asyncio.wait_for(events_task, 10.0)
    assert not any(isinstance(e, ErrorEvent) for e in events)


async def test_default_clock_and_job_are_created_when_not_given(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    driver = ClaudeDriver(command=fake.command(), runtime_dir=tmp_path / "rt")
    try:
        session = await driver.open(make_spec(tmp_path))
        await driver.close(session)
    finally:
        await driver.aclose()
        for pid in fake.pids():
            assert all_dead([pid])


async def test_stray_results_and_malformed_messages_do_not_disturb_the_session(
    tmp_path: Path,
) -> None:
    lines = normal_turn_lines()
    lines[0] = {**lines[0], "session_id": "some-other-id"}  # logged, not fatal
    lines += [lines[-1], {"type": "result", "usage": "broken"}, {"type": "rate_limit_event"}]
    lines.insert(1, {"type": "system", "subtype": "init", "mcp_servers": "broken"})
    fake = FakeClaude(tmp_path)
    fake.standard(lines)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        assert isinstance(events[-1], TurnCompleted)
        # The session is still usable for another turn after the stray lines.
        await driver.send(session, TurnInput(text="again"))
        events = await collect(driver, session, is_terminal)
        assert isinstance(events[-1], TurnCompleted)


async def test_steer_after_the_process_died_returns_false(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.add("user", emit=[fixture("normal_turn")["init"]], exit=1)
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, is_terminal)
        assert await driver.steer(session, turn, TurnInput(text="more")) is False


RESUME_FAILURE: dict[str, Any] = {
    "type": "result",
    "subtype": "error_during_execution",
    "is_error": True,
    "num_turns": 0,
    "result": "",
    "session_id": "new-id",
    "usage": {},
}


async def test_a_resumed_session_whose_first_turn_fails_empty_is_a_resume_failure(
    tmp_path: Path,
) -> None:
    fake = FakeClaude(tmp_path)
    fake.add(
        "user",
        stderr='Error: --resume requires a valid session ID. Provided value "fake-1" is not a UUID',
        emit=[RESUME_FAILURE],
    )
    async with running(fake, tmp_path) as driver:
        session = await driver.resume("fake-1", make_spec(tmp_path))
        await driver.send(session, TurnInput(text="hi"))
        events = await collect(driver, session, is_terminal)
    error = events[-1]
    assert isinstance(error, ErrorEvent) and isinstance(error.error, ExecutionError)
    assert error.error.resume_failed


async def test_the_same_empty_failure_on_a_new_session_is_an_ordinary_error(
    tmp_path: Path,
) -> None:
    fake = FakeClaude(tmp_path)
    fake.add("user", emit=[RESUME_FAILURE])
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="hi"))
        events = await collect(driver, session, is_terminal)
    error = events[-1]
    assert isinstance(error, ErrorEvent) and isinstance(error.error, ExecutionError)
    assert not error.error.resume_failed


# ------------------------------------------------------------------------------ session env (T-088)

SESSION_ENV = {"ORCHESTRA_TASK_TOKEN": "tok-claude", "ORCHESTRA_PROJECT": "proj-claude"}


async def test_session_env_reaches_the_process_on_open_and_after_a_restart(tmp_path: Path) -> None:
    data = fixture("normal_turn")
    fake = FakeClaude(tmp_path)
    fake.add("user", instance=0, emit=[data["init"]], exit=3)
    fake.add("user", emit=normal_turn_lines())
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path, env=SESSION_ENV))
        await driver.send(session, TurnInput(text="first"))
        await collect(driver, session, is_terminal)
        await driver.send(session, TurnInput(text="second"))  # the process died: restart
        events = await collect(driver, session, is_terminal)
        assert isinstance(events[-1], TurnCompleted)
        first, second = fake.envs(2)
    assert first == SESSION_ENV
    assert second == SESSION_ENV


async def test_session_env_reaches_a_resumed_process(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    async with running(fake, tmp_path) as driver:
        await driver.resume(SESSION, make_spec(tmp_path, env=SESSION_ENV))
        (env,) = fake.envs()
    assert env == SESSION_ENV


def _disallowed(argv: list[str]) -> list[str]:
    start = argv.index("--disallowedTools") + 1
    end = next((i for i in range(start, len(argv)) if argv[i].startswith("--")), len(argv))
    return argv[start:end]


@pytest.mark.parametrize("lean", [LeanMode(strict_mcp=False), None])
async def test_blocked_servers_become_disallowed_tools_on_open_and_resume(
    tmp_path: Path, lean: LeanMode | None
) -> None:
    fake = FakeClaude(tmp_path)
    blocked = ("Orchestra", "plugin:orchestra:orchestra")
    async with running(fake, tmp_path, lean=lean, blocked_mcp_servers=blocked) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.close(session)
        await driver.resume(SESSION, make_spec(tmp_path))
        opened, resumed = fake.argvs(2)
    for argv in (opened, resumed):
        assert "--strict-mcp-config" not in argv
        patterns = _disallowed(argv)
        assert "mcp__orchestra__*" in patterns
        assert "mcp__plugin_orchestra_*" in patterns
        assert "mcp__plugin_orchestra_orchestra__*" in patterns
    assert "--resume" in resumed


async def test_no_blocked_servers_means_no_disallowed_tools_flag(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    async with running(fake, tmp_path, lean=LeanMode()) as driver:
        await driver.open(make_spec(tmp_path))
        (argv,) = fake.argvs()
    assert "--disallowedTools" not in argv
    assert "--strict-mcp-config" in argv


async def test_session_job_closes_on_spawn_failure_and_stop_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import orchestra.drivers.claude.driver as claude_mod  # noqa: PLC0415

    created: list[Any] = []

    class FakeJob:
        def __init__(self) -> None:
            self.closed = 0
            created.append(self)

        def close(self) -> None:
            self.closed += 1

    monkeypatch.setattr(claude_mod, "JobObject", FakeJob)

    async def fail_start(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("spawn failed")

    monkeypatch.setattr(claude_mod.ClaudeProc, "start", fail_start)
    driver = ClaudeDriver(
        runtime_dir=tmp_path / "rt",
        command=FakeClaude(tmp_path).command(),
        session_jobs=True,
    )
    with pytest.raises(OSError, match="spawn failed"):
        await driver.open(make_spec(tmp_path))
    assert len(created) == 2  # driver's job + session's job
    assert created[1].closed == 1

    class FakeProc:
        alive = True

        async def stop(self, _grace: float) -> None:
            raise RuntimeError("stop failed")

    async def ok_start(*_args: Any, **_kwargs: Any) -> Any:
        return FakeProc()

    monkeypatch.setattr(claude_mod.ClaudeProc, "start", ok_start)
    session = await driver.open(make_spec(tmp_path, task="T-0002"))
    with pytest.raises(RuntimeError, match="stop failed"):
        await driver.close(session)
    assert created[2].closed == 1
    await driver.aclose()
    assert created[0].closed == 1
