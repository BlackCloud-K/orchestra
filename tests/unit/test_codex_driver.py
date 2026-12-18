"""Codex driver against a scripted fake app-server (EXE-01, EXE-02, EXE-08, EXE-10, NFR-13)."""

import asyncio
import os
from pathlib import Path
from typing import Any

import pytest

from codex_support import (
    THREAD,
    TURN,
    FakeCodex,
    all_dead,
    collect,
    fixture,
    limits,
    note,
    running,
)
from orchestra.drivers.base import (
    ErrorEvent,
    ExecutionError,
    Progress,
    QuotaUpdated,
    RateLimitError,
    Session,
    SessionSpec,
    SessionStarted,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)
from orchestra.drivers.codex import (
    CodexCommand,
    CodexDriver,
    CodexDriverError,
    CodexNotFoundError,
    KernelMcpServer,
    RequestTimeoutError,
    locate_codex,
)
from orchestra.drivers.codex import driver as codex_driver_module
from orchestra.kernel.context import render_contract
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import TaskDispatched

from support import task_spec

SPEC_KW = {"task": "T-0001", "model": "gpt-6-luna"}


def make_spec(tmp_path: Path, **kwargs: object) -> SessionSpec:
    return SessionSpec.model_validate({**SPEC_KW, "worktree": tmp_path, **kwargs})


def is_terminal(event: object) -> bool:
    return isinstance(event, TurnCompleted | ErrorEvent)


async def test_handshake_and_thread_start_parameters(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    kernel = KernelMcpServer(name="orchestra", command="python", args=("-m", "orc"))
    contract = render_contract(
        task_spec("T-0001"),
        TaskDispatched(task="T-0001", vendor=Vendor.CODEX, model="worker", reason="test"),
    )
    spec = make_spec(tmp_path, instructions=contract, effort="low")
    async with running(fake, kernel_mcp=kernel, disabled_mcp_servers=("github",)) as driver:
        session = await driver.open(spec)
        assert session == Session(id=THREAD)
        received = fake.received()
        assert [m["method"] for m in received[:2]] == ["initialize", "initialized"]
        assert "id" not in received[1]
        assert received[0]["params"]["clientInfo"]["name"] == "orchestra"
        (start,) = fake.requests("thread/start")
        assert start["params"] == {
            "cwd": str(tmp_path),
            "model": "gpt-6-luna",
            "approvalPolicy": "never",
            "sandbox": "workspace-write",
            "developerInstructions": contract,
            "config": {
                "mcp_servers": {
                    "github": {"enabled": False},
                    "orchestra": {
                        "command": "python",
                        "args": ["-m", "orc"],
                        "default_tools_approval_mode": "approve",
                        "enabled": True,
                    },
                }
            },
        }


async def test_thread_start_without_mcp_config_or_instructions(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        await driver.open(make_spec(tmp_path))
        (start,) = fake.requests("thread/start")
        assert set(start["params"]) == {"cwd", "model", "approvalPolicy", "sandbox"}


async def test_turn_start_parameters_and_default_sandbox(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard([])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path, effort="low"))
        turn = await driver.send(session, TurnInput(text="Do it."))
        assert turn.id == TURN
        (start,) = fake.requests("turn/start")
        assert start["params"] == {
            "threadId": THREAD,
            "input": [{"type": "text", "text": "Do it."}],
            "model": "gpt-6-luna",
            "effort": "low",
        }


async def test_network_and_extra_writable_map_to_sandbox_policy(tmp_path: Path) -> None:
    extra = tmp_path / "cache"
    fake = FakeCodex(tmp_path)
    fake.standard([])
    async with running(fake) as driver:
        spec = make_spec(tmp_path, network=True, extra_writable=(extra,))
        session = await driver.open(spec)
        await driver.send(session, TurnInput(text="x"))
        (start,) = fake.requests("turn/start")
        assert start["params"]["sandboxPolicy"] == {
            "type": "workspaceWrite",
            "networkAccess": True,
            "writableRoots": [str(tmp_path), str(extra)],
        }
        (thread,) = fake.requests("thread/start")
        assert thread["params"]["sandbox"] == "workspace-write"
        assert thread["params"]["approvalPolicy"] == "never"


async def test_network_only_keeps_network_off_for_extra_roots(tmp_path: Path) -> None:
    extra = tmp_path / "cache"
    fake = FakeCodex(tmp_path)
    fake.standard([])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path, extra_writable=(extra,)))
        await driver.send(session, TurnInput(text="x", images=(tmp_path / "a.png",)))
        (start,) = fake.requests("turn/start")
        assert start["params"]["sandboxPolicy"]["networkAccess"] is False
        assert start["params"]["input"][1] == {
            "type": "localImage",
            "path": str(tmp_path / "a.png"),
        }


async def test_steer_sends_expected_turn_id(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard([])
    fake.add("turn/steer", result={"turnId": TURN})
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="go"))
        assert await driver.steer(session, turn, TurnInput(text="also BANANA")) is True
        (steer,) = fake.requests("turn/steer")
        assert steer["params"] == {
            "threadId": THREAD,
            "expectedTurnId": TURN,
            "input": [{"type": "text", "text": "also BANANA"}],
        }


async def test_steer_refused_by_server_returns_false(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard([])
    fake.add("turn/steer", error={"code": -32600, "message": "expected turn id mismatch"})
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="go"))
        assert await driver.steer(session, turn, TurnInput(text="late")) is False


async def test_interrupt_sends_turn_id_and_emits_no_completion(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard(
        [note("turn/started", threadId=THREAD, turn={"id": TURN, "status": "inProgress"})]
    )
    interrupted = note(
        "turn/completed",
        threadId=THREAD,
        turn={"id": TURN, "status": "interrupted", "items": [], "error": None},
    )
    fake.add("turn/interrupt", result={}, after=[interrupted, limits(9)])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        turn = await driver.send(session, TurnInput(text="go"))
        started = await collect(driver, session, lambda e: isinstance(e, TurnStarted))
        assert isinstance(started[-1], TurnStarted)
        await driver.interrupt(session, turn)
        (request,) = fake.requests("turn/interrupt")
        assert request["params"] == {"threadId": THREAD, "turnId": TURN}
        # The interrupted completion carries no event; the quota update after it is the marker.
        rest = await collect(driver, session, lambda e: isinstance(e, QuotaUpdated))
        assert [type(e) for e in rest] == [QuotaUpdated]


async def test_read_quota_returns_two_windows(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        reading = await driver.read_quota()
        five_hour, weekly = reading.windows
        assert (five_hour.name, five_hour.used_percent) == ("five_hour", 3)
        assert five_hour.resets_at is not None
        assert five_hour.resets_at.timestamp() == 1796708351
        assert (weekly.name, weekly.used_percent) == ("weekly", 52)
        assert weekly.resets_at is not None
        assert weekly.resets_at.timestamp() == 1796920469
        assert fake.requests("account/rateLimits/read")[0]["params"] == {}


async def test_quota_update_notifications_are_deduplicated(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        quotas = [e for e in events if isinstance(e, QuotaUpdated)]
        assert [q.reading.windows[0].used_percent for q in quotas] == [3, 4]


@pytest.mark.parametrize(
    ("name", "category"),
    [("overloaded", "transient"), ("connection", "transient"), ("unauthorized", "fatal")],
)
async def test_errors_are_classified(tmp_path: Path, name: str, category: str) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard([fixture("errors")[name]])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        error = events[-1]
        assert isinstance(error, ErrorEvent)
        assert error.turn is not None
        assert error.turn.id == TURN
        assert isinstance(error.error, ExecutionError)
        assert error.error.category == category


async def test_usage_limit_error_carries_reset_time_from_latest_reading(tmp_path: Path) -> None:
    full = fixture("normal_turn")["notifications"][8]
    assert full["method"] == "account/rateLimits/updated"
    full["params"]["rateLimits"]["primary"]["usedPercent"] = 100
    fake = FakeCodex(tmp_path)
    fake.standard([full, fixture("errors")["usage_limit"]])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        error = events[-1]
        assert isinstance(error, ErrorEvent)
        assert isinstance(error.error, RateLimitError)
        assert error.error.resets_at.timestamp() == 1796708351
        assert isinstance(error.error.raw, dict)
        assert error.error.raw["codexErrorInfo"] == "usageLimitExceeded"


async def test_usage_limit_without_reading_falls_back_to_default_delay(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard([fixture("errors")["usage_limit"]])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        error = events[-1]
        assert isinstance(error, ErrorEvent)
        assert isinstance(error.error, RateLimitError)
        # ManualClock starts at 2026-01-01T00:00Z; the default delay is 60 minutes.
        assert error.error.resets_at.isoformat() == "2026-01-01T01:00:00+00:00"


async def test_failed_turn_is_classified_once(tmp_path: Path) -> None:
    usage_limit = fixture("errors")["usage_limit"]
    failed = note(
        "turn/completed",
        threadId=THREAD,
        turn={"id": TURN, "status": "failed", "items": [], "error": usage_limit["params"]["error"]},
    )
    fake = FakeCodex(tmp_path)
    fake.standard([usage_limit, failed, limits(7)])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, QuotaUpdated))
        errors = [e for e in events if isinstance(e, ErrorEvent)]
        assert len(errors) == 1
        assert isinstance(errors[0].error, RateLimitError)


async def test_failed_turn_without_error_notification(tmp_path: Path) -> None:
    failed = note(
        "turn/completed",
        threadId=THREAD,
        turn={
            "id": TURN,
            "status": "failed",
            "items": [],
            "error": {"message": "boom", "codexErrorInfo": "serverOverloaded"},
        },
    )
    fake = FakeCodex(tmp_path)
    fake.standard([failed])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        error = events[-1]
        assert isinstance(error, ErrorEvent)
        assert isinstance(error.error, ExecutionError)
        assert error.error.category == "transient"


async def test_retrying_error_is_not_reported(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    notes = [fixture("errors")["retrying"], *fixture("normal_turn")["notifications"]]
    fake.standard(notes)
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        assert isinstance(events[-1], TurnCompleted)
        assert not any(isinstance(e, ErrorEvent) for e in events)


async def test_request_timeout_restarts_server_and_resumes_threads(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("turn/start", instance=0, hang=True)
    fake.add("thread/resume", result=data["thread_start_result"])
    fake.add("turn/start", instance=1, result=data["turn_start_result"])
    async with running(fake, request_timeout=1.0) as driver:
        session = await driver.open(make_spec(tmp_path, instructions="brief"))
        with pytest.raises(RequestTimeoutError, match="restart"):
            await driver.send(session, TurnInput(text="go"))
        first, _second = fake.pids()
        assert all_dead([first])
        (resume,) = fake.requests("thread/resume", instance=1)
        assert resume["params"]["threadId"] == THREAD
        assert resume["params"]["cwd"] == str(tmp_path)
        assert resume["params"]["approvalPolicy"] == "never"
        assert resume["params"]["sandbox"] == "workspace-write"
        assert resume["params"]["developerInstructions"] == "brief"
        assert [m["method"] for m in fake.received(1)[:2]] == ["initialize", "initialized"]
        # The restarted server serves the session again.
        turn = await driver.send(session, TurnInput(text="again"))
        assert turn.id == TURN
        assert len(fake.pids()) == 2
        assert driver.server_pid is not None
        assert fake.requests("plugin/list") == []


async def test_server_crash_mid_turn_reports_transient_error_then_recovers(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("thread/resume", result=data["thread_start_result"])
    started = note("turn/started", threadId=THREAD, turn={"id": TURN, "status": "inProgress"})
    fake.add("turn/start", instance=0, result=data["turn_start_result"], after=[started], exit=True)
    fake.add("turn/start", instance=1, result=data["turn_start_result"])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        error = events[-1]
        assert isinstance(error, ErrorEvent)
        assert isinstance(error.error, ExecutionError)
        assert error.error.category == "transient"
        assert error.turn is not None
        assert error.turn.id == TURN
        await driver.send(session, TurnInput(text="retry"))
        assert len(fake.pids()) == 2
        assert fake.requests("thread/resume", instance=1)


async def test_resume_failure_is_reported_on_the_session(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("thread/resume", error={"code": -32600, "message": "no rollout found"})
    fake.add("turn/start", instance=0, hang=True)
    fake.add("turn/start", instance=1, result=data["turn_start_result"])
    async with running(fake, request_timeout=1.0) as driver:
        session = await driver.open(make_spec(tmp_path))
        with pytest.raises(RequestTimeoutError):
            await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, ErrorEvent))
        error = events[-1]
        assert isinstance(error, ErrorEvent)
        assert isinstance(error.error, ExecutionError)
        assert error.error.category == "fatal"
        assert "no rollout found" in str(error.error.raw)


async def test_explicit_resume_uses_thread_resume(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        session = await driver.resume(THREAD, make_spec(tmp_path))
        assert session.id == THREAD
        (resume,) = fake.requests("thread/resume")
        assert resume["params"]["threadId"] == THREAD
        assert resume["params"]["excludeTurns"] is True
        assert fake.requests("thread/start") == []
        events = await collect(driver, session, lambda e: isinstance(e, SessionStarted))
        assert events == [SessionStarted(session=session)]
        with pytest.raises(CodexDriverError, match="already open"):
            await driver.resume(THREAD, make_spec(tmp_path))


async def test_closing_last_session_ends_the_server_process(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        (pid,) = fake.pids()
        assert driver.server_pid is not None
        await driver.close(session)
        assert driver.server_pid is None
        assert all_dead([pid])
        assert (await collect(driver, session, lambda _: False)) == [
            SessionStarted(session=session)
        ]
        reopened = await driver.open(make_spec(tmp_path))
        assert reopened == session
        assert len(fake.pids()) == 2


async def test_aclose_leaves_no_fake_server_processes(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        pids = fake.pids()
        assert len(pids) == 1
        await driver.aclose()
        assert all_dead(pids)
        assert driver.server_pid is None
        events = await collect(driver, session, lambda _: False)
        assert events == [SessionStarted(session=session)]
        with pytest.raises(CodexDriverError, match="closed"):
            await driver.open(make_spec(tmp_path))


async def test_unknown_session_error_explains_next_step(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        with pytest.raises(CodexDriverError, match="Open it with open"):
            await driver.send(Session(id="nope"), TurnInput(text="x"))


async def test_progress_is_dropped_when_event_queue_is_full(tmp_path: Path) -> None:
    deltas = [
        note("item/agentMessage/delta", threadId=THREAD, turnId=TURN, itemId="m", delta=str(i))
        for i in range(50)
    ]
    done = note(
        "turn/completed",
        threadId=THREAD,
        turn={"id": TURN, "status": "completed", "items": []},
    )
    fake = FakeCodex(tmp_path)
    fake.standard([*deltas, done])
    async with running(fake, event_queue_size=5) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        progress = [e for e in events if isinstance(e, Progress)]
        assert len(progress) < 50
        assert isinstance(events[-1], TurnCompleted)
        assert events[-1].text == "".join(str(i) for i in range(50))


async def test_long_output_lines_are_not_lost(tmp_path: Path) -> None:
    big = "x" * 300_000
    fake = FakeCodex(tmp_path)
    fake.standard(
        [
            note("item/agentMessage/delta", threadId=THREAD, turnId=TURN, itemId="m", delta=big),
            note(
                "turn/completed",
                threadId=THREAD,
                turn={"id": TURN, "status": "completed", "items": []},
            ),
        ]
    )
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        assert [e.text for e in events if isinstance(e, Progress)] == [big]


async def test_server_requests_are_refused_not_ignored(tmp_path: Path) -> None:
    ask: dict[str, Any] = {
        "id": 900,
        "method": "item/commandExecution/requestApproval",
        "params": {},
    }
    fake = FakeCodex(tmp_path)
    fake.add("thread/start", result=fixture("normal_turn")["thread_start_result"])
    fake.add("turn/start", result=fixture("normal_turn")["turn_start_result"], before=[ask])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        reply = None
        for _ in range(200):
            reply = next((m for m in fake.received() if m.get("id") == 900), None)
            if reply is not None:
                break
            await asyncio.sleep(0.05)
        assert reply is not None
        assert reply["error"]["code"] == -32601


async def test_startup_failure_explains_cause_and_next_step(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.add("initialize", hang=True, exit=True, stderr="not logged in")
    async with running(fake, request_timeout=5.0) as driver:
        with pytest.raises(CodexDriverError, match="codex login"):
            await driver.open(make_spec(tmp_path))


async def test_unknown_executable_is_reported(tmp_path: Path) -> None:
    driver = CodexDriver(
        command=CodexCommand(argv=(str(tmp_path / "missing-codex.exe"),)), request_timeout=1.0
    )
    try:
        with pytest.raises(CodexDriverError, match=r"missing-codex\.exe"):
            await driver.open(make_spec(tmp_path))
    finally:
        await driver.aclose()


async def test_driver_never_sends_plugin_list(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, is_terminal)
        await driver.read_quota()
        methods = {m.get("method") for m in fake.received()}
        assert "plugin/list" not in methods
        assert {"initialize", "thread/start", "turn/start", "account/rateLimits/read"} <= methods


def test_locate_codex_builds_native_command_and_env(tmp_path: Path) -> None:
    shim = tmp_path / "codex.cmd"
    package = tmp_path / "node_modules" / "@openai" / "codex"
    exe = package.joinpath(
        "node_modules",
        "@openai",
        "codex-win32-x64",
        "vendor",
        "x86_64-pc-windows-msvc",
        "bin",
        "codex.exe",
    )
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    command = locate_codex(lambda _: str(shim))
    assert command.argv == (str(exe),)
    assert command.env == {
        "CODEX_MANAGED_PACKAGE_ROOT": str(package),
        "CODEX_MANAGED_BY_NPM": "1",
    }


def test_locate_codex_errors_have_cause_and_suggestion(tmp_path: Path) -> None:
    with pytest.raises(CodexNotFoundError, match="npm install -g @openai/codex"):
        locate_codex(lambda _: None, local_app_data=tmp_path)
    with pytest.raises(CodexNotFoundError, match="native binary"):
        locate_codex(lambda _: str(tmp_path / "codex.cmd"), local_app_data=tmp_path)


def test_locate_codex_accepts_direct_exe_on_path(tmp_path: Path) -> None:
    exe = tmp_path / "codex.exe"
    exe.write_bytes(b"")
    command = locate_codex(lambda _: str(exe))
    assert command.argv == (str(exe),)
    assert command.env == {}


def test_locate_codex_finds_newest_desktop_binary(tmp_path: Path) -> None:
    older = tmp_path / "OpenAI" / "Codex" / "bin" / "aaa111" / "codex.exe"
    newer = tmp_path / "OpenAI" / "Codex" / "bin" / "bbb222" / "codex.exe"
    older.parent.mkdir(parents=True)
    newer.parent.mkdir(parents=True)
    older.write_bytes(b"old")
    newer.write_bytes(b"new")
    os.utime(older, (1_000_000, 1_000_000))
    os.utime(newer, (2_000_000, 2_000_000))

    command = locate_codex(lambda _: None, local_app_data=tmp_path)
    assert command.argv == (str(newer),)
    assert command.env == {}


def test_locate_codex_uses_explicit_path_and_errors_if_missing(tmp_path: Path) -> None:
    exe = tmp_path / "custom-codex.exe"
    exe.write_bytes(b"")
    command = locate_codex(lambda _: None, local_app_data=tmp_path, explicit_path=exe)
    assert command.argv == (str(exe),)

    with pytest.raises(CodexNotFoundError, match=r"vendors\.codex\.command"):
        locate_codex(
            lambda _: None,
            local_app_data=tmp_path,
            explicit_path=tmp_path / "missing-codex.exe",
        )


# ---------------------------------------------------------------- T-083 live check follow-ups


def _mcp_note(status: str) -> dict[str, Any]:
    return note("mcpServer/startupStatus/updated", threadId=THREAD, name="orchestra", status=status)


def _turn_done() -> dict[str, Any]:
    return note(
        "turn/completed", threadId=THREAD, turn={"id": TURN, "status": "completed", "items": []}
    )


async def test_a_message_streamed_in_pieces_is_one_progress_text(tmp_path: Path) -> None:
    pieces = ["<pro", "gress>Look", "ing at git</progress>", "\nDone."]
    deltas = [
        note("item/agentMessage/delta", threadId=THREAD, turnId=TURN, itemId="c1", delta=piece)
        for piece in pieces
    ]
    tail = note("item/agentMessage/delta", threadId=THREAD, turnId=TURN, itemId="c2", delta="Final")
    first = note(
        "item/completed",
        threadId=THREAD,
        turnId=TURN,
        item={"type": "agentMessage", "id": "c1", "text": ""},
    )
    fake = FakeCodex(tmp_path)
    fake.standard([*deltas, first, tail, _turn_done()])
    async with running(fake) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, is_terminal)
        texts = [e.text for e in events if isinstance(e, Progress)]
        assert texts == ["<progress>Looking at git</progress>\nDone.", "Final"]


async def test_the_first_turn_waits_for_the_kernel_mcp_server(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    data = fixture("normal_turn")
    fake.add(
        "thread/start",
        result=data["thread_start_result"],
        after=[_mcp_note("starting"), _mcp_note("ready")],
    )
    fake.standard([_turn_done()])
    kernel = KernelMcpServer(command="python")
    async with running(fake, kernel_mcp=kernel, mcp_grace=5.0) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        assert driver.mcp_startup(session) == {"orchestra": "ready"}
        assert isinstance((await collect(driver, session, is_terminal))[-1], TurnCompleted)


async def test_a_kernel_mcp_server_that_stays_starting_delays_only_so_long(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(codex_driver_module, "MCP_READY_TIMEOUT", 0.3)
    fake = FakeCodex(tmp_path)
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"], after=[_mcp_note("starting")])
    fake.standard([_turn_done()])
    kernel = KernelMcpServer(command="python")
    async with running(fake, kernel_mcp=kernel, mcp_grace=5.0) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        assert driver.mcp_startup(session) == {"orchestra": "starting"}
        assert isinstance((await collect(driver, session, is_terminal))[-1], TurnCompleted)
        assert len(fake.requests("turn/start")) == 1


async def test_without_word_of_the_kernel_mcp_server_the_turn_starts_after_the_grace(
    tmp_path: Path,
) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard([_turn_done()])
    kernel = KernelMcpServer(command="python")
    async with running(fake, kernel_mcp=kernel, mcp_grace=0.2) as driver:
        session = await driver.open(make_spec(tmp_path))
        loop = asyncio.get_running_loop()
        began = loop.time()
        await driver.send(session, TurnInput(text="go"))
        assert loop.time() - began >= 0.15
        assert isinstance((await collect(driver, session, is_terminal))[-1], TurnCompleted)


# ------------------------------------------------------------------------------ session env (T-088)

ENV_ONE = {"ORCHESTRA_TASK_TOKEN": "tok-one", "ORCHESTRA_PROJECT": "proj-one"}
ENV_TWO = {"ORCHESTRA_TASK_TOKEN": "tok-two", "ORCHESTRA_PROJECT": "proj-two"}


def _thread_result(thread_id: str) -> dict[str, Any]:
    result: dict[str, Any] = fixture("normal_turn")["thread_start_result"]
    result["thread"]["id"] = thread_id
    result["thread"]["sessionId"] = thread_id
    return result


def _shell_set(params: dict[str, Any]) -> dict[str, str]:
    return params["config"]["shell_environment_policy"]["set"]


async def test_each_thread_carries_its_own_env_and_the_server_gets_none(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.add("thread/start", times=1, result=_thread_result("thread-a"))
    fake.add("thread/start", times=1, result=_thread_result("thread-b"))
    kernel = KernelMcpServer(name="orchestra", command="python", env={"KEEP": "1"})
    async with running(fake, kernel_mcp=kernel) as driver:
        await driver.open(make_spec(tmp_path, env=ENV_ONE))
        await driver.open(make_spec(tmp_path, task="T-0002", env=ENV_TWO))
        first, second = fake.requests("thread/start")
        (server_env,) = fake.server_envs()
    assert _shell_set(first["params"]) == ENV_ONE
    assert _shell_set(second["params"]) == ENV_TWO
    one_mcp = first["params"]["config"]["mcp_servers"]["orchestra"]["env"]
    two_mcp = second["params"]["config"]["mcp_servers"]["orchestra"]["env"]
    assert one_mcp == {"KEEP": "1", **ENV_ONE}
    assert two_mcp == {"KEEP": "1", **ENV_TWO}
    assert server_env == {}


async def test_thread_env_is_sent_again_on_resume_and_after_a_server_restart(
    tmp_path: Path,
) -> None:
    fake = FakeCodex(tmp_path)
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("turn/start", instance=0, hang=True)
    fake.add("thread/resume", result=data["thread_start_result"])
    fake.add("turn/start", instance=1, result=data["turn_start_result"])
    async with running(fake, request_timeout=1.0) as driver:
        session = await driver.open(make_spec(tmp_path, env=ENV_ONE))
        with pytest.raises(RequestTimeoutError, match="restart"):
            await driver.send(session, TurnInput(text="go"))
        (restarted,) = fake.requests("thread/resume", instance=1)
        await driver.close(session)
        await driver.resume(session.id, make_spec(tmp_path, env=ENV_ONE))
        resumes = fake.requests("thread/resume")
        server_envs = fake.server_envs()
    assert len(resumes) == 2  # one after the restart, one asked for
    assert _shell_set(restarted["params"]) == ENV_ONE
    assert all(_shell_set(resume["params"]) == ENV_ONE for resume in resumes)
    assert len(server_envs) >= 2
    assert all(env == {} for env in server_envs)


async def test_no_session_env_sends_no_shell_policy(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    async with running(fake) as driver:
        await driver.open(make_spec(tmp_path))
        (start,) = fake.requests("thread/start")
    assert "config" not in start["params"]


async def test_block_orchestra_disables_only_orchestra_servers(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    servers = {
        "orchestra": {"command": "orchestra", "args": ["mcp", "--harness", "codex"]},
        "Orchestra-Dev": {"command": "uv", "args": ["run", "x"]},
        "relay": {"command": "C:\\tools\\orchestra.exe", "args": ["mcp"]},
        "github": {"command": "gh", "args": ["mcp", "--token-file", "x"]},
        "notion": {"url": "https://example.invalid/mcp"},
    }
    fake.add("config/read", result={"config": {"mcp_servers": servers}})
    async with running(fake, block_orchestra_mcp=True) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.close(session)
        await driver.resume(session.id, make_spec(tmp_path))
    for start in (*fake.requests("thread/start"), *fake.requests("thread/resume")):
        mcp = start["params"]["config"]["mcp_servers"]
        assert mcp == {
            "orchestra": {"enabled": False},
            "Orchestra-Dev": {"enabled": False},
            "relay": {"enabled": False},
        }
