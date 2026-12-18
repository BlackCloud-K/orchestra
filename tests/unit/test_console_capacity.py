"""Regression tests for Console's front-end session capacity."""

import asyncio
from pathlib import Path
from typing import Literal

import pytest
from test_console_sessions import RunSink

from console_support import AT, MemoryBodies
from orchestra.drivers.base import Session, SessionSpec
from orchestra.drivers.fake import FakeDriver, Reply
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.ports import MemberLaunch, MemberSession
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConsoleConfig
from orchestra.schemas.console import TurnEndReason, TurnOutcome


def _make_host(sink: RunSink, tmp_path: Path, drivers: dict[str, FakeDriver]) -> ConsoleSessionHost:
    def factory(launch: MemberLaunch) -> MemberSession:
        return MemberSession(
            driver=drivers[launch.member],
            spec=SessionSpec(task=launch.member, worktree=launch.cwd, model=launch.model or ""),
        )

    return ConsoleSessionHost(
        sink,
        MemoryBodies(),
        ManualClock(AT),
        driver_factory=factory,
        chats_root=tmp_path / "chats",
        config=ConsoleConfig(max_live_sessions=1),
    )


class GatedOpenDriver(FakeDriver):
    def __init__(self, *, fail: bool = False) -> None:
        super().__init__([Reply("first")], vendor=Vendor.CODEX)
        self.started = asyncio.Event()
        self.ready = asyncio.Event()
        self.fail = fail

    async def open(self, spec: SessionSpec) -> Session:
        self.started.set()
        await self.ready.wait()
        if self.fail:
            raise RuntimeError("fake open failed")
        return await super().open(spec)


@pytest.mark.parametrize("opening", ["success", "failure", "cancel"])
async def test_in_flight_open_uses_a_slot_and_then_advances_waiter(
    tmp_path: Path, opening: Literal["success", "failure", "cancel"]
) -> None:
    sink = RunSink()
    first_chat = sink.console.conversation()
    first = sink.console.member(first_chat, Vendor.CODEX)
    sink.console.post(first_chat, [first])
    second_chat = sink.console.conversation()
    second = sink.console.member(second_chat, Vendor.CLAUDE)
    sink.console.post(second_chat, [second])

    first_driver = GatedOpenDriver(fail=opening == "failure")
    second_driver = FakeDriver([Reply("second")], vendor=Vendor.CLAUDE)
    host = _make_host(sink, tmp_path, {first: first_driver, second: second_driver})

    first_delivery = asyncio.create_task(host.deliver(first, 1))
    try:
        async with asyncio.timeout(5):
            await first_driver.started.wait()
            assert await host.deliver(second, 1) is None
            assert second_driver.calls == []
            if opening == "cancel":
                first_delivery.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first_delivery
            else:
                first_driver.ready.set()
                first_turn = await first_delivery
                assert first_turn is not None
                if opening == "failure":
                    assert (
                        sink.state.console.turns[first_turn].reason_code
                        is TurnEndReason.OPEN_FAILED
                    )
            await host.settle()

        assert not sink.state.console.members[first].live
        assert sink.state.console.members[second].live
        assert any(
            turn.member == second and turn.outcome is TurnOutcome.COMPLETED
            for turn in sink.state.console.turns.values()
        )
    finally:
        first_driver.ready.set()
        await asyncio.gather(first_delivery, return_exceptions=True)
        await host.close()


class GatedCloseDriver(FakeDriver):
    def __init__(self) -> None:
        super().__init__([Reply("idle")], vendor=Vendor.AGY)
        self.closing = asyncio.Event()
        self.closed = asyncio.Event()

    async def close(self, s: Session) -> None:
        self.closing.set()
        await self.closed.wait()
        await super().close(s)


async def test_pressure_eviction_transfers_exactly_one_slot(tmp_path: Path) -> None:
    sink = RunSink()
    chat = sink.console.conversation()
    idle = sink.console.member(chat, Vendor.AGY)
    first = sink.console.member(chat, Vendor.CODEX)
    second = sink.console.member(chat, Vendor.CLAUDE)
    sink.console.post(chat, [idle])
    sink.console.post(chat, [first])
    sink.console.post(chat, [second])

    idle_driver = GatedCloseDriver()
    first_driver = GatedOpenDriver()
    second_driver = FakeDriver([Reply("second")], vendor=Vendor.CLAUDE)
    host = _make_host(
        sink, tmp_path, {idle: idle_driver, first: first_driver, second: second_driver}
    )
    assert await host.deliver(idle, 1) is not None
    await host.settle()

    first_delivery = asyncio.create_task(host.deliver(first, 2))
    second_attempt = asyncio.Event()

    async def deliver_second() -> str | None:
        second_attempt.set()
        return await host.deliver(second, 3)

    try:
        async with asyncio.timeout(5):
            await idle_driver.closing.wait()
            second_delivery = asyncio.create_task(deliver_second())
            try:
                await second_attempt.wait()
                assert not first_driver.started.is_set()
                assert second_driver.calls == []
                idle_driver.closed.set()
                await first_driver.started.wait()
                assert await second_delivery is None
                assert second_driver.calls == []
                first_driver.ready.set()
                assert await first_delivery is not None
                await host.settle()
            finally:
                if not second_delivery.done():
                    second_delivery.cancel()
                await asyncio.gather(second_delivery, return_exceptions=True)

        assert not sink.state.console.members[idle].live
        assert not sink.state.console.members[first].live
        assert sink.state.console.members[second].live
    finally:
        idle_driver.closed.set()
        first_driver.ready.set()
        await asyncio.gather(first_delivery, return_exceptions=True)
        await host.close()
