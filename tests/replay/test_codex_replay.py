"""Replays of trimmed M0 recordings through the Codex driver (EXE-01, EXE-10)."""

from pathlib import Path
from typing import Any

from codex_support import THREAD, TURN, FakeCodex, collect, fixture, running
from orchestra.drivers.base import (
    Progress,
    QuotaUpdated,
    SessionSpec,
    SessionStarted,
    TokenUsage,
    ToolStep,
    Turn,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)
from orchestra.drivers.codex import KernelMcpServer


def spec_for(tmp_path: Path) -> SessionSpec:
    return SessionSpec(task="T-0001", worktree=tmp_path, model="gpt-6-luna", effort="low")


async def test_full_turn_produces_the_expected_event_sequence(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    kernel = KernelMcpServer(command="python")
    async with running(fake, kernel_mcp=kernel) as driver:
        session = await driver.open(spec_for(tmp_path))
        turn = await driver.send(session, TurnInput(text="Run ping then reply DONE."))
        assert turn == Turn(id=TURN)
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

        assert [e.kind for e in events] == [
            "session.started",
            "turn.started",
            "tool_step",
            "quota.updated",
            "tool_step",
            "progress",
            "quota.updated",
            "turn.completed",
        ]
        assert events[0] == SessionStarted(session=session)
        assert events[1] == TurnStarted(turn=turn)
        started, finished = events[2], events[4]
        assert isinstance(started, ToolStep)
        assert started.name == "command"
        assert started.summary == "started: \"powershell.exe\" -Command 'ping -n 2 127.0.0.1'"
        assert isinstance(finished, ToolStep)
        assert finished.summary.startswith("completed (exit 0): ")
        assert [e.text for e in events if isinstance(e, Progress)] == ["DONE BANANA"]
        quotas = [e for e in events if isinstance(e, QuotaUpdated)]
        assert [q.reading.windows[0].used_percent for q in quotas] == [3, 4]
        done = events[-1]
        assert isinstance(done, TurnCompleted)
        assert done.turn == turn
        assert done.text == "DONE BANANA"
        # Sum of the three per-call "last" readings; the cumulative "total" must not be used.
        assert done.usage == TokenUsage(
            input_tokens=66821, cached_input_tokens=22016, output_tokens=82
        )

        assert driver.instruction_sources(session) == ("/work/tree/AGENTS.md",)
        assert driver.mcp_startup(session) == {"orchestra": "ready"}
        assert fake.requests("plugin/list") == []


async def test_denied_mcp_call_is_visible_as_failed_tool_step(tmp_path: Path) -> None:
    mcp = fixture("mcp_denied")
    notes = [mcp["started"], mcp["denied"]]
    done: dict[str, Any] = {
        "method": "turn/completed",
        "params": {"threadId": THREAD, "turn": {"id": TURN, "status": "completed", "items": []}},
    }
    fake = FakeCodex(tmp_path)
    fake.standard([*notes, done])
    async with running(fake) as driver:
        session = await driver.open(spec_for(tmp_path))
        await driver.send(session, TurnInput(text="call whoami"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        steps = [e for e in events if isinstance(e, ToolStep)]
        assert [s.name for s in steps] == ["mcp:orchestra/whoami"] * 2
        assert steps[0].summary == "started: whoami"
        # The model may still claim success; the kernel sees the call as failed (EXE-10).
        assert steps[1].summary.startswith("failed: whoami - MCP tool call requires approval")
