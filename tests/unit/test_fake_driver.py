import asyncio
import json
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from orchestra.drivers.base import (
    Driver,
    DriverEvent,
    ErrorEvent,
    ExecutionError,
    QuotaReading,
    QuotaWindow,
    RateLimitError,
    SessionSpec,
    TokenUsage,
    Turn,
    TurnCompleted,
    TurnInput,
)
from orchestra.drivers.caps import (
    AGY_CAPABILITIES,
    CLAUDE_CAPABILITIES,
    CODEX_CAPABILITIES,
    capabilities_for,
)
from orchestra.drivers.fake import Crash, Delivery, DriverCall, FakeDriver, Hang, Reply, ToolAction
from orchestra.kernel.clock import ManualClock
from orchestra.schemas.common import Vendor


@pytest.fixture
def spec(tmp_path: Path) -> SessionSpec:
    return SessionSpec(task="T-0001", worktree=tmp_path, model="fake")


async def test_full_delivery_and_call_order(spec: SessionSpec) -> None:
    quota = QuotaReading(windows=(QuotaWindow(name="window", used_percent=12.5),))
    usage = TokenUsage(input_tokens=20, cached_input_tokens=5, output_tokens=11)
    fake = FakeDriver(
        [
            Reply(
                "ready",
                usage=usage,
                steps=("working", ToolAction("write", "wrote example")),
                delivery=Delivery({"src/file.txt": "示例\n"}, {"summary": "完成"}),
                quota=quota,
            )
        ]
    )
    driver: Driver = fake
    session = await driver.open(spec)
    stream = driver.events(session)
    assert (await anext(stream)).kind == "session.started"
    inp = TurnInput(text="Implement it")
    turn = await driver.send(session, inp)
    assert (await anext(stream)).kind == "turn.started"
    assert (await anext(stream)).kind == "progress"
    assert (await anext(stream)).kind == "tool_step"
    assert (await anext(stream)).kind == "quota.updated"
    complete = await anext(stream)
    assert complete == TurnCompleted(turn=turn, text="ready", usage=usage)
    assert TypeAdapter(DriverEvent).validate_json(complete.model_dump_json()) == complete
    assert (spec.worktree / "src/file.txt").read_bytes() == "示例\n".encode()
    report = spec.worktree / ".orchestra-task/report.json"
    assert json.loads(report.read_text(encoding="utf-8")) == {"summary": "完成"}
    assert await driver.read_quota() == quota
    await driver.close(session)
    assert [event async for event in stream] == []
    assert fake.calls == [
        DriverCall("open", spec=spec),
        DriverCall("events", session.id),
        DriverCall("send", session.id, input=inp),
        DriverCall("read_quota"),
        DriverCall("close", session.id),
    ]


async def test_errors_quota_time_and_crash(spec: SessionSpec) -> None:
    errors = (
        ExecutionError(category="fatal", raw={"message": "bad"}),
        ExecutionError(category="transient", raw="upstream unavailable"),
        RateLimitError(resets_at=ManualClock().now(), raw={"response": 429}),
    )
    driver = FakeDriver([*errors, Crash("exit status: 9")])
    session = await driver.resume("existing", spec)
    stream = driver.events(session)
    assert (await anext(stream)).kind == "session.started"
    inp = TurnInput(text="go")
    for idx, error in enumerate(errors, start=1):
        turn = await driver.send(session, inp)
        assert turn.id == f"existing/{idx}"
        assert (await anext(stream)).kind == "turn.started"
        event = await anext(stream)
        assert event == ErrorEvent(turn=turn, error=error)
        assert TypeAdapter(DriverEvent).validate_json(event.model_dump_json()) == event
    turn = await driver.send(session, inp)
    assert (await anext(stream)).kind == "turn.started"
    assert await anext(stream) == ErrorEvent(
        turn=turn, error=ExecutionError(category="fatal", raw="exit status: 9")
    )
    assert [event async for event in stream] == []
    await driver.close(session)


@pytest.mark.parametrize(("vendor", "can_steer"), [(Vendor.CODEX, True), (Vendor.AGY, False)])
async def test_hang_finishes_on_interrupt_and_can_resume(
    spec: SessionSpec, vendor: Vendor, can_steer: bool
) -> None:
    driver = FakeDriver([Hang(), Reply("resumed")], vendor=vendor)
    assert await driver.read_quota() == QuotaReading()
    session = await driver.open(spec)
    inp = TurnInput(text="go")
    turn = await driver.send(session, inp)
    assert await driver.steer(session, turn, inp) is can_steer
    stream = driver.events(session)
    assert (await anext(stream)).kind == "session.started"
    assert (await anext(stream)).kind == "turn.started"
    pending = asyncio.ensure_future(anext(stream, None))
    await driver.interrupt(session, Turn(id="other"))
    with pytest.raises(ValueError, match="busy"):
        await driver.send(session, inp)
    assert not pending.done()
    await driver.interrupt(session, turn)
    assert await pending is None
    resumed = await driver.resume(session.id, spec)
    next_turn = await driver.send(resumed, inp)
    assert next_turn.id == f"{session.id}/2"
    await driver.close(resumed)
    assert await driver.steer(resumed, next_turn, inp) is False
    assert [event.kind async for event in driver.events(resumed)] == [
        "session.started",
        "turn.started",
        "turn.completed",
    ]


async def test_invalid_fake_usage_has_actionable_errors(spec: SessionSpec) -> None:
    driver = FakeDriver([Reply("blocked", delivery=Delivery({"../outside": "oops"}, {}))])
    await driver.resume("fake-1", spec)
    session = await driver.open(spec)
    assert session.id == "fake-2"
    with pytest.raises(ValueError, match="already open"):
        await driver.resume(session.id, spec)
    with pytest.raises(ValueError, match="Unsafe fake delivery"):
        await driver.send(session, TurnInput(text="go"))
    with pytest.raises(ValueError, match="script is exhausted"):
        await driver.send(session, TurnInput(text="go"))
    await driver.close(session)
    with pytest.raises(ValueError, match="Unknown fake session"):
        driver.events(session.model_copy(update={"id": "unknown"}))


def test_initial_capabilities() -> None:
    expected = [
        (
            Vendor.CLAUDE,
            CLAUDE_CAPABILITIES,
            True,
            "get_usage",
            "tenths",
            True,
            True,
            "environment",
            (".claude/skills/",),
            None,
            1,
        ),
        (
            Vendor.CODEX,
            CODEX_CAPABILITIES,
            True,
            "account/rateLimits/read",
            "integer",
            None,
            True,
            "metadata",
            (".agents/skills/", ".codex/skills/"),
            "workspace-write",
            2,
        ),
        (
            Vendor.AGY,
            AGY_CAPABILITIES,
            False,
            "/usage",
            "noisy",
            True,
            False,
            "metadata",
            (".agents/skills/", ".agent/skills/"),
            None,
            2,
        ),
    ]
    for vendor, caps, *values in expected:
        assert capabilities_for(vendor) is caps
        assert caps.reads_agents_md
        assert [
            caps.steer,
            caps.quota_command,
            caps.quota_precision,
            caps.wakeable,
            caps.user_message_hook,
            caps.mcp_session_id,
            caps.skill_directories,
            caps.sandbox,
            caps.concurrency,
        ] == values
