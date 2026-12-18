"""Regression tests for closed Console member driver sessions."""

import asyncio
from pathlib import Path

import pytest
from test_console_sessions import RunSink

from console_support import AT, CONSOLE, MemoryBodies
from orchestra.drivers.base import Session, SessionSpec, Turn, TurnInput
from orchestra.drivers.fake import BadModel, Crash, FakeDriver, Hang, Reply
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.ports import MemberLaunch, MemberSession
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import TurnEndReason, TurnOutcome
from orchestra.schemas.payloads import ConsoleStopRequested, typed_draft


def _host(
    tmp_path: Path, sink: RunSink, driver: FakeDriver, bodies: MemoryBodies
) -> ConsoleSessionHost:
    def factory(launch: MemberLaunch) -> MemberSession:
        return MemberSession(
            driver=driver,
            spec=SessionSpec(task=launch.member, worktree=launch.cwd, model=launch.model or ""),
        )

    return ConsoleSessionHost(
        sink,
        bodies,
        ManualClock(AT),
        driver_factory=factory,
        chats_root=tmp_path / "chats",
    )


@pytest.mark.parametrize(
    ("vendor", "crash", "reason"),
    [
        (Vendor.CODEX, Crash(steps=("partial answer",)), TurnEndReason.CRASHED),
        (Vendor.CLAUDE, Crash(), TurnEndReason.DELIVERY_UNKNOWN),
    ],
)
async def test_crashed_process_resumes_on_next_round(
    tmp_path: Path, vendor: Vendor, crash: Crash, reason: TurnEndReason
) -> None:
    sink = RunSink()
    chat = sink.console.conversation()
    member = sink.console.member(chat, vendor)
    sink.console.post(chat, [member])
    driver = FakeDriver([crash, Reply("next")], vendor=vendor)
    bodies = MemoryBodies()
    host = _host(tmp_path, sink, driver, bodies)

    try:
        first = await host.deliver(member, 1)
        assert first is not None
        await host.settle()
        first_member = sink.state.console.members[member]
        first_turn = sink.state.console.turns[first]
        assert first_turn.reason_code is reason
        if reason is TurnEndReason.CRASHED:
            assert first_turn.message is not None
            partial = bodies.read_message(first_turn.message)
            assert partial is not None and partial.partial and partial.text == "partial answer"
        else:
            assert first_member.cursor == 0
            assert first_member.unconfirmed_upto == first_turn.upto_seq
        assert not first_member.live
        assert not first_member.session_lost
        assert [call.method for call in driver.calls].count("send") == 1

        sink.console.post(chat, [member])
        second = await host.deliver(member, 2)
        assert second is not None
        await host.settle()
        assert sink.state.console.turns[second].outcome is TurnOutcome.COMPLETED
        assert sink.state.console.members[member].session == first_member.session
        assert sink.state.console.members[member].generation == first_member.generation
        assert [call.method for call in driver.calls].count("resume") == 1
    finally:
        await host.close()


async def test_fatal_turn_error_without_process_exit_reuses_session(tmp_path: Path) -> None:
    sink = RunSink()
    chat = sink.console.conversation()
    member = sink.console.member(chat, Vendor.CODEX)
    sink.console.post(chat, [member])
    driver = FakeDriver([BadModel(), Reply("next")], vendor=Vendor.CODEX)
    host = _host(tmp_path, sink, driver, MemoryBodies())

    try:
        first = await host.deliver(member, 1)
        assert first is not None
        await host.settle()
        assert sink.state.console.turns[first].reason_code is TurnEndReason.FAILED
        assert sink.state.console.members[member].live

        sink.console.post(chat, [member])
        second = await host.deliver(member, 2)
        assert second is not None
        await host.settle()
        assert sink.state.console.turns[second].outcome is TurnOutcome.COMPLETED
        assert all(call.method != "resume" for call in driver.calls)
    finally:
        await host.close()


async def test_stop_with_stream_end_releases_process_before_advancing(tmp_path: Path) -> None:
    sent = asyncio.Event()

    class SignaledDriver(FakeDriver):
        async def send(self, s: Session, inp: TurnInput) -> Turn:
            turn = await super().send(s, inp)
            sent.set()
            return turn

    sink = RunSink()
    chat = sink.console.conversation()
    member = sink.console.member(chat, Vendor.CODEX)
    sink.console.post(chat, [member])
    driver = SignaledDriver([Hang(), Reply("next")], vendor=Vendor.CODEX)
    host = _host(tmp_path, sink, driver, MemoryBodies())

    try:
        first = await host.deliver(member, 1)
        assert first is not None
        async with asyncio.timeout(5):
            await sent.wait()
            sink.console.post(chat, [member])
            assert await host.deliver(member, 2) is None
            await sink.emit(typed_draft(ConsoleStopRequested(turn=first), actor=CONSOLE))
            await host.stop(first)
            await host.settle()
        assert sink.state.console.turns[first].outcome is TurnOutcome.STOPPED
        next_turn = next(turn for turn in sink.state.console.turns.values() if turn.round == 2)
        assert next_turn.outcome is TurnOutcome.COMPLETED
        assert [call.method for call in driver.calls].count("resume") == 1
    finally:
        await host.close()
