"""T-137 (W7): unit tests for ConsoleApprovalBroker."""

import asyncio
from datetime import timedelta
from pathlib import Path

import pytest

from console_support import AT, ConsoleRun, MemoryBodies
from orchestra.drivers.base import SessionSpec
from orchestra.drivers.fake import FakeDriver, NeedsApproval, Reply
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.approvals import (
    CONSOLE_USER,
    KERNEL_ACTOR,
    ConsoleApprovalBroker,
)
from orchestra.kernel.console.commands import ConsoleCommandService
from orchestra.kernel.console.ports import (
    ApprovalBroker,
    ApprovalClosedError,
    MemberLaunch,
    MemberSession,
)
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.reducers.console import restart_payloads
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalKind,
    ApprovalOption,
    ApprovalOutcome,
    ApprovalPrompt,
    ConversationBody,
    MemberBody,
    MessageBody,
    RoundMode,
    TurnOutcome,
)
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.payloads import ConsoleStopRequested, typed_draft

from support import poll_until


class _MemorySink:
    def __init__(self) -> None:
        self._run = ConsoleRun()

    @property
    def state(self) -> KernelState:
        return self._run.state

    @property
    def run(self) -> ConsoleRun:
        return self._run

    async def emit(self, draft: EventDraft) -> Event:
        self._run.run.do_draft(draft)
        return self._run.run.events[-1]


def _prompt(title: str = "Run command") -> ApprovalPrompt:
    return ApprovalPrompt(
        kind=ApprovalKind.COMMAND,
        title=title,
        detail="echo hi",
        options=(
            ApprovalOption(id="allow", label="Allow", allow=True),
            ApprovalOption(id="deny", label="Deny", allow=False),
        ),
    )


def _setup_running_turn(sink: _MemorySink, *, vendor: Vendor = Vendor.CLAUDE) -> ApprovalBinding:
    conv = sink.run.conversation()
    member = sink.run.member(conv, vendor=vendor)
    gen = sink.run.bind(member, f"sess-{member}")
    sink.run.post(conv, [member])
    turn = sink.run.dispatch(member, 1)
    sink.run.start(turn)
    return ApprovalBinding(conversation=conv, member=member, generation=gen, turn=turn)


def test_constructor_validation_and_protocol() -> None:
    sink = _MemorySink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    lock = asyncio.Lock()

    with pytest.raises(ValueError, match="positive"):
        ConsoleApprovalBroker(sink, bodies, clock, lock, 0)

    broker: ApprovalBroker = ConsoleApprovalBroker(sink, bodies, clock, lock, 15)
    assert isinstance(broker, ConsoleApprovalBroker)


async def test_ask_and_resolve_allow_and_deny() -> None:
    sink = _MemorySink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    lock = asyncio.Lock()
    broker = ConsoleApprovalBroker(sink, bodies, clock, write_lock=lock, approval_minutes=30)

    binding = _setup_running_turn(sink)
    prompt = _prompt()

    ask_task = asyncio.create_task(broker.ask(binding, prompt))
    await asyncio.sleep(0)
    if ask_task.done():
        await ask_task

    approvals = sink.state.console.approvals
    assert len(approvals) == 1
    approval_id = next(iter(approvals))
    assert bodies.read_approval(approval_id) == prompt
    assert not lock.locked()

    # Invalid option id leaves approval open
    with pytest.raises(InvalidEventError) as bad_opt:
        await broker.resolve(approval_id, "bogus")
    assert bad_opt.value.code is RejectCode.INVALID_PAYLOAD
    assert sink.state.console.approvals[approval_id].outcome is None

    outcome = await broker.resolve(approval_id, "allow")
    assert outcome is ApprovalOutcome.ALLOWED
    assert await ask_task == "allow"
    assert sink.state.console.approvals[approval_id].outcome is ApprovalOutcome.ALLOWED

    # Duplicate resolve is refused
    with pytest.raises(ApprovalClosedError):
        await broker.resolve(approval_id, "deny")

    # Deny path
    ask_task2 = asyncio.create_task(broker.ask(binding, prompt))
    await asyncio.sleep(0)
    approval_id2 = next(aid for aid in sink.state.console.approvals if aid != approval_id)
    outcome2 = await broker.resolve(approval_id2, "deny")
    assert outcome2 is ApprovalOutcome.DENIED
    assert await ask_task2 == "deny"


async def test_resolve_unknown_closed_turn_and_restart_refused() -> None:
    sink = _MemorySink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    broker = ConsoleApprovalBroker(sink, bodies, clock)

    with pytest.raises(InvalidEventError) as unknown_err:
        await broker.resolve("C-0001.a1", "allow")
    assert unknown_err.value.code is RejectCode.UNKNOWN_OBJECT

    binding = _setup_running_turn(sink)
    ask_task = asyncio.create_task(broker.ask(binding, _prompt()))
    await asyncio.sleep(0)
    approval_id = next(iter(sink.state.console.approvals))

    # Simulate restart recovery closing open approvals
    for payload in restart_payloads(sink.state, AT + timedelta(minutes=1)):
        await sink.emit(typed_draft(payload, actor=KERNEL_ACTOR))
    assert sink.state.console.approvals[approval_id].outcome is ApprovalOutcome.CANCELLED

    with pytest.raises(ApprovalClosedError):
        await broker.resolve(approval_id, "allow")

    ask_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await ask_task


async def test_expiry_timeout_and_clock_expiry_on_resolve() -> None:
    sink = _MemorySink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    broker = ConsoleApprovalBroker(sink, bodies, clock, approval_minutes=0.0005)

    binding = _setup_running_turn(sink)
    prompt = _prompt()
    result = await broker.ask(binding, prompt)
    assert result == prompt.refusal

    approval_id = next(iter(sink.state.console.approvals))
    assert sink.state.console.approvals[approval_id].outcome is ApprovalOutcome.EXPIRED
    with pytest.raises(ApprovalClosedError):
        await broker.resolve(approval_id, "allow")

    # Clock jumps past expires_at before real timeout fires -> resolve marks EXPIRED and refuses
    clock2 = ManualClock(AT)
    broker2 = ConsoleApprovalBroker(sink, bodies, clock2, approval_minutes=30)
    ask_task = asyncio.create_task(broker2.ask(binding, prompt))
    await asyncio.sleep(0)
    approval_id2 = next(aid for aid in sink.state.console.approvals if aid != approval_id)

    clock2.advance(timedelta(minutes=31))
    with pytest.raises(ApprovalClosedError):
        await broker2.resolve(approval_id2, "allow")
    assert sink.state.console.approvals[approval_id2].outcome is ApprovalOutcome.EXPIRED
    assert await ask_task == prompt.refusal


async def test_cancel_turn_task_cancel_and_shutdown() -> None:
    sink = _MemorySink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    broker = ConsoleApprovalBroker(sink, bodies, clock)

    binding = _setup_running_turn(sink)
    prompt = _prompt()

    # cancel_turn wakes waiting ask with refusal
    task1 = asyncio.create_task(broker.ask(binding, prompt))
    await asyncio.sleep(0)
    aid1 = next(iter(sink.state.console.approvals))
    await broker.cancel_turn(binding.turn)
    assert await task1 == prompt.refusal
    assert sink.state.console.approvals[aid1].outcome is ApprovalOutcome.CANCELLED

    # Cancelling ask task directly closes as CANCELLED
    task2 = asyncio.create_task(broker.ask(binding, prompt))
    await asyncio.sleep(0)
    aid2 = next(aid for aid in sink.state.console.approvals if aid != aid1)
    task2.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task2
    assert sink.state.console.approvals[aid2].outcome is ApprovalOutcome.CANCELLED

    # shutdown cancels open approvals and refuses subsequent asks
    task3 = asyncio.create_task(broker.ask(binding, prompt))
    await asyncio.sleep(0)
    aid3 = next(aid for aid in sink.state.console.approvals if aid not in (aid1, aid2))
    await broker.shutdown()
    assert await task3 == prompt.refusal
    assert sink.state.console.approvals[aid3].outcome is ApprovalOutcome.CANCELLED

    count_before = len(sink.state.console.approvals)
    assert await broker.ask(binding, prompt) == prompt.refusal
    assert len(sink.state.console.approvals) == count_before


async def test_binding_validation_and_anti_cross_talk() -> None:
    sink = _MemorySink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    broker = ConsoleApprovalBroker(sink, bodies, clock)

    b1 = _setup_running_turn(sink, vendor=Vendor.CLAUDE)
    b2 = _setup_running_turn(sink, vendor=Vendor.CODEX)

    # Stale generation / wrong member / wrong conversation / stopping turn all refuse immediately
    p = _prompt()
    assert await broker.ask(b1.model_copy(update={"generation": b1.generation + 1}), p) == p.refusal
    assert await broker.ask(b1.model_copy(update={"member": b2.member}), p) == p.refusal
    assert await broker.ask(b1.model_copy(update={"conversation": b2.conversation}), p) == p.refusal
    assert len(sink.state.console.approvals) == 0

    # Concurrent asks from two conversations do not block or cross-talk
    p1 = _prompt("First")
    p2 = _prompt("Second")
    t1 = asyncio.create_task(broker.ask(b1, p1))
    t2 = asyncio.create_task(broker.ask(b2, p2))
    await asyncio.sleep(0)

    ids = sorted(sink.state.console.approvals)
    assert len(ids) == 2
    a1, a2 = ids

    await broker.resolve(a2, "deny")
    assert await t2 == "deny"
    assert not t1.done()

    await broker.resolve(a1, "allow")
    assert await t1 == "allow"

    # Stopping turn refuses new ask without opening
    await sink.emit(typed_draft(ConsoleStopRequested(turn=b1.turn), actor=CONSOLE_USER))
    assert await broker.ask(b1, p1) == p1.refusal
    assert len(sink.state.console.approvals) == 2


async def test_session_host_integration_allow_and_stop(tmp_path: Path) -> None:
    sink = _MemorySink()
    bodies = FileConsoleStore(tmp_path / "console")
    clock = ManualClock(AT)
    lock = asyncio.Lock()
    broker = ConsoleApprovalBroker(sink, bodies, clock, write_lock=lock, approval_minutes=30)

    prompt = _prompt("Allow write")
    driver = FakeDriver(
        [
            NeedsApproval(prompt=prompt, allowed=Reply("done"), refused=Reply("denied")),
            NeedsApproval(prompt=prompt, allowed=Reply("done2"), refused=Reply("denied2")),
        ],
        vendor=Vendor.CODEX,
    )

    def factory(launch: MemberLaunch) -> MemberSession:
        driver.attach_approval(launch.member, launch.approval)
        spec = SessionSpec(
            task=launch.member,
            worktree=launch.cwd,
            model=launch.model or "",
            effort=launch.effort,
        )
        return MemberSession(driver=driver, spec=spec)

    chats_root = tmp_path / "chats"
    views = ConsoleViews(sink, bodies, clock)
    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=factory,
        chats_root=chats_root,
        approvals=broker,
        write_lock=lock,
    )
    commands = ConsoleCommandService(
        sink, bodies, clock, views=views, host=host, chats_root=chats_root, write_lock=lock
    )

    conv = await commands.create_conversation(ConversationBody(title="chat"))
    member = await commands.add_member(conv.id, MemberBody(vendor=Vendor.CODEX))
    assert member.id == "C-0001.m1"

    await commands.post(
        conv.id,
        MessageBody(text="go", recipients=(member.id,), mode=RoundMode.SINGLE, client_key="k1"),
    )

    await poll_until(
        lambda: any(a.outcome is None for a in sink.state.console.approvals.values()),
        limit=2.0,
    )
    aid = next(iter(sink.state.console.approvals))
    await broker.resolve(aid, "allow")

    await poll_until(
        lambda: (
            len(sink.state.console.turns) == 1
            and next(iter(sink.state.console.turns.values())).outcome is TurnOutcome.COMPLETED
        ),
        limit=2.0,
    )

    # Round 2: stopping the turn cancels the open approval and refuses the driver
    await commands.post(
        conv.id,
        MessageBody(text="go2", recipients=(member.id,), mode=RoundMode.SINGLE, client_key="k2"),
    )
    await poll_until(
        lambda: any(a.outcome is None for a in sink.state.console.approvals.values()),
        limit=2.0,
    )
    aid2 = next(a.id for a in sink.state.console.approvals.values() if a.outcome is None)
    turn2 = sink.state.console.approvals[aid2].turn
    await commands.stop(turn2)
    await poll_until(
        lambda: sink.state.console.turns[turn2].outcome is not None,
        limit=2.0,
    )
    assert sink.state.console.approvals[aid2].outcome is ApprovalOutcome.CANCELLED

    await broker.shutdown()
    await commands.aclose()
    await host.close()
