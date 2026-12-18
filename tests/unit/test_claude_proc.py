"""One claude process: control requests, shutdown and reader edge cases (EXE-03, EXE-06)."""

import contextlib
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
from pydantic import JsonValue

from claude_support import FakeClaude, all_dead, await_until, fixture
from orchestra.drivers.claude import ClaudeProcessExitedError, ClaudeRequestTimeoutError
from orchestra.drivers.claude.proc import ClaudeProc
from process_support import force_kill

Seen = list[dict[str, JsonValue]]


@contextlib.asynccontextmanager
async def started(
    fake: FakeClaude, tmp_path: Path, seen: Seen, exits: list[ClaudeProc]
) -> AsyncGenerator[ClaudeProc]:
    command = fake.command()
    proc = await ClaudeProc.start(
        [*command.argv, "--session-id", "s-1"],
        cwd=tmp_path,
        env={},
        job=None,
        on_message=lambda _p, m: seen.append(m),
        on_exit=exits.append,
    )
    try:
        yield proc
    finally:
        try:
            await proc.kill()
        finally:
            for pid in fake.pids():
                force_kill(pid)


async def test_request_gets_its_response_and_other_messages_reach_the_handler(
    tmp_path: Path,
) -> None:
    fake = FakeClaude(tmp_path)
    notice = {"type": "system", "subtype": "commands_changed"}
    fake.add("control", subtype="get_usage", emit=[notice, fixture("get_usage")])
    seen: Seen = []
    async with started(fake, tmp_path, seen, []) as proc:
        reply = await proc.request({"subtype": "get_usage"}, 10.0)
    assert reply.ok and "rate_limits" in reply.body
    assert seen == [notice]


async def test_unmatched_and_malformed_control_responses_are_ignored(tmp_path: Path) -> None:
    stray = {"type": "control_response", "response": {"subtype": "success", "request_id": "other"}}
    broken = {"type": "control_response", "response": "not an object"}
    fake = FakeClaude(tmp_path)
    fake.add("control", subtype="get_usage", emit=[stray, broken, fixture("get_usage")])
    async with started(fake, tmp_path, [], []) as proc:
        reply = await proc.request({"subtype": "get_usage"}, 10.0)
    assert reply.ok


async def test_error_response_is_reported_not_raised(tmp_path: Path) -> None:
    error = {
        "type": "control_response",
        "response": {"subtype": "error", "request_id": "$REQ", "error": "nope"},
    }
    fake = FakeClaude(tmp_path)
    fake.add("control", subtype="interrupt", emit=[error])
    async with started(fake, tmp_path, [], []) as proc:
        reply = await proc.request({"subtype": "interrupt"}, 10.0)
    assert (reply.ok, reply.error) == (False, "nope")


async def test_request_timeout_names_the_request_and_suggests_a_next_step(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)  # never answers
    async with started(fake, tmp_path, [], []) as proc:
        with pytest.raises(ClaudeRequestTimeoutError, match="interrupt") as info:
            await proc.request({"subtype": "interrupt"}, 0.3)
    assert "Retry" in str(info.value)


async def test_request_pending_at_exit_fails_and_exit_handler_runs(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.add("control", subtype="get_usage", stderr="fatal: gone", exit=2)
    exits: list[ClaudeProc] = []
    async with started(fake, tmp_path, [], exits) as proc:
        with pytest.raises(ClaudeProcessExitedError, match="gone"):
            await proc.request({"subtype": "get_usage"}, 10.0)
        assert await await_until(lambda: len(exits) == 1)
        assert not proc.alive
        with pytest.raises(ClaudeProcessExitedError, match="already exited"):
            await proc.send({"type": "user"})


async def test_requests_from_claude_without_an_id_are_dropped(tmp_path: Path) -> None:
    odd = {"type": "control_request", "request": {"subtype": "can_use_tool"}}
    fake = FakeClaude(tmp_path)
    fake.add("control", subtype="get_usage", emit=[odd, fixture("get_usage")])
    async with started(fake, tmp_path, [], []) as proc:
        assert (await proc.request({"subtype": "get_usage"}, 10.0)).ok
    assert not [m for m in fake.received() if m.get("type") == "control_response"]


async def test_stop_closes_stdin_and_expected_exit_is_not_reported(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    exits: list[ClaudeProc] = []
    async with started(fake, tmp_path, [], exits) as proc:
        pids = fake.wait_pids(1)
        await proc.stop(5.0)
        assert all_dead(pids)
        assert proc.returncode == 0
    assert exits == []


async def test_kill_ends_the_process_without_an_exit_report(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    exits: list[ClaudeProc] = []
    async with started(fake, tmp_path, [], exits) as proc:
        pids = fake.wait_pids(1)
        await proc.kill()
        assert all_dead(pids)
    assert exits == []
