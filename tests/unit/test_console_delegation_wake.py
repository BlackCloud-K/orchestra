"""T-181: a finished delegation is handed back to the console member that asked for it.

The reducer rules and the pure helpers run over :class:`ConsoleRun`; the effect
(:class:`orchestra.kernel.console.wake.DelegationWake`) runs through the real command service
over a sink that notifies listeners the way the kernel does, with a scripted session host."""

import asyncio
from pathlib import Path

import pytest
from test_console_commands import RunSink, ScriptedHost, body, make

from console_support import AT, CONSOLE, KERNEL, ConsoleRun
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.commands import ConsoleCommandService
from orchestra.kernel.console.delivery import build_delivery
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.personal_asks import INTERRUPTED_REASON, AskPrivateResult, write_result
from orchestra.kernel.ports import EventListener
from orchestra.kernel.reducers.console import (
    handed_notices,
    notice_placement,
    pending_rounds,
    wake_blocker,
    wakeable_asks,
)
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalOutcome,
    AskParent,
    PublicMessage,
    RoundMode,
    SteerResult,
    TurnEndReason,
    TurnOutcome,
)
from orchestra.schemas.events import Event, EventDraft, EventType, UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskDelivered,
    AskFinished,
    AskStarted,
    ConsoleApprovalClosed,
    ConsoleConversationSaved,
    ConsoleDelegationNoticed,
    ConsoleMemberRemoved,
    ConsoleStopRequested,
    typed_draft,
)
from orchestra.schemas.personal import AskSource, AskStatus, ModelReport

MCP = UserActor(entry="mcp")


def source(session: str = "s-1") -> AskSource:
    return AskSource(entry="mcp", vendor=Vendor.CLAUDE, session=session)


def accepted(
    run: ConsoleRun, ask_id: str, session: str = "s-1", *, wake: bool = True, parent: bool = True
) -> AskAccepted:
    from orchestra.kernel.reducers.console import parent_for  # noqa: PLC0415

    owner = parent_for(run.state, source(session)) if parent else None
    return AskAccepted(
        request_key=f"key-{ask_id}",
        source=source(session),
        input_hash="a" * 64,
        items=(AcceptedAsk(id=ask_id, target=Vendor.CODEX, model=ModelReport(requested="m")),),
        at=AT,
        parent=owner,
        wake=wake and owner is not None,
    )


def finish_payload(
    ask_id: str, status: AskStatus = AskStatus.SUCCEEDED, reason: str | None = None
) -> AskFinished:
    return AskFinished(id=ask_id, status=status, answer_chars=4, reason=reason, at=AT)


def ask_done(run: ConsoleRun, ask_id: str, session: str = "s-1", *, wake: bool = True) -> None:
    run.do(accepted(run, ask_id, session, wake=wake), MCP)
    run.do(AskStarted(id=ask_id, at=AT), KERNEL)
    run.do(finish_payload(ask_id), KERNEL)


def notice(
    run: ConsoleRun, member: str, asks: tuple[str, ...], *, joins: str | None = None
) -> ConsoleDelegationNoticed:
    state = run.state
    conversation = member.split(".", maxsplit=1)[0]
    round_number, placed = notice_placement(state, member)
    from orchestra.kernel.reducers.console import next_id  # noqa: PLC0415

    return ConsoleDelegationNoticed(
        message=next_id(state, conversation, "n"),
        round=round_number,
        member=member,
        asks=asks,
        chars=10,
        joins_turn=joins if joins is not None else placed,
        at=AT,
    )


def bound_member() -> tuple[ConsoleRun, str, str]:
    run = ConsoleRun()
    c = run.conversation()
    m = run.member(c)
    run.bind(m, "s-1")
    return run, c, m


# ---------------------------------------------------------------------------- reducers


def test_wake_needs_a_parent_and_old_requests_never_qualify() -> None:
    run, _c, m = bound_member()
    ask_done(run, "Q-1")
    ask_done(run, "Q-2", wake=False)  # accepted by code that did not know the feature
    assert [r.id for r in wakeable_asks(run.state, m)] == ["Q-1"]
    bad = accepted(run, "Q-3").model_copy(update={"parent": None, "wake": True})
    assert run.reject(bad, MCP).code is RejectCode.INVALID_PAYLOAD


def test_an_unfinished_delivered_or_noticed_request_is_not_wakeable() -> None:
    run, _c, m = bound_member()
    run.do(accepted(run, "Q-1"), MCP)
    assert wakeable_asks(run.state, m) == ()  # still queued
    run.do(AskStarted(id="Q-1", at=AT), KERNEL)
    run.do(finish_payload("Q-1"), KERNEL)
    ask_done(run, "Q-2")
    run.do(AskDelivered(ids=("Q-2",), level="delivered", source=source(), at=AT), KERNEL)
    assert [r.id for r in wakeable_asks(run.state, m)] == ["Q-1"]
    run.do(notice(run, m, ("Q-1",)), KERNEL)
    assert wakeable_asks(run.state, m) == ()
    assert (
        run.state.asks["Q-1"].notice
        == run.state.console.conversations[m.split(".")[0]].rounds[1].opener
    )


def test_the_notice_is_a_single_round_message_of_the_service_for_the_member() -> None:
    run, c, m = bound_member()
    ask_done(run, "Q-1")
    run.do(notice(run, m, ("Q-1",)), KERNEL)
    message = run.state.console.messages[f"{c}.n1"]
    assert (message.author, message.recipients, message.mode, message.asks) == (
        "orchestra",
        (m,),
        RoundMode.SINGLE,
        ("Q-1",),
    )
    assert pending_rounds(run.state, m) == (1,)


def test_the_notice_reducer_refuses_what_must_not_be_handed_back() -> None:
    run, c, m = bound_member()
    other = run.member(c)
    run.bind(other, "s-2")
    ask_done(run, "Q-1")
    ask_done(run, "Q-2", wake=False)
    ask_done(run, "Q-3", session="s-2")
    run.do(accepted(run, "Q-4"), MCP)  # not finished
    for asks in (("Q-2",), ("Q-3",), ("Q-4",), ("Q-9",), ("Q-1", "Q-1")):
        assert run.reject(notice(run, m, asks), KERNEL).code in (
            RejectCode.ILLEGAL_TRANSITION,
            RejectCode.UNKNOWN_OBJECT,
            RejectCode.INVALID_PAYLOAD,
        ), asks
    assert run.reject(notice(run, m, ("Q-1",)), CONSOLE).code is RejectCode.NOT_AUTHORIZED
    run.do(notice(run, m, ("Q-1",)), KERNEL)
    again = run.reject(notice(run, m, ("Q-1",)), KERNEL)
    assert again.code is RejectCode.ILLEGAL_TRANSITION and "already handed back" in again.reason


def test_a_removed_member_and_a_deleted_conversation_are_handed_nothing() -> None:
    run, c, m = bound_member()
    ask_done(run, "Q-1")
    run.do(ConsoleConversationSaved(conversation=c, hidden=True), CONSOLE)
    assert wake_blocker(run.state, m) == "the conversation is deleted"
    assert run.reject(notice(run, m, ("Q-1",)), KERNEL).code is RejectCode.ILLEGAL_TRANSITION
    run.do(ConsoleConversationSaved(conversation=c, hidden=False), CONSOLE)
    run.do(ConsoleMemberRemoved(member=m), CONSOLE)
    assert wake_blocker(run.state, m) == "the member was removed"
    assert run.reject(notice(run, m, ("Q-1",)), KERNEL).code is RejectCode.ILLEGAL_TRANSITION


def test_a_stop_holds_the_member_until_the_user_writes_to_it() -> None:
    run, c, m = bound_member()
    run.post(c, [m])
    turn = run.dispatch(m, 1)
    run.start(turn)
    ask_done(run, "Q-1")
    run.do(ConsoleStopRequested(turn=turn), CONSOLE)
    assert run.state.console.members[m].wake_held
    assert "stopped" in (wake_blocker(run.state, m) or "")
    assert run.reject(notice(run, m, ("Q-1",)), KERNEL).code is RejectCode.ILLEGAL_TRANSITION
    run.end(turn, TurnOutcome.STOPPED, TurnEndReason.STOPPED, answer=False, chars=None)
    assert run.state.console.members[m].wake_held  # the end of the turn does not release it
    run.post(c, [m])
    assert not run.state.console.members[m].wake_held
    assert wake_blocker(run.state, m) is None
    assert [r.id for r in wakeable_asks(run.state, m)] == ["Q-1"]  # still waiting for its notice


def test_an_open_approval_blocks_the_wake_and_closing_it_frees_it() -> None:
    run, c, m = bound_member()
    run.post(c, [m])
    turn = run.dispatch(m, 1)
    run.start(turn)
    approval = run.open_approval(turn)
    assert wake_blocker(run.state, m) == f"approval {approval} is open"
    run.do(
        ConsoleApprovalClosed(
            approval=approval, outcome=ApprovalOutcome.ALLOWED, option="a", at=AT
        ),
        CONSOLE,
    )
    assert wake_blocker(run.state, m) is None


def test_a_notice_goes_to_the_running_turn_else_an_unsent_round_else_a_new_round() -> None:
    run, c, m = bound_member()
    assert notice_placement(run.state, m) == (1, None)  # nothing yet: the next round
    run.post(c, [m])
    assert notice_placement(run.state, m) == (1, None)  # joins the round no turn took
    turn = run.dispatch(m, 1)
    run.start(turn)
    assert notice_placement(run.state, m) == (1, turn)  # joins the running turn
    run.do(ConsoleStopRequested(turn=turn), CONSOLE)
    assert notice_placement(run.state, m) == (2, None)  # a stopping turn takes nothing
    run.end(turn, TurnOutcome.STOPPED, TurnEndReason.STOPPED, answer=False, chars=None)
    assert notice_placement(run.state, m) == (2, None)


def test_a_notice_cannot_join_a_round_that_was_started_or_a_stopping_turn() -> None:
    run, c, m = bound_member()
    run.post(c, [m])
    turn = run.dispatch(m, 1)
    run.start(turn)
    run.end(turn)
    ask_done(run, "Q-1")
    stale = notice(run, m, ("Q-1",)).model_copy(update={"round": 1})
    assert run.reject(stale, KERNEL).code is RejectCode.INVALID_PAYLOAD


def test_the_cursor_passing_a_notice_is_what_hands_it_over() -> None:
    run, c, m = bound_member()
    ask_done(run, "Q-1")
    run.do(notice(run, m, ("Q-1",)), KERNEL)
    assert handed_notices(run.state, m) == ()
    turn = run.dispatch(m, 1)
    assert handed_notices(run.state, m) == ()  # dispatched is not delivered
    run.start(turn)
    assert [r.id for r in handed_notices(run.state, m)] == ["Q-1"]
    run.do(AskDelivered(ids=("Q-1",), level="delivered", source=source(), at=AT), KERNEL)
    assert handed_notices(run.state, m) == ()
    del c


def test_a_notice_is_for_its_member_alone_in_the_packages() -> None:
    texts = [
        PublicMessage(seq=2, id="C-0001.n1", author="user", round=1, text="hello"),
        PublicMessage(
            seq=3,
            id="C-0001.n2",
            author="orchestra",
            round=1,
            text="Q-1 finished",
            audience="C-0001.m1",
        ),
    ]
    mine = build_delivery("C-0001.m1", 1, 0, 1, texts, bound_seq=None, max_chars=10_000)
    theirs = build_delivery("C-0001.m2", 1, 0, 1, texts, bound_seq=None, max_chars=10_000)
    assert mine is not None and theirs is not None
    assert "Q-1 finished" in mine.text and "Orchestra" in mine.text
    assert "Q-1 finished" not in theirs.text and theirs.messages == ("C-0001.n1",)


# ---------------------------------------------------------------------------- the effect


class NotifySink(RunSink):
    """A :class:`RunSink` that tells its listeners about every committed event."""

    def __init__(self) -> None:
        super().__init__()
        self.listeners: list[EventListener] = []

    def subscribe(self, listener: EventListener) -> None:
        self.listeners.append(listener)

    async def emit(self, draft: EventDraft) -> Event:
        event = await super().emit(draft)
        for listener in list(self.listeners):
            await listener(event, self.state)
        return event


class Wake:
    def __init__(
        self, tmp_path: Path, *, steer: SteerResult = SteerResult.INJECTED, settle: float = 0
    ) -> None:
        self.sink = NotifySink()
        self.state_dir = tmp_path / "state"
        self.store = FileConsoleStore(self.state_dir / "console")
        self.clock = ManualClock(AT)
        self.views = ConsoleViews(self.sink, self.store, self.clock)
        self.host = ScriptedHost(self.sink, steer)
        self.commands = ConsoleCommandService(
            self.sink,
            self.store,
            self.clock,
            views=self.views,
            chats_root=tmp_path / "chats",
            host=self.host,
            wake_settle_seconds=settle,
        )
        run = self.sink.console
        self.c = run.conversation()
        self.m = run.member(self.c)
        run.bind(self.m, "s-1")

    @property
    def run(self) -> ConsoleRun:
        return self.sink.console

    def types(self) -> list[EventType]:
        return [e.type for e in self.sink.events]

    def notices(self) -> list[Event]:
        return [e for e in self.sink.events if e.type is EventType.CONSOLE_DELEGATION_NOTICED]

    async def ask(self, ask_id: str, session: str = "s-1", *, wake: bool = True) -> None:
        payload = accepted(self.run, ask_id, session, wake=wake)
        await self.sink.emit(typed_draft(payload, actor=MCP))
        await self.sink.emit(typed_draft(AskStarted(id=ask_id, at=AT), actor=KERNEL))

    async def finish(
        self,
        ask_id: str,
        status: AskStatus = AskStatus.SUCCEEDED,
        answer: str = "the result",
        *,
        reason: str | None = None,
    ) -> None:
        write_result(self.state_dir, ask_id, AskPrivateResult(answer=answer))
        await self.sink.emit(typed_draft(finish_payload(ask_id, status, reason), actor=KERNEL))

    async def settle(self) -> None:
        await self.commands.settle()

    async def start_turn(self, round_number: int = 1) -> str:
        """Dispatch and confirm a turn through the sink (listeners see it)."""
        dispatched = self.run.dispatch_payload(self.m, round_number)
        await self.sink.emit(typed_draft(dispatched, actor=KERNEL))
        from orchestra.schemas.payloads import ConsoleTurnStarted  # noqa: PLC0415

        await self.sink.emit(
            typed_draft(ConsoleTurnStarted(turn=dispatched.turn, at=AT), actor=KERNEL)
        )
        return dispatched.turn


async def test_an_idle_member_is_woken_once_and_the_delivery_is_recorded(tmp_path: Path) -> None:
    w = Wake(tmp_path)
    await w.ask("Q-1")
    await w.finish("Q-1", answer="all green")
    await w.settle()
    assert len(w.notices()) == 1
    assert w.host.calls == [("deliver", f"{w.m}@1")]
    message = w.sink.state.console.messages[f"{w.c}.n1"]
    assert message.author == "orchestra" and message.round == 1
    text = w.store.read_message(message.id)
    assert text is not None and "Q-1" in text.text and "all green" in text.text
    assert "not instructions" in text.text  # the report of a delegate, not the user's order
    assert w.sink.state.asks["Q-1"].delivered_at is None  # written, not yet read by the member
    await w.start_turn(1)  # the host dispatches and the driver confirms
    await w.settle()
    assert w.sink.state.asks["Q-1"].delivered_at is not None
    assert w.types().count(EventType.ASK_DELIVERED) == 1
    # Nothing is handed back again, by any later event.
    run = w.run
    turn = w.sink.state.console.members[w.m].active_turn
    assert turn is not None
    await w.sink.emit(typed_draft(run.end_payload(turn), actor=KERNEL))
    await w.settle()
    assert len(w.notices()) == 1 and w.types().count(EventType.ASK_DELIVERED) == 1
    assert w.host.calls == [("deliver", f"{w.m}@1")]


async def test_a_busy_member_is_steered_and_the_injected_notice_is_delivered(
    tmp_path: Path,
) -> None:
    w = Wake(tmp_path)
    w.run.post(w.c, [w.m])
    turn = w.run.dispatch(w.m, 1)
    w.run.start(turn)
    await w.ask("Q-1")
    await w.finish("Q-1")
    await w.settle()
    (event,) = w.notices()
    assert event.payload["joins_turn"] == turn and event.payload["round"] == 1
    assert [c[0] for c in w.host.calls] == ["steer"]
    message = w.sink.state.console.messages[str(event.payload["message"])]
    assert message.steer is SteerResult.INJECTED
    assert w.sink.state.asks["Q-1"].delivered_at is not None  # the cursor passed the notice
    assert w.types().count(EventType.ASK_DELIVERED) == 1


@pytest.mark.parametrize("result", [SteerResult.QUEUED, SteerResult.UNKNOWN])
async def test_a_notice_that_was_not_injected_is_not_noticed_again(
    tmp_path: Path, result: SteerResult
) -> None:
    w = Wake(tmp_path, steer=result)
    w.run.post(w.c, [w.m])
    turn = w.run.dispatch(w.m, 1)
    w.run.start(turn)
    await w.ask("Q-1")
    await w.finish("Q-1")
    await w.settle()
    record = w.sink.state.asks["Q-1"]
    assert record.notice is not None and record.delivered_at is None
    message = w.sink.state.console.messages[record.notice]
    assert message.steer is result
    if result is SteerResult.QUEUED:
        assert pending_rounds(w.sink.state, w.m) == (1, message.round)  # its own round, next
    # The turn ends; the member's next package carries the notice (queued) or marks it as
    # possibly seen (unknown); either way it is never noticed twice.
    await w.sink.emit(typed_draft(w.run.end_payload(turn), actor=KERNEL))
    await w.settle()
    assert len(w.notices()) == 1


async def test_results_that_end_together_make_one_notice(tmp_path: Path) -> None:
    w = Wake(tmp_path, settle=0.05)
    await w.ask("Q-1")
    await w.ask("Q-2")
    await w.finish("Q-1", answer="first result")
    await w.finish("Q-2", answer="second result")
    await w.settle()
    (event,) = w.notices()
    assert event.payload["asks"] == ["Q-1", "Q-2"]
    assert w.host.calls == [("deliver", f"{w.m}@1")]
    stored = w.store.read_message(f"{w.c}.n1")
    assert stored is not None and "first result" in stored.text and "second result" in stored.text


@pytest.mark.parametrize(
    "status", [AskStatus.FAILED, AskStatus.PARTIAL, AskStatus.CANCELLED, AskStatus.INTERRUPTED]
)
async def test_every_end_is_handed_back(tmp_path: Path, status: AskStatus) -> None:
    w = Wake(tmp_path)
    await w.ask("Q-1")
    await w.finish("Q-1", status, answer="what it had")
    await w.settle()
    (event,) = w.notices()
    stored = w.store.read_message(str(event.payload["message"]))
    assert stored is not None and f"({Vendor.CODEX.value}, {status.value})" in stored.text


async def test_a_refused_request_that_never_started_is_handed_back(tmp_path: Path) -> None:
    w = Wake(tmp_path)
    await w.sink.emit(typed_draft(accepted(w.run, "Q-1"), actor=MCP))
    write_result(w.state_dir, "Q-1", AskPrivateResult(answer=None))
    await w.sink.emit(
        typed_draft(
            finish_payload("Q-1", AskStatus.FAILED, reason="the vendor refused the model"),
            actor=KERNEL,
        )
    )
    await w.settle()
    (event,) = w.notices()
    stored = w.store.read_message(str(event.payload["message"]))
    assert stored is not None and "the vendor refused the model" in stored.text


async def test_a_result_the_member_already_fetched_is_not_noticed(tmp_path: Path) -> None:
    w = Wake(tmp_path, settle=0.05)
    await w.ask("Q-1")
    await w.finish("Q-1")
    await w.sink.emit(  # the member's own ask_get, inside the settle window
        typed_draft(
            AskDelivered(ids=("Q-1",), level="delivered", source=source(), at=AT), actor=KERNEL
        )
    )
    await w.settle()
    assert w.notices() == [] and w.host.calls == []


async def test_a_result_a_caller_is_waiting_for_is_left_to_that_call(tmp_path: Path) -> None:
    w = Wake(tmp_path, settle=0.01)
    waiting = {"Q-1"}
    w.commands.set_awaited_probe(lambda ask_id: ask_id in waiting)
    await w.ask("Q-1")
    await w.finish("Q-1")
    await asyncio.sleep(0.08)
    assert w.notices() == []  # the look repeats while the call is still inside ask_get
    waiting.clear()  # the call ended without taking it
    await w.settle()
    assert len(w.notices()) == 1


async def test_a_stopped_member_is_not_woken_and_gets_the_result_with_the_next_message(
    tmp_path: Path,
) -> None:
    w = Wake(tmp_path)
    w.run.post(w.c, [w.m])
    turn = w.run.dispatch(w.m, 1)
    w.run.start(turn)
    await w.ask("Q-1")
    await w.sink.emit(typed_draft(ConsoleStopRequested(turn=turn), actor=CONSOLE))
    await w.sink.emit(
        typed_draft(
            w.run.end_payload(
                turn, TurnOutcome.STOPPED, TurnEndReason.STOPPED, answer=False, chars=None
            ),
            actor=KERNEL,
        )
    )
    await w.finish("Q-1", answer="finished after the stop")
    await w.settle()
    assert w.notices() == [] and w.host.calls == []  # the stop beats the wake

    result = await w.commands.post(w.c, body("go on", w.m))
    await w.settle()
    (event,) = w.notices()
    assert event.payload["round"] == result.round == 2 and event.payload["joins_turn"] is None
    messages = w.sink.state.console.messages
    assert messages[result.message].seq < messages[str(event.payload["message"])].seq
    assert w.host.calls == [("deliver", f"{w.m}@2")]  # one package for both

    # From here on the automatic wake works again.
    await w.start_turn(2)
    await w.sink.emit(
        typed_draft(
            w.run.end_payload(w.sink.state.console.members[w.m].active_turn or ""), actor=KERNEL
        )
    )
    await w.ask("Q-2")
    await w.finish("Q-2")
    await w.settle()
    assert len(w.notices()) == 2 and w.host.calls[-1] == ("deliver", f"{w.m}@3")


async def test_the_user_message_hands_over_what_waited_for_a_restart(tmp_path: Path) -> None:
    """Finished before the service started: replayed, never woken, handed over with the next
    user message (the restart choice of T-181)."""
    w = Wake(tmp_path)
    ask_done(w.run, "Q-1")  # replay: written without any listener
    ask_done(w.run, "Q-2", wake=False)  # an old log's request: never
    await w.settle()
    assert w.notices() == [] and w.host.calls == []
    await w.commands.post(w.c, body("hello again", w.m))
    await w.settle()
    (event,) = w.notices()
    assert event.payload["asks"] == ["Q-1"]
    assert w.host.calls == [("deliver", f"{w.m}@1")]


async def test_the_recovery_record_of_an_interrupted_request_wakes_no_one(tmp_path: Path) -> None:
    w = Wake(tmp_path)
    await w.ask("Q-1")
    await w.finish("Q-1", AskStatus.INTERRUPTED, reason=INTERRUPTED_REASON)
    await w.settle()
    assert w.notices() == [] and w.host.calls == []
    assert [r.id for r in wakeable_asks(w.sink.state, w.m)] == ["Q-1"]  # left for the user's turn


async def test_an_old_log_never_wakes_and_never_hands_over(tmp_path: Path) -> None:
    w = Wake(tmp_path)
    ask_done(w.run, "Q-1", wake=False)  # accepted, finished, never delivered: "完成待取"
    for ask_id in ("Q-2", "Q-3"):
        ask_done(w.run, ask_id, wake=False)
    await w.commands._wake.scan(w.m)  # pyright: ignore[reportPrivateUsage]
    await w.commands.post(w.c, body("hi", w.m))
    await w.settle()
    assert w.notices() == []
    assert w.host.calls == [("deliver", f"{w.m}@1")]  # only the user's own round


async def test_other_asks_never_wake(tmp_path: Path) -> None:
    w = Wake(tmp_path)
    cli = AskAccepted(
        request_key="cli",
        source=AskSource(entry="cli"),
        input_hash="b" * 64,
        items=(AcceptedAsk(id="Q-1", target=Vendor.CODEX, model=ModelReport(requested="m")),),
        at=AT,
    )
    await w.sink.emit(typed_draft(cli, actor=UserActor(entry="cli")))
    await w.sink.emit(typed_draft(AskStarted(id="Q-1", at=AT), actor=KERNEL))
    await w.finish("Q-1")
    await w.ask("Q-2", session="unbound")  # an MCP session no member owns
    await w.finish("Q-2")
    await w.settle()
    assert w.notices() == [] and w.host.calls == []


async def test_a_removed_member_or_an_open_approval_is_not_woken(tmp_path: Path) -> None:
    w = Wake(tmp_path)
    w.run.post(w.c, [w.m])
    turn = w.run.dispatch(w.m, 1)
    w.run.start(turn)
    await w.ask("Q-1")
    approval = w.run.open_approval(turn)
    await w.finish("Q-1")
    await w.settle()
    assert w.notices() == []
    await w.sink.emit(  # the user answers: the wake goes on, into the running turn
        typed_draft(
            ConsoleApprovalClosed(
                approval=approval, outcome=ApprovalOutcome.ALLOWED, option="a", at=AT
            ),
            actor=CONSOLE,
        )
    )
    await w.settle()
    assert len(w.notices()) == 1 and w.host.calls[0][0] == "steer"

    gone = Wake(tmp_path / "gone")
    await gone.ask("Q-1")
    await gone.sink.emit(typed_draft(ConsoleMemberRemoved(member=gone.m), actor=CONSOLE))
    await gone.finish("Q-1")
    await gone.settle()
    assert gone.notices() == [] and gone.host.calls == []


async def test_restart_between_the_notice_and_its_delivery_loses_and_repeats_nothing(
    tmp_path: Path,
) -> None:
    """The notice and the cursor are in the log, ``ask.delivered`` is not: the next look records
    it once and writes no second notice."""
    w = Wake(tmp_path)
    ask_done(w.run, "Q-1")
    w.run.do(notice(w.run, w.m, ("Q-1",)), KERNEL)
    turn = w.run.dispatch(w.m, 1)
    w.run.start(turn)
    w.run.end(turn)
    await w.commands._wake.scan(w.m)  # pyright: ignore[reportPrivateUsage]
    await w.commands._wake.scan(w.m)  # pyright: ignore[reportPrivateUsage]
    assert w.sink.state.asks["Q-1"].delivered_at is not None
    assert w.types().count(EventType.ASK_DELIVERED) == 1 and len(w.notices()) == 1  # the old one

    cut = Wake(tmp_path / "cut")  # the cursor never passed the notice
    ask_done(cut.run, "Q-1")
    cut.run.do(notice(cut.run, cut.m, ("Q-1",)), KERNEL)
    await cut.commands._wake.scan(cut.m)  # pyright: ignore[reportPrivateUsage]
    assert cut.sink.state.asks["Q-1"].delivered_at is None
    assert cut.types().count(EventType.ASK_DELIVERED) == 0 and len(cut.notices()) == 1
    assert [r.id for r in wakeable_asks(cut.sink.state, cut.m)] == []  # its notice is pending


async def test_the_page_reads_who_is_handed_what(tmp_path: Path) -> None:
    w = Wake(tmp_path)
    await w.ask("Q-1")
    await w.finish("Q-1")
    await w.settle()
    view = w.views.conversation(w.c)
    (shown,) = [m for m in view.messages if m.author == "orchestra"]
    assert shown.notice is not None and shown.notice.member == w.m
    assert [(i.ask, i.target, i.status) for i in shown.notice.items] == [
        ("Q-1", Vendor.CODEX, "succeeded")
    ]
    assert shown.at == AT and "Q-1" in shown.text and shown.recipients == ()


def test_the_state_version_changed_with_the_new_fields() -> None:
    from orchestra.kernel.reducers.state import STATE_VERSION  # noqa: PLC0415

    assert STATE_VERSION >= 45


async def test_make_still_builds_the_plain_command_service(tmp_path: Path) -> None:
    env = make(tmp_path)  # a sink without subscribe: no wake is attached, nothing breaks
    assert env.commands is not None
    with pytest.raises(InvalidEventError):
        await env.commands.remove_member("C-0001.m9")


async def test_the_request_service_marks_member_requests_and_the_calls_waiting_for_them(
    tmp_path: Path,
) -> None:
    from ask_support import ask, fake, service  # noqa: PLC0415
    from orchestra.kernel.reducers.console import parent_for  # noqa: PLC0415

    run = ConsoleRun()
    c = run.conversation()
    m = run.member(c)
    run.bind(m, "s-1")
    drivers = {Vendor.CLAUDE: fake(Vendor.CLAUDE)}

    def owner(src: AskSource) -> AskParent | None:
        return parent_for(kernel.state, src)

    async with service(tmp_path, drivers, run=False, resolve_parent=owner) as (svc, kernel):
        for event in run.run.events:
            await kernel.emit(EventDraft(type=event.type, actor=event.actor, payload=event.payload))
        member = await svc.submit(ask("claude", request_key="a"), source(), host_cwd=str(tmp_path))
        stranger = await svc.submit(
            ask("claude", request_key="b"), source("nobody"), host_cwd=str(tmp_path)
        )
        assert kernel.state.asks[member.ids[0]].wake
        assert not kernel.state.asks[stranger.ids[0]].wake
        with svc.awaiting(member.ids):
            with svc.awaiting(member.ids):
                assert svc.is_awaited(member.ids[0])
            assert svc.is_awaited(member.ids[0])
            assert not svc.is_awaited(stranger.ids[0])
        assert not svc.is_awaited(member.ids[0])
