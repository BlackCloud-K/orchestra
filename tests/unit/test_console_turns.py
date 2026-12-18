"""T-131 (W3): unit tests for turns, confirmation, blind reveal, steer, stop, and approvals."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

from console_support import AT, CONSOLE, ConsoleRun, MemoryBodies
from orchestra.drivers.base import (
    DriverEvent,
    ErrorEvent,
    ExecutionError,
    Progress,
    RateLimitError,
    Session,
    SessionSpec,
    Turn,
    TurnStarted,
)
from orchestra.drivers.fake import (
    FakeDriver,
    Hang,
    Lost,
    NeedsApproval,
    Reply,
    ToolAction,
)
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.commands import ConsoleCommandService
from orchestra.kernel.console.ports import ApprovalClosedError, MemberLaunch, MemberSession
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalKind,
    ApprovalOption,
    ApprovalOutcome,
    ApprovalPrompt,
    ApprovalRef,
    ConversationBody,
    ConversationId,
    MemberBody,
    MessageBody,
    ReleaseReason,
    RoundMode,
    SteerResult,
    StoredMessage,
    StreamFrame,
    TurnEndReason,
    TurnId,
    TurnOutcome,
    TurnPhase,
)
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.payloads import (
    ConsoleSessionReleased,
    ConsoleStopRequested,
    typed_draft,
)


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
    def factory(launch: MemberLaunch) -> MemberSession:
        driver = drivers[launch.member]
        driver.attach_approval(launch.member, launch.approval)
        spec = SessionSpec(
            task=launch.member,
            worktree=launch.cwd,
            model=launch.model or "",
            effort=launch.effort,
        )
        return MemberSession(driver=driver, spec=spec)

    return factory


async def test_claude_resume_failed_rebinds_new_generation_from_zero(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CLAUDE)
    msg1 = sink.console.post(c, [m1])
    bodies.write_message(msg1, _msg("first message"))
    # Simulate an existing bound (released) session on generation 1.
    sink.console.bind(m1, "old-claude-session")
    sink.console.do(ConsoleSessionReleased(member=m1, generation=1, reason=ReleaseReason.IDLE))

    d1 = FakeDriver(
        [
            ExecutionError(category="fatal", raw="session gone", resume_failed=True),
            Reply("recovered answer"),
        ],
        vendor=Vendor.CLAUDE,
    )
    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=_make_factory({m1: d1}),
        chats_root=tmp_path / "chats",
    )

    # First delivery: FakeDriver emits TurnStarted (which does NOT confirm Claude), then
    # ErrorEvent(resume_failed=True). Host ends turn as RESUME_FAILED, cursor stays 0,
    # session_lost=True, and does NOT auto-retry in the same call.
    t1 = await host.deliver(m1, 1)
    assert t1 is not None
    await host.settle()

    assert sink.state.console.turns[t1].outcome is TurnOutcome.FAILED
    assert sink.state.console.turns[t1].reason_code is TurnEndReason.RESUME_FAILED
    assert sink.state.console.members[m1].session_lost
    assert not sink.state.console.members[m1].live
    assert sink.state.console.members[m1].cursor == 0
    assert sink.state.console.members[m1].generation == 1

    # Next explicit delivery binds generation 2 and delivers from cursor 0!
    t2 = await host.deliver(m1, 1)
    assert t2 is not None
    await host.settle()

    assert sink.state.console.members[m1].generation == 2
    assert not sink.state.console.members[m1].session_lost
    assert sink.state.console.turns[t2].outcome is TurnOutcome.COMPLETED
    pkg = bodies.read_package(t2)
    assert pkg is not None and msg1 in pkg.messages
    await host.close()


async def test_delivery_unknown_marks_unconfirmed_and_next_package_marks_resent(
    tmp_path: Path,
) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CLAUDE)
    msg1 = sink.console.post(c, [m1])
    bodies.write_message(msg1, _msg("hello"))

    # Claude TurnStarted does not confirm; Lost() ends stream before any Progress/Completed.
    d1 = FakeDriver([Lost(), Reply("ok")], vendor=Vendor.CLAUDE)
    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=_make_factory({m1: d1}),
        chats_root=tmp_path / "chats",
    )

    t1 = await host.deliver(m1, 1)
    assert t1 is not None
    await host.settle()

    assert sink.state.console.turns[t1].outcome is TurnOutcome.INTERRUPTED
    assert sink.state.console.turns[t1].reason_code is TurnEndReason.DELIVERY_UNKNOWN
    assert sink.state.console.members[m1].cursor == 0
    assert sink.state.console.members[m1].unconfirmed_upto >= sink.state.console.messages[msg1].seq

    # Manual next delivery (e.g. round 2) marks msg1 as resent.
    msg2 = sink.console.post(c, [m1])
    bodies.write_message(msg2, _msg("follow-up"))
    t2 = await host.deliver(m1, 2)
    assert t2 is not None
    await host.settle()

    pkg2 = bodies.read_package(t2)
    assert pkg2 is not None and msg1 in pkg2.resent
    assert "可能已送达" in pkg2.text
    await host.close()


async def test_rate_limit_after_progress_preserves_partial_and_resets_at(tmp_path: Path) -> None:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    views = ConsoleViews(sink, store, clock)
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    msg1 = sink.console.post(c, [m1])
    store.write_message(msg1, _msg("work"))

    resets_at = AT + timedelta(hours=1)

    class PartialRateLimitDriver(FakeDriver):
        async def events(self, s: Session) -> AsyncIterator[DriverEvent]:
            turn = Turn(id=f"{s.id}/1")
            yield TurnStarted(turn=turn)
            yield Progress(turn=turn, text="partial work")
            yield ErrorEvent(turn=turn, error=RateLimitError(resets_at=resets_at, raw="limit"))

    d1 = PartialRateLimitDriver([Hang()], vendor=Vendor.CODEX)
    host = ConsoleSessionHost(
        sink,
        store,
        clock,
        driver_factory=_make_factory({m1: d1}),
        chats_root=tmp_path / "chats",
        progress_seconds=0.0,
    )

    t1 = await host.deliver(m1, 1)
    assert t1 is not None
    await host.settle()

    turn = sink.state.console.turns[t1]
    assert turn.outcome is TurnOutcome.FAILED
    assert turn.reason_code is TurnEndReason.RATE_LIMITED
    assert turn.resets_at == resets_at
    assert turn.message is not None
    stored = store.read_message(turn.message)
    assert stored is not None and stored.text == "partial work" and stored.partial
    view = views.conversation(c)
    assert any(mv.id == turn.message and mv.text == "partial work" for mv in view.messages)
    await host.close()


async def test_blind_round_suppresses_stream_and_reveals_after_all_end(tmp_path: Path) -> None:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    views = ConsoleViews(sink, store, clock)
    lock = asyncio.Lock()

    frames: list[tuple[ConversationId, StreamFrame]] = []

    def on_stream(conv: ConversationId, frame: StreamFrame) -> None:
        frames.append((conv, frame))

    d1 = FakeDriver([Hang(steps=("secret-1",))], vendor=Vendor.CODEX)
    d2 = FakeDriver([Hang(steps=("secret-2",))], vendor=Vendor.CLAUDE)
    host = ConsoleSessionHost(
        sink,
        store,
        clock,
        driver_factory=_make_factory({"C-0001.m1": d1, "C-0001.m2": d2}),
        chats_root=tmp_path / "chats",
        write_lock=lock,
        on_stream=on_stream,
        progress_seconds=0.0,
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

    conv = await cmds.create_conversation(ConversationBody(title="blind"))
    m1 = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CODEX))
    m2 = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CLAUDE))
    await cmds.post(
        conv.id,
        MessageBody(
            client_key="k-blind",
            text="blind question",
            recipients=(m1.id, m2.id),
            mode=RoundMode.BLIND,
        ),
    )
    await asyncio.sleep(0.03)

    # While sealed: zero StreamFrames emitted, and views hide text/chars/steps/partial.
    assert frames == []
    before_view = views.conversation(conv.id)
    assert all(t.partial_text is None and t.steps is None for t in before_view.turns)

    # Complete m1 while m2 is still running -> still sealed.
    await d1.complete(Reply("answer one", steps=(ToolAction("sh", "ls"),)))
    await asyncio.sleep(0.02)
    assert sink.state.console.conversations[conv.id].rounds[1].sealed
    mid_view = views.conversation(conv.id)
    m1_msg = next(m for m in mid_view.messages if m.author == m1.id)
    assert m1_msg.sealed and m1_msg.text == "" and m1_msg.chars is None

    # Complete m2 -> round is revealed automatically!
    await d2.complete(Reply("answer two"))
    await cmds.settle()
    await host.settle()

    assert not sink.state.console.conversations[conv.id].rounds[1].sealed
    after_view = views.conversation(conv.id)
    texts = {m.author: m.text for m in after_view.messages}
    assert texts[m1.id] == "answer one"
    assert texts[m2.id] == "answer two"
    await cmds.aclose()
    await host.close()


async def test_ordered_round_cross_round_extra_delivery(tmp_path: Path) -> None:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    views = ConsoleViews(sink, store, clock)
    lock = asyncio.Lock()

    d1 = FakeDriver([Hang()], vendor=Vendor.CODEX)
    d2 = FakeDriver([Reply("m2 r1"), Reply("m2 r2")], vendor=Vendor.CLAUDE)
    host = ConsoleSessionHost(
        sink,
        store,
        clock,
        driver_factory=_make_factory({"C-0001.m1": d1, "C-0001.m2": d2}),
        chats_root=tmp_path / "chats",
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

    conv = await cmds.create_conversation(ConversationBody(title="extra"))
    m1 = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CODEX))
    m2 = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CLAUDE))

    # Round 1 (ordered: m1 then m2). m1 hangs.
    await cmds.post(
        conv.id,
        MessageBody(client_key="k1", text="r1", recipients=(m1.id, m2.id), mode=RoundMode.ORDERED),
    )
    await asyncio.sleep(0.02)

    # Round 2 (single: m2) opens while m1 is still answering Round 1 -> sets bound_seq for m2!
    await cmds.post(
        conv.id,
        MessageBody(client_key="k2", text="r2", recipients=(m2.id,), mode=RoundMode.SINGLE),
    )
    await asyncio.sleep(0.02)

    # Now m1 finishes Round 1 -> m2 advances Round 1, carrying m1's answer as extra!
    await d1.complete(Reply("late m1 answer"))
    await cmds.settle()
    await host.settle()

    m2_r1_turn = next(
        t for t in sink.state.console.turns.values() if t.member == m2.id and t.round == 1
    )
    assert len(m2_r1_turn.extra) == 1
    pkg_r1 = store.read_package(m2_r1_turn.id)
    assert pkg_r1 is not None and "late m1 answer" in pkg_r1.text

    # m2 also finishes Round 2 afterwards.
    m2_r2_turn = next(
        t for t in sink.state.console.turns.values() if t.member == m2.id and t.round == 2
    )
    assert m2_r2_turn.outcome is TurnOutcome.COMPLETED
    await cmds.aclose()
    await host.close()


async def test_steer_confirmed_written_and_queued_auto_advances(tmp_path: Path) -> None:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    views = ConsoleViews(sink, store, clock)
    lock = asyncio.Lock()

    d_codex = FakeDriver([Hang()], vendor=Vendor.CODEX, steer_results=[True])
    d_claude = FakeDriver([Hang(steps=("work",))], vendor=Vendor.CLAUDE, steer_results=[True])
    d_agy = FakeDriver([Hang(), Reply("queued round answer")], vendor=Vendor.AGY)
    host = ConsoleSessionHost(
        sink,
        store,
        clock,
        driver_factory=_make_factory(
            {"C-0001.m1": d_codex, "C-0001.m2": d_claude, "C-0001.m3": d_agy}
        ),
        chats_root=tmp_path / "chats",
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

    conv = await cmds.create_conversation(ConversationBody(title="steer"))
    m_codex = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CODEX))
    m_claude = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.CLAUDE))
    m_agy = await cmds.add_member(conv.id, MemberBody(vendor=Vendor.AGY))

    await cmds.post(
        conv.id,
        MessageBody(client_key="c1", text="start", recipients=(m_codex.id,), mode=RoundMode.SINGLE),
    )
    await cmds.post(
        conv.id,
        MessageBody(
            client_key="l1", text="start", recipients=(m_claude.id,), mode=RoundMode.SINGLE
        ),
    )
    await cmds.post(
        conv.id,
        MessageBody(client_key="a1", text="start", recipients=(m_agy.id,), mode=RoundMode.SINGLE),
    )
    await asyncio.sleep(0.03)

    # Codex -> INJECTED
    res_codex = await cmds.post(
        conv.id,
        MessageBody(
            client_key="c2", text="steer codex", recipients=(m_codex.id,), mode=RoundMode.SINGLE
        ),
    )
    assert res_codex.steer is SteerResult.INJECTED

    # Claude -> INJECTED (the CLI acknowledged the message as queued)
    res_claude = await cmds.post(
        conv.id,
        MessageBody(
            client_key="l2", text="steer claude", recipients=(m_claude.id,), mode=RoundMode.SINGLE
        ),
    )
    assert res_claude.steer is SteerResult.INJECTED

    # agy -> QUEUED (opens a new single round)
    res_agy = await cmds.post(
        conv.id,
        MessageBody(
            client_key="a2", text="steer agy", recipients=(m_agy.id,), mode=RoundMode.SINGLE
        ),
    )
    assert res_agy.steer is SteerResult.QUEUED

    await d_codex.complete(Reply("codex done"))
    await d_claude.complete(Reply("claude done"))
    await d_agy.complete(Reply("agy initial done"))
    await cmds.settle()
    await host.settle()

    # agy's queued round should have automatically run and completed!
    agy_turns = [t for t in sink.state.console.turns.values() if t.member == m_agy.id]
    assert len(agy_turns) == 2
    assert all(t.outcome is TurnOutcome.COMPLETED for t in agy_turns)
    await cmds.aclose()
    await host.close()


async def test_stop_unconfirmed_recycles_process_before_next_round(tmp_path: Path) -> None:
    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    msg1 = sink.console.post(c, [m1])
    bodies.write_message(msg1, _msg("hang forever"))

    d1 = FakeDriver([Hang(), Reply("after release")], vendor=Vendor.CODEX, ignore_interrupt=True)
    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=_make_factory({m1: d1}),
        chats_root=tmp_path / "chats",
        stop_confirm_seconds=0.03,
    )

    t1 = await host.deliver(m1, 1)
    assert t1 is not None
    await asyncio.sleep(0.02)

    await sink.emit(typed_draft(ConsoleStopRequested(turn=t1), actor=CONSOLE))
    await host.stop(t1)

    assert sink.state.console.turns[t1].outcome is TurnOutcome.UNCONFIRMED
    assert sink.state.console.turns[t1].reason_code is TurnEndReason.STOP_UNCONFIRMED
    # The unconfirmed process is closed by the host itself (T-151): no manual release.
    assert not sink.state.console.members[m1].live
    assert [call.method for call in d1.calls].count("close") == 1

    msg2 = sink.console.post(c, [m1])
    bodies.write_message(msg2, _msg("next"))
    assert await host.deliver(m1, 2) is not None
    await host.settle()
    assert not sink.state.console.members[m1].stale
    t2 = next(t for t in sink.state.console.turns.values() if t.round == 2)
    assert t2.outcome is TurnOutcome.COMPLETED
    await host.close()


async def test_a_stop_still_ends_the_turn_when_cancelling_approvals_fails(
    tmp_path: Path,
) -> None:
    """Report #9: a failing approval broker must not leave the turn stopping forever."""

    class BrokenBroker:
        async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str:
            return prompt.refusal

        async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome:
            raise ApprovalClosedError(f"{approval} closed ({option_id})")

        async def cancel_turn(self, turn: TurnId) -> None:
            raise RuntimeError("broker down")

    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    msg1 = sink.console.post(c, [m1])
    bodies.write_message(msg1, _msg("hang until stopped"))
    d1 = FakeDriver([Hang()], vendor=Vendor.CODEX)
    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=_make_factory({m1: d1}),
        chats_root=tmp_path / "chats",
        approvals=BrokenBroker(),
        stop_confirm_seconds=5,
    )
    t1 = await host.deliver(m1, 1)
    assert t1 is not None
    await asyncio.sleep(0.02)

    await sink.emit(typed_draft(ConsoleStopRequested(turn=t1), actor=CONSOLE))
    await host.stop(t1)
    await host.settle()

    turn = sink.state.console.turns[t1]
    assert turn.phase is TurnPhase.ENDED
    assert not turn.stopping
    await host.close()


async def test_approval_binding_and_broker_decoupling(tmp_path: Path) -> None:
    class FakeBroker:
        def __init__(self, *, allow: bool = True, fail: bool = False) -> None:
            self.bindings: list[ApprovalBinding] = []
            self.cancelled: list[TurnId] = []
            self._allow = allow
            self.fail = fail

        async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str:
            self.bindings.append(binding)
            if self.fail:
                raise RuntimeError("broker down")
            if self._allow:
                return next(o.id for o in prompt.options if o.allow)
            return prompt.refusal

        async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome:
            raise ApprovalClosedError(f"{approval} closed ({option_id})")

        async def cancel_turn(self, turn: TurnId) -> None:
            self.cancelled.append(turn)

    prompt = ApprovalPrompt(
        kind=ApprovalKind.COMMAND,
        title="Run ls",
        detail="ls -la",
        options=(
            ApprovalOption(id="allow", label="Allow", allow=True),
            ApprovalOption(id="deny", label="Deny", allow=False),
        ),
    )

    sink = RunSink()
    bodies = MemoryBodies()
    clock = ManualClock(AT)
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    msg1 = sink.console.post(c, [m1])
    bodies.write_message(msg1, _msg("run tool"))

    d1 = FakeDriver(
        [
            NeedsApproval(prompt=prompt, allowed=Reply("allowed!"), refused=Reply("refused!")),
            NeedsApproval(prompt=prompt, allowed=Reply("allowed!"), refused=Reply("refused!")),
        ],
        vendor=Vendor.CODEX,
    )
    broker = FakeBroker(allow=True)
    host = ConsoleSessionHost(
        sink,
        bodies,
        clock,
        driver_factory=_make_factory({m1: d1}),
        chats_root=tmp_path / "chats",
        approvals=broker,
    )

    t1 = await host.deliver(m1, 1)
    assert t1 is not None
    await host.settle()

    assert len(broker.bindings) == 1
    assert broker.bindings[0] == ApprovalBinding(conversation=c, member=m1, generation=1, turn=t1)
    assert broker.cancelled == [t1]
    ans1 = bodies.read_message(sink.state.console.turns[t1].message or "")
    assert ans1 is not None and ans1.text == "allowed!"

    # Broker raising an error -> falls back to refusal.
    broker.fail = True
    msg2 = sink.console.post(c, [m1])
    bodies.write_message(msg2, _msg("run tool 2"))
    t2 = await host.deliver(m1, 2)
    assert t2 is not None
    await host.settle()
    ans2 = bodies.read_message(sink.state.console.turns[t2].message or "")
    assert ans2 is not None and ans2.text == "refused!"
    assert sink.state.console.turns[t2].phase is TurnPhase.ENDED
    await host.close()


def _msg(text: str) -> StoredMessage:
    return StoredMessage(text=text)
