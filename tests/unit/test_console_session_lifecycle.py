"""T-151: approval ownership, stop-timeout recycling and idle close of the session host."""

import asyncio
from pathlib import Path

from console_support import AT, CONSOLE, ConsoleRun, MemoryBodies
from orchestra.drivers.base import Session, SessionSpec, Turn, TurnInput
from orchestra.drivers.fake import FakeDriver, Hang, Reply
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.ports import (
    ApprovalClosedError,
    MemberLaunch,
    MemberSession,
)
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalKind,
    ApprovalOption,
    ApprovalOutcome,
    ApprovalPrompt,
    ApprovalRef,
    ReleaseReason,
    StoredMessage,
    TurnEndReason,
    TurnId,
    TurnOutcome,
    TurnPhase,
)
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.payloads import ConsoleSessionReleased, ConsoleStopRequested, typed_draft

from support import poll_until

PROMPT = ApprovalPrompt(
    kind=ApprovalKind.COMMAND,
    title="Run ls",
    detail="ls -la",
    options=(
        ApprovalOption(id="allow", label="Allow", allow=True),
        ApprovalOption(id="deny", label="Deny", allow=False),
    ),
)


class RunSink:
    def __init__(self) -> None:
        self.console = ConsoleRun()
        self.events: list[Event] = []

    @property
    def state(self) -> KernelState:
        return self.console.state

    async def emit(self, draft: EventDraft) -> Event:
        self.console.run.do_draft(draft)
        event = self.console.run.events[-1]
        self.events.append(event)
        return event

    def releases(self) -> list[ConsoleSessionReleased]:
        return [
            ConsoleSessionReleased.model_validate(e.payload)
            for e in self.events
            if e.type == "console.session_released"
        ]


class AllowBroker:
    def __init__(self) -> None:
        self.bindings: list[ApprovalBinding] = []

    async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str:
        self.bindings.append(binding)
        return next(o.id for o in prompt.options if o.allow)

    async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome:
        raise ApprovalClosedError(f"{approval} closed ({option_id})")

    async def cancel_turn(self, turn: TurnId) -> None:
        del turn


def _factory(driver: FakeDriver, launches: list[MemberLaunch]):
    def factory(launch: MemberLaunch) -> MemberSession:
        launches.append(launch)
        spec = SessionSpec(task=launch.member, worktree=launch.cwd, model=launch.model or "")
        return MemberSession(driver=driver, spec=spec)

    return factory


def _msg(text: str) -> StoredMessage:
    return StoredMessage(text=text)


async def test_old_instance_approval_after_resume_is_refused(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    bodies.write_message(sink.console.post(c, [m1]), _msg("one"))
    driver = FakeDriver([Reply("first"), Hang()], vendor=Vendor.CODEX)
    launches: list[MemberLaunch] = []
    broker = AllowBroker()
    host = ConsoleSessionHost(
        sink,
        bodies,
        ManualClock(AT),
        driver_factory=_factory(driver, launches),
        chats_root=tmp_path / "chats",
        approvals=broker,
    )
    assert await host.deliver(m1, 1) is not None
    await host.settle()
    await host.release(m1, ReleaseReason.IDLE)

    bodies.write_message(sink.console.post(c, [m1]), _msg("two"))
    t2 = await host.deliver(m1, 2)
    assert t2 is not None
    await poll_until(lambda: sink.state.console.turns[t2].phase is TurnPhase.STARTED)
    assert len(launches) == 2
    assert sink.state.console.members[m1].session == "fake-1"  # same session id, resumed

    # The closed first process answers late: never bound to the resumed turn.
    assert await launches[0].approval(PROMPT) == "deny"
    assert broker.bindings == []
    # The live instance is bound to its own turn.
    assert await launches[1].approval(PROMPT) == "allow"
    assert [b.turn for b in broker.bindings] == [t2]
    await host.close()


async def test_stop_timeout_recycles_and_resumes_queued_round(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    bodies.write_message(sink.console.post(c, [m1]), _msg("hang forever"))
    driver = FakeDriver([Hang(), Reply("after")], vendor=Vendor.CODEX, ignore_interrupt=True)
    host = ConsoleSessionHost(
        sink,
        bodies,
        ManualClock(AT),
        driver_factory=_factory(driver, []),
        chats_root=tmp_path / "chats",
        stop_confirm_seconds=0.03,
    )
    t1 = await host.deliver(m1, 1)
    assert t1 is not None
    await poll_until(lambda: sink.state.console.turns[t1].phase is TurnPhase.STARTED)
    # Queued behind the running turn.
    bodies.write_message(sink.console.post(c, [m1]), _msg("next"))
    assert await host.deliver(m1, 2) is None

    await sink.emit(typed_draft(ConsoleStopRequested(turn=t1), actor=CONSOLE))
    await host.stop(t1)
    await host.settle()

    assert sink.state.console.turns[t1].reason_code is TurnEndReason.STOP_UNCONFIRMED
    assert [r.reason for r in sink.releases()] == [ReleaseReason.UNCONFIRMED]
    t2 = next(t for t in sink.state.console.turns.values() if t.round == 2)
    assert t2.outcome is TurnOutcome.COMPLETED
    sends = [call for call in driver.calls if call.method == "send"]
    assert len(sends) == 2
    second = sends[1].input
    assert second is not None and "hang forever" not in second.text
    await host.close()


class SendHangDriver(FakeDriver):
    """``send`` never returns, and the first ``close`` hangs until released."""

    def __init__(self, *replies: str) -> None:
        super().__init__([Reply(r) for r in replies or ("ok",)], vendor=Vendor.CODEX)
        self.hang_send = True
        self.close_gate: asyncio.Event | None = None
        self.closed: list[str] = []

    async def send(self, s: Session, inp: TurnInput) -> Turn:
        if self.hang_send:
            await asyncio.Event().wait()
        return await super().send(s, inp)

    async def close(self, s: Session) -> None:
        await asyncio.sleep(0)  # a real close always yields (process wait)
        if self.close_gate is not None:
            await self.close_gate.wait()
        await super().close(s)
        self.closed.append(s.id)


async def test_stop_is_bounded_while_send_hangs(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    bodies.write_message(sink.console.post(c, [m1]), _msg("x"))
    driver = SendHangDriver()
    host = ConsoleSessionHost(
        sink,
        bodies,
        ManualClock(AT),
        driver_factory=_factory(driver, []),
        chats_root=tmp_path / "chats",
        stop_confirm_seconds=0.03,
    )
    t1 = await host.deliver(m1, 1)
    assert t1 is not None
    await asyncio.sleep(0)
    await sink.emit(typed_draft(ConsoleStopRequested(turn=t1), actor=CONSOLE))
    async with asyncio.timeout(5):
        await host.stop(t1)
    turn = sink.state.console.turns[t1]
    assert turn.outcome is TurnOutcome.UNCONFIRMED
    assert not sink.state.console.members[m1].live
    assert driver.closed == ["fake-1"]
    await host.close()


async def test_idle_release_finishes_close_and_hung_close_blocks_rebind(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    bodies.write_message(sink.console.post(c, [m1]), _msg("x"))
    driver = SendHangDriver("first", "second")
    driver.hang_send = False
    driver.close_gate = asyncio.Event()
    host = ConsoleSessionHost(
        sink,
        bodies,
        ManualClock(AT),
        driver_factory=_factory(driver, []),
        chats_root=tmp_path / "chats",
        idle_seconds={Vendor.CODEX: 0.01},
        stop_confirm_seconds=0.05,
    )
    assert await host.deliver(m1, 1) is not None
    await host.settle()
    # Idle fires; close hangs past the bound: no release yet, the member is not re-bound.
    await asyncio.sleep(0.15)
    assert sink.releases() == []
    bodies.write_message(sink.console.post(c, [m1]), _msg("y"))
    assert await host.deliver(m1, 2) is None
    assert [call.method for call in driver.calls].count("resume") == 0

    # The close finishes: released as idle, the queued round runs on a resumed process.
    driver.close_gate.set()
    await poll_until(lambda: driver.closed == ["fake-1"])
    await poll_until(lambda: any(t.round == 2 for t in sink.state.console.turns.values()))
    await host.settle()
    assert [r.reason for r in sink.releases()] == [ReleaseReason.IDLE]
    t2 = next(t for t in sink.state.console.turns.values() if t.round == 2)
    assert t2.outcome is TurnOutcome.COMPLETED
    await host.close()


async def test_idle_release_is_not_cancelled_by_itself(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    bodies.write_message(sink.console.post(c, [m1]), _msg("x"))
    driver = SendHangDriver()
    driver.hang_send = False
    host = ConsoleSessionHost(
        sink,
        bodies,
        ManualClock(AT),
        driver_factory=_factory(driver, []),
        chats_root=tmp_path / "chats",
        idle_seconds={Vendor.CODEX: 0.01},
    )
    assert await host.deliver(m1, 1) is not None
    await host.settle()
    await poll_until(lambda: not sink.state.console.members[m1].live, limit=5)
    assert driver.closed == ["fake-1"]
    assert [r.reason for r in sink.releases()] == [ReleaseReason.IDLE]
    await host.close()
