"""One agy ACP process and the one-shot command runner (EXE-04, EXE-06)."""

import contextlib
import sys
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from pydantic import JsonValue

from agy_support import FakeAgy, await_until
from orchestra.drivers.agy import (
    AgyCommandError,
    AgyDriverError,
    AgyProcessExitedError,
    AgyRequestTimeoutError,
    AgyRpcError,
)
from orchestra.drivers.agy.proc import AcpClient, run_command
from process_support import force_kill

Seen = list[tuple[str, dict[str, JsonValue]]]


@contextlib.asynccontextmanager
async def started(
    fake: FakeAgy,
    tmp_path: Path,
    seen: Seen,
    exits: list[AcpClient],
    *,
    request_timeout: float = 20.0,
    skip_permissions: bool = True,
) -> AsyncGenerator[AcpClient]:
    command = fake.command()
    client = await AcpClient.start(
        list(command.argv),
        cwd=tmp_path,
        env={},
        job=None,
        request_timeout=request_timeout,
        startup_timeout=20.0,
        skip_permissions=skip_permissions,
        on_notification=lambda _c, m, p: seen.append((m, dict(p))),
        on_exit=exits.append,
    )
    try:
        yield client
    finally:
        try:
            await client.kill()
        finally:
            for pid in fake.pids():
                force_kill(pid)


async def test_notifications_reach_handler_and_stop_ends_process(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[{"sessionId": "$SID", "update": {"sessionUpdate": "agent_message_chunk"}}],
        result={"stopReason": "end_turn", "usage": {}},
    )
    seen: Seen = []
    exits: list[AcpClient] = []
    async with started(fake, tmp_path, seen, exits) as client:
        assert client.alive and client.returncode is None
        res = await client.request("session/prompt", {"sessionId": "s", "prompt": []})
        assert res == {"stopReason": "end_turn", "usage": {}}
        assert await await_until(lambda: len(seen) == 1)
        await client.stop(3.0)
        assert not client.alive and client.returncode is not None
    assert exits == []


async def test_permission_request_is_auto_approved_when_skip_permissions(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        updates=[{"$permission_request": {"options": [{"optionId": "allow_once"}]}}],
        result={"stopReason": "end_turn", "usage": {}},
    )
    async with started(fake, tmp_path, [], []) as client:
        await client.request("session/prompt", {"sessionId": "s", "prompt": []})
    responses = [m for m in fake.received() if "result" in m]
    assert responses == [
        {
            "jsonrpc": "2.0",
            "id": 1001,
            "result": {"outcome": {"outcome": "selected", "optionId": "allow_once"}},
        }
    ]


async def test_rpc_error_and_timeout_raise_typed_errors(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_rpc(method="session/new", error={"code": -32602, "message": "bad params"})
    fake.add_rpc(method="session/load", sleep=2.0)
    async with started(fake, tmp_path, [], [], request_timeout=0.3) as client:
        with pytest.raises(AgyRpcError, match="bad params"):
            await client.request("session/new", {})
        with pytest.raises(AgyRequestTimeoutError, match="did not answer session/load"):
            await client.request("session/load", {})


async def test_unexpected_exit_is_reported_with_stderr_tail(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_prompt(
        stderr=(
            "I1207 12:00:00.1 a.go:1] info\n"
            "ERROR: logging before google.Init: I1207 12:00:01 b.go:2] info\n"
            "real problem"
        ),
        exit=4,
    )
    exits: list[AcpClient] = []
    async with started(fake, tmp_path, [], exits) as client:
        with pytest.raises(AgyProcessExitedError, match="exited unexpectedly"):
            await client.request("session/prompt", {})
        assert await await_until(lambda: len(exits) == 1)
        assert client.stderr_tail == "real problem"
        assert client.returncode == 4
        with pytest.raises(AgyProcessExitedError, match="already exited"):
            await client.request("session/prompt", {})


async def test_start_failure_names_the_executable_and_the_next_step(tmp_path: Path) -> None:
    with pytest.raises(AgyDriverError, match=r"agy --version"):
        await AcpClient.start(
            [str(tmp_path / "missing.exe")],
            cwd=tmp_path,
            env={},
            job=None,
            request_timeout=5.0,
            startup_timeout=5.0,
            skip_permissions=True,
            on_notification=lambda _c, _m, _p: None,
            on_exit=lambda _c: None,
        )


async def test_startup_handshake_failure_cleans_up_and_advises(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    fake.add_rpc(method="initialize", exit=2, stderr="not logged in")
    command = fake.command()
    with pytest.raises(AgyDriverError, match=r"start-up handshake.*not logged in"):
        await AcpClient.start(
            list(command.argv),
            cwd=tmp_path,
            env={},
            job=None,
            request_timeout=5.0,
            startup_timeout=5.0,
            skip_permissions=True,
            on_notification=lambda _c, _m, _p: None,
            on_exit=lambda _c: None,
        )


async def test_run_command_returns_output_and_exit_code(tmp_path: Path) -> None:
    code = "import sys; print('out'); sys.stderr.write('I1207 1 x] noise\\nbad\\n'); sys.exit(3)"
    result = await run_command(
        [sys.executable, "-c", code], cwd=tmp_path, env={}, job=None, timeout_s=20, purpose="a test"
    )
    assert (result.returncode, result.stdout.strip(), result.stderr) == (3, "out", "bad")


async def test_run_command_start_failure_and_timeout(tmp_path: Path) -> None:
    with pytest.raises(AgyCommandError, match=r"Could not start.*a test"):
        await run_command(
            [str(tmp_path / "missing.exe")],
            cwd=tmp_path,
            env={},
            job=None,
            timeout_s=5,
            purpose="a test",
        )
    sleeper = "import os, time; print(os.getpid(), flush=True); time.sleep(60)"
    with pytest.raises(AgyCommandError, match=r"did not finish a test within 1 s"):
        await run_command(
            [sys.executable, "-c", sleeper],
            cwd=tmp_path,
            env={},
            job=None,
            timeout_s=1,
            purpose="a test",
        )
