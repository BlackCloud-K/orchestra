"""Replays of trimmed M0 recordings through the Claude driver (EXE-01, EXE-03, EXE-09)."""

from datetime import UTC, datetime
from pathlib import Path

from claude_support import SESSION, FakeClaude, collect, fixture, make_spec, running
from orchestra.drivers.base import (
    Progress,
    QuotaUpdated,
    QuotaWindow,
    Session,
    SessionStarted,
    TokenUsage,
    ToolStep,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)


async def test_full_turn_produces_the_expected_event_sequence(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        assert session == Session(id=SESSION)
        turn = await driver.send(session, TurnInput(text="Run ping then reply DONE."))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))

    assert [e.kind for e in events] == [
        "turn.started",
        "session.started",
        "quota.updated",
        "tool_step",
        "progress",
        "turn.completed",
    ]
    assert events[0] == TurnStarted(turn=turn)
    assert events[1] == SessionStarted(session=session)
    quota = events[2]
    assert isinstance(quota, QuotaUpdated)
    assert quota.reading.windows == (
        QuotaWindow(
            name="five_hour",
            used_percent=72.0,
            resets_at=datetime(2026, 12, 8, 3, 20, tzinfo=UTC),
        ),
        QuotaWindow(
            name="weekly",
            used_percent=48.0,
            resets_at=datetime(2026, 12, 9, 4, 0, tzinfo=UTC),
        ),
    )
    step, progress, done = events[3], events[4], events[5]
    assert step == ToolStep(turn=turn, name="Bash", summary="ping -n 8 127.0.0.1")
    assert progress == Progress(turn=turn, text="DONE")
    assert isinstance(done, TurnCompleted)
    assert done.turn == turn
    assert done.text == "DONE"


async def test_turn_completed_usage_separates_cache_hits(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard()
    async with running(fake, tmp_path) as driver:
        session = await driver.open(make_spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
    usage = fixture("normal_turn")["result"]["usage"]
    expected = TokenUsage(
        input_tokens=usage["input_tokens"]
        + usage["cache_creation_input_tokens"]
        + usage["cache_read_input_tokens"],
        cached_input_tokens=usage["cache_read_input_tokens"],
        output_tokens=usage["output_tokens"],
    )
    assert expected == TokenUsage(input_tokens=125774, cached_input_tokens=79432, output_tokens=432)
    done = events[-1]
    assert isinstance(done, TurnCompleted)
    assert done.usage == expected
