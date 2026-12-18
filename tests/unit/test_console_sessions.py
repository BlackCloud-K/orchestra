"""T-131 (W3): unit tests for ConsoleSessionHost, pool management, cwd, recovery, and lifecycle."""

import asyncio
from pathlib import Path

from console_support import AT, CONSOLE, ConsoleRun, MemoryBodies, RefusingBroker
from orchestra.drivers.base import Session, SessionSpec
from orchestra.drivers.fake import FakeDriver, Hang, Reply, ScriptStep, SendFailure
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.commands import ConsoleCommandService
from orchestra.kernel.console.ports import MemberLaunch, MemberSession, SessionHost
from orchestra.kernel.console.sessions import ConsoleSessionHost, effective_cwd
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConsoleConfig
from orchestra.schemas.console import (
    ApprovalOutcome,
    ConversationBody,
    MemberBody,
    MemberPatch,
    MessageBody,
    ProjectBody,
    RoundMode,
    StoredConversation,
    StoredProject,
    TurnEndReason,
    TurnOutcome,
)
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.payloads import ConsoleProjectSaved

from support import poll_until


class RunSink:
    """In-memory :class:`EventSink` over :class:`ConsoleRun`."""

    def __init__(self) -> None:
        self.console = ConsoleRun()

    @property
    def state(self) -> KernelState:
        return self.console.state

    async def emit(self, draft: EventDraft) -> Event:
        self.console.run.do_draft(draft)
        return self.console.run.events[-1]


def _make_factory(drivers: dict[str, FakeDriver]):
    launches: list[MemberLaunch] = []

    def factory(launch: MemberLaunch) -> MemberSession:
        launches.append(launch)
        driver = drivers[launch.member]
        driver.attach_approval(launch.member, launch.approval)
        spec = SessionSpec(
            task=launch.member,
            worktree=launch.cwd,
            model=launch.model or "",
            effort=launch.effort,
        )
        return MemberSession(driver=driver, spec=spec)

    return factory, launches


def test_session_host_satisfies_protocol(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    factory, _ = _make_factory({})
    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=factory,
        chats_root=tmp_path / "chats",
    )
    typed_host: SessionHost = host
    assert typed_host is host


def test_effective_cwd_uses_committed_project_and_chats_root(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    c1 = sink.console.conversation()
    # Even if read_conversation has a stale/uncommitted cwd, effective_cwd uses chats_root/c1.
    bodies.write_conversation(c1, StoredConversation(title="t", cwd="/should/not/be/used"))
    chats_root = tmp_path / "chats"
    cwd1 = effective_cwd(sink.state, bodies, chats_root, c1)
    assert cwd1 == chats_root / c1
    assert cwd1.is_dir()

    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()

    sink.console.do(ConsoleProjectSaved(project="P-0001"), CONSOLE)
    bodies.write_project("P-0001", StoredProject(title="p", path=str(proj_dir)))
    c2 = sink.console.conversation(project="P-0001")
    bodies.write_conversation(c2, StoredConversation(title="t2", cwd="/wrong/override"))
    assert effective_cwd(sink.state, bodies, chats_root, c2) == proj_dir


async def test_recover_writes_restart_payloads_without_calling_driver(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    sink.console.post(c, [m1])
    sink.console.bind(m1, "s-1")
    t1 = sink.console.dispatch(m1, 1)
    sink.console.start(t1)
    a1 = sink.console.open_approval(t1)
    msg2 = sink.console.post(c, [m1], joins_turn=t1)

    called = False

    def fail_factory(launch: MemberLaunch) -> MemberSession:
        nonlocal called
        called = True
        raise AssertionError(f"driver_factory must not be called on recover: {launch}")

    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=fail_factory,
        chats_root=tmp_path / "chats",
    )
    await host.recover()
    await host.settle()

    assert not called
    assert sink.state.console.approvals[a1].outcome is ApprovalOutcome.CANCELLED
    assert sink.state.console.turns[t1].outcome is TurnOutcome.INTERRUPTED
    assert sink.state.console.turns[t1].reason_code is TurnEndReason.RESTART
    assert sink.state.console.messages[msg2].steer is not None
    assert not sink.state.console.members[m1].live
    # No new turn was auto-dispatched.
    assert len(sink.state.console.turns) == 1
    await host.close()


async def test_reading_views_never_calls_driver(tmp_path: Path) -> None:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    views = ConsoleViews(sink, store, clock)
    cmds = ConsoleCommandService(
        sink,
        store,
        clock,
        views=views,
        chats_root=tmp_path / "chats",
    )
    proj = tmp_path / "p"
    proj.mkdir()
    await cmds.save_project(ProjectBody(path=str(proj), title="P"))
    conv = await cmds.create_conversation(ConversationBody(title="C"))
    await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CLAUDE))

    assert views.projects()
    assert views.conversations()
    view = views.conversation(conv.id)
    assert len(view.members) == 1
    await cmds.aclose()


async def test_cross_conversation_same_vendor_concurrent_and_isolated(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)

    c1 = sink.console.conversation()
    m1 = sink.console.member(c1, Vendor.CLAUDE)
    sink.console.post(c1, [m1])

    c2 = sink.console.conversation()
    m2 = sink.console.member(c2, Vendor.CLAUDE)
    sink.console.post(c2, [m2])

    class DistinctFakeDriver(FakeDriver):
        def __init__(self, script: list[ScriptStep], *, prefix: str, vendor: Vendor) -> None:
            super().__init__(script, vendor=vendor)
            self._prefix = prefix

        async def open(self, spec: SessionSpec) -> Session:
            session = await super().open(spec)
            state = self._sessions.pop(session.id)
            renamed = Session(id=f"{self._prefix}-{session.id}")
            self._sessions[renamed.id] = state
            return renamed

    d1 = DistinctFakeDriver([Hang()], prefix="c1", vendor=Vendor.CLAUDE)
    d2 = DistinctFakeDriver([Hang()], prefix="c2", vendor=Vendor.CLAUDE)
    factory, launches = _make_factory({m1: d1, m2: d2})

    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=factory,
        chats_root=tmp_path / "chats",
    )
    t1 = await host.deliver(m1, 1)
    t2 = await host.deliver(m2, 1)
    assert t1 is not None and t2 is not None
    assert sink.state.console.turns[t1].active
    assert sink.state.console.turns[t2].active
    assert sink.state.console.members[m1].session != sink.state.console.members[m2].session
    assert {launch.cwd for launch in launches} == {tmp_path / "chats" / c1, tmp_path / "chats" / c2}

    await poll_until(
        lambda: (
            any(c.method == "send" for c in d1.calls) and any(c.method == "send" for c in d2.calls)
        )
    )
    await d1.complete(Reply("answer 1"))
    await d2.complete(Reply("answer 2"))
    await host.settle()

    assert sink.state.console.turns[t1].outcome is TurnOutcome.COMPLETED
    assert sink.state.console.turns[t2].outcome is TurnOutcome.COMPLETED
    await host.close()


async def test_pool_pressure_evicts_lru_idle_and_queues_when_all_busy(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)

    c1 = sink.console.conversation()
    m1 = sink.console.member(c1, Vendor.CODEX)
    m2 = sink.console.member(c1, Vendor.CLAUDE)
    m3 = sink.console.member(c1, Vendor.AGY)
    sink.console.post(c1, [m1])
    sink.console.post(c1, [m2])
    sink.console.post(c1, [m3])

    d1 = FakeDriver([Hang(), Reply("r1-b")], vendor=Vendor.CODEX)
    d2 = FakeDriver([Hang()], vendor=Vendor.CLAUDE)
    d3 = FakeDriver([Reply("r3")], vendor=Vendor.AGY)
    factory, _ = _make_factory({m1: d1, m2: d2, m3: d3})

    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=factory,
        chats_root=tmp_path / "chats",
        config=ConsoleConfig(max_live_sessions=2),
    )

    t1 = await host.deliver(m1, 1)
    t2 = await host.deliver(m2, 2)
    assert t1 is not None and t2 is not None

    # Both live slots are busy -> m3 must wait (returns None).
    t3 = await host.deliver(m3, 3)
    assert t3 is None
    assert sink.state.console.members[m1].live
    assert sink.state.console.members[m2].live
    assert not sink.state.console.members[m3].live

    # Complete m1 (making m1 idle): host advances m3, evicting m1 with PRESSURE!
    await poll_until(
        lambda: (
            any(c.method == "send" for c in d1.calls) and any(c.method == "send" for c in d2.calls)
        )
    )
    await d1.complete(Reply("r1"))
    await poll_until(
        lambda: (
            not sink.state.console.members[m1].live
            and any(
                t.member == m3 and t.outcome is TurnOutcome.COMPLETED
                for t in sink.state.console.turns.values()
            )
        )
    )

    assert not sink.state.console.members[m1].live
    assert sink.state.console.members[m2].live
    assert not d3.calls or any(c.method == "send" for c in d3.calls)
    assert any(
        t.member == m3 and t.outcome is TurnOutcome.COMPLETED
        for t in sink.state.console.turns.values()
    )

    await d2.complete(Reply("r2"))
    await host.settle()
    await host.close()


async def test_idle_timeout_recycles_and_resumes_with_updated_model_effort(
    tmp_path: Path,
) -> None:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    views = ConsoleViews(sink, store, clock)

    d1 = FakeDriver([Reply("first"), Reply("second")], vendor=Vendor.CODEX)
    factory, launches = _make_factory({"C-0001.m1": d1})
    lock = asyncio.Lock()

    host = ConsoleSessionHost(
        sink,
        store,
        clock,
        driver_factory=factory,
        chats_root=tmp_path / "chats",
        write_lock=lock,
        idle_seconds={Vendor.CODEX: 0.03},
    )
    cmds = ConsoleCommandService(
        sink,
        store,
        clock,
        views=views,
        chats_root=tmp_path / "chats",
        host=host,
        write_lock=lock,
    )

    conv = await cmds.create_conversation(ConversationBody(title="idle"))
    member = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CODEX, model="m-old"))
    await cmds.post(
        conv.id,
        MessageBody(client_key="k1", text="hi", recipients=(member.id,), mode=RoundMode.SINGLE),
    )
    await cmds.settle()
    await host.settle()

    assert sink.state.console.members[member.id].live
    first_session = sink.state.console.members[member.id].session

    # Wait for idle timeout to recycle the process while keeping session id.
    await asyncio.sleep(0.08)
    assert not sink.state.console.members[member.id].live
    assert sink.state.console.members[member.id].session == first_session

    # Update model/effort and post again -> resumes same session id with new launch params.
    await cmds.patch_member(member.id, MemberPatch(model="m-new", effort="high"))
    await cmds.post(
        conv.id,
        MessageBody(
            client_key="k2", text="hi again", recipients=(member.id,), mode=RoundMode.SINGLE
        ),
    )
    await cmds.settle()
    await host.settle()

    assert len(launches) == 2
    assert launches[1].model == "m-new"
    assert launches[1].effort == "high"
    assert any(c.method == "resume" and c.session == first_session for c in d1.calls)
    await cmds.aclose()
    await host.close()


async def test_open_failed_on_factory_error_and_session_conflict(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    m2 = sink.console.member(c, Vendor.CODEX)
    sink.console.post(c, [m1])
    sink.console.post(c, [m2])

    def failing_factory(launch: MemberLaunch) -> MemberSession:
        del launch
        raise RuntimeError("gate P-C failed: vendor unavailable")

    host1 = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=failing_factory,
        chats_root=tmp_path / "chats",
    )
    t1 = await host1.deliver(m1, 1)
    assert t1 is not None
    assert sink.state.console.turns[t1].outcome is TurnOutcome.FAILED
    assert sink.state.console.turns[t1].reason_code is TurnEndReason.OPEN_FAILED
    await host1.close()

    # Session conflict: driver returns a native session already owned by m1.
    class ConflictDriver(FakeDriver):
        async def open(self, spec: SessionSpec) -> Session:
            return await super().resume("shared-native-id", spec)

    sink.console.bind(m1, "shared-native-id")
    d2 = ConflictDriver([], vendor=Vendor.CODEX)
    factory2, _ = _make_factory({m2: d2})
    host2 = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=factory2,
        chats_root=tmp_path / "chats",
    )
    t2 = await host2.deliver(m2, 2)
    assert t2 is not None
    assert sink.state.console.turns[t2].outcome is TurnOutcome.FAILED
    assert sink.state.console.turns[t2].reason_code is TurnEndReason.OPEN_FAILED
    assert not sink.state.console.members[m2].live
    await host2.close()


async def test_ordered_round_via_commands_advances_second_recipient(tmp_path: Path) -> None:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    views = ConsoleViews(sink, store, clock)
    lock = asyncio.Lock()

    d1 = FakeDriver([Reply("from m1")], vendor=Vendor.CLAUDE)
    d2 = FakeDriver([Reply("from m2")], vendor=Vendor.CODEX)
    factory, _ = _make_factory({"C-0001.m1": d1, "C-0001.m2": d2})

    host = ConsoleSessionHost(
        sink,
        store,
        clock,
        driver_factory=factory,
        chats_root=tmp_path / "chats",
        approvals=RefusingBroker(),
        write_lock=lock,
    )
    cmds = ConsoleCommandService(
        sink,
        store,
        clock,
        views=views,
        chats_root=tmp_path / "chats",
        host=host,
        write_lock=lock,
    )

    conv = await cmds.create_conversation(ConversationBody(title="ordered"))
    m1 = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CLAUDE))
    m2 = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CODEX))
    await cmds.post(
        conv.id,
        MessageBody(
            client_key="k-ord",
            text="discuss",
            recipients=(m1.id, m2.id),
            mode=RoundMode.ORDERED,
        ),
    )
    await cmds.settle()
    await host.settle()

    view = views.conversation(conv.id)
    assert [m.author for m in view.messages] == ["user", m1.id, m2.id]
    assert [m.text for m in view.messages] == ["discuss", "from m1", "from m2"]
    # m2's delivery package should include m1's answer.
    m2_turns = [t for t in sink.state.console.turns.values() if t.member == m2.id]
    assert len(m2_turns) == 1
    pkg = store.read_package(m2_turns[0].id)
    assert pkg is not None and "from m1" in pkg.text

    await cmds.aclose()
    await host.close()


async def test_send_failure_leaves_cursor_and_unconfirmed_at_zero(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    sink.console.post(c, [m1])

    d1 = FakeDriver([SendFailure("pipe broken")], vendor=Vendor.CODEX)
    factory, _ = _make_factory({m1: d1})
    host = ConsoleSessionHost(
        sink, bodies, clock, driver_factory=factory, chats_root=tmp_path / "chats"
    )
    t1 = await host.deliver(m1, 1)
    assert t1 is not None
    await host.settle()

    turn = sink.state.console.turns[t1]
    assert turn.outcome is TurnOutcome.FAILED
    assert turn.reason_code is TurnEndReason.SEND_FAILED
    assert sink.state.console.members[m1].cursor == 0
    assert sink.state.console.members[m1].unconfirmed_upto == 0
    await host.close()


async def test_ensure_quota_called_only_for_agy_member_turns(tmp_path: Path) -> None:
    calls: list[Vendor] = []

    async def ensure_quota(vendor: Vendor) -> None:
        calls.append(vendor)

    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    c = sink.console.conversation()
    m_codex = sink.console.member(c, Vendor.CODEX)
    m_agy = sink.console.member(c, Vendor.AGY)
    sink.console.post(c, [m_codex])

    drivers = {
        m_codex: FakeDriver([Reply("from codex")], vendor=Vendor.CODEX),
        m_agy: FakeDriver([Reply("from agy")], vendor=Vendor.AGY),
    }
    factory, _ = _make_factory(drivers)
    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=factory,
        chats_root=tmp_path / "chats",
        ensure_quota=ensure_quota,
    )
    assert await host.deliver(m_codex, 1) is not None
    await host.settle()
    assert calls == []

    sink.console.post(c, [m_agy])
    assert await host.deliver(m_agy, 2) is not None
    await host.settle()
    assert calls == [Vendor.AGY]
    await host.close()
