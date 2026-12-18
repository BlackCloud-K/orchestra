"""T-127 (W0): a hand-written Console V2 log replays to the live state; an older snapshot is
discarded and the full replay rebuilds the console and the ask parents; a restart ends what was
open without sending again; a page that disconnects before and after a reveal neither sees a
sealed answer early nor misses or duplicates it; the partial answer survives a restart."""

from pathlib import Path

from console_support import AT, ConsoleRun, MemoryBodies
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.reducers import STATE_VERSION, KernelState, initial_state, reduce, replay
from orchestra.kernel.reducers.console import changed_messages, parent_for, restart_payloads
from orchestra.kernel.reducers.state import ConsoleState
from orchestra.kernel.store import EventStore, restore, write_snapshot
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalOutcome,
    RoundMode,
    StoredMessage,
    StoredPartial,
    TurnEndReason,
    TurnOutcome,
)
from orchestra.schemas.events import UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    ConsoleRoundRevealed,
    ConsoleTurnProgress,
)
from orchestra.schemas.personal import AskSource, ModelReport

from support import as_draft

MCP = UserActor(entry="mcp")


def busy_log() -> tuple[ConsoleRun, str, str]:
    """Two members, an answered ordered round, a revealed blind round, a delegated ask with a
    parent, and a running turn with an open approval when the log ends."""
    run = ConsoleRun()
    conversation = run.conversation()
    claude = run.member(conversation)
    codex = run.member(conversation, Vendor.CODEX)
    run.bind(claude, "s-claude")
    run.bind(codex, "s-codex")
    run.post(conversation, [claude, codex], RoundMode.ORDERED)
    run.answer(claude, 1)
    run.answer(codex, 1)
    run.post(conversation, [claude, codex], RoundMode.BLIND)
    first = run.dispatch(claude, 2)
    run.start(first)
    answer = run.end(first, chars=None)
    assert answer is not None
    second = run.dispatch(codex, 2, upto=run.state.console.messages[answer].seq - 1)
    run.start(second)
    run.end(second, chars=None)
    run.do(ConsoleRoundRevealed(conversation=conversation, round=2))
    run.post(conversation, [claude])
    turn = run.dispatch(claude, 3)
    run.start(turn)
    source = AskSource(entry="mcp", vendor=Vendor.CLAUDE, session="s-claude")
    run.do(
        AskAccepted(
            request_key="k-1",
            source=source,
            input_hash="c" * 64,
            items=(AcceptedAsk(id="Q-1", target=Vendor.CODEX, model=ModelReport()),),
            at=AT,
            parent=parent_for(run.state, source),
        ),
        MCP,
    )
    run.open_approval(turn)
    return run, conversation, turn


def test_the_log_alone_rebuilds_the_console() -> None:
    run, _, turn = busy_log()
    assert replay(run.run.events) == run.state
    assert run.state.asks["Q-1"].parent is not None
    assert run.state.asks["Q-1"].parent.turn == turn


async def test_an_older_snapshot_is_discarded_and_replayed_in_full(tmp_path: Path) -> None:
    run, _, _ = busy_log()
    log = tmp_path / "events.jsonl"
    snapshot = tmp_path / "snapshot.json"
    store = EventStore.open(log, clock=ManualClock())
    try:
        for event in run.run.events:
            await store.append(as_draft(event))
        old = run.state.model_copy(update={"console": ConsoleState()})
        write_snapshot(snapshot, seq=old.seq, state=old, state_version=STATE_VERSION - 1)
        restored = restore(
            store,
            snapshot,
            model=KernelState,
            state_version=STATE_VERSION,
            initial=initial_state(),
            reduce=reduce,
        )
        assert not restored.from_snapshot
        assert restored.state == run.state
        write_snapshot(snapshot, seq=run.seq, state=run.state, state_version=STATE_VERSION)
        again = restore(
            store,
            snapshot,
            model=KernelState,
            state_version=STATE_VERSION,
            initial=initial_state(),
            reduce=reduce,
        )
        assert again.from_snapshot and again.state == run.state
    finally:
        await store.close()


def test_a_restart_keeps_the_parents_and_sends_nothing_again() -> None:
    run, conversation, turn = busy_log()
    parents = {k: r.parent for k, r in run.state.asks.items()}
    for payload in restart_payloads(run.state, AT):
        run.do(payload)
    console = run.state.console
    assert {k: r.parent for k, r in run.state.asks.items()} == parents
    assert console.turns[turn].outcome is TurnOutcome.INTERRUPTED
    assert all(a.outcome is not None for a in console.approvals.values())
    assert [a.outcome for a in console.approvals.values()] == [ApprovalOutcome.CANCELLED]
    assert not any(m.live or m.active_turn for m in console.members.values())
    assert replay(run.run.events) == run.state
    assert conversation in console.conversations


def page_read(
    run: ConsoleRun, bodies: MemoryBodies, conversation: str, after_seq: int
) -> dict[str, str | None]:
    """What an ``after_seq`` read would carry per message: its text, or ``None`` if sealed."""
    out: dict[str, str | None] = {}
    for message_id in changed_messages(run.state, conversation, after_seq):
        record = run.state.console.messages[message_id]
        body = bodies.read_message(message_id)
        out[message_id] = None if record.sealed or body is None else body.text
    return out


def test_two_disconnects_around_a_reveal_neither_leak_nor_lose_nor_repeat() -> None:
    run = ConsoleRun()
    bodies = MemoryBodies()
    conversation = run.conversation()
    a = run.member(conversation)
    b = run.member(conversation, Vendor.CODEX)
    run.bind(a, "s-a")
    run.bind(b, "s-b")
    opener = run.post(conversation, [a, b], RoundMode.BLIND)
    bodies.write_message(opener, StoredMessage(text="各自给出结论"))
    page: dict[str, str | None] = page_read(run, bodies, conversation, 0)
    cursor = run.seq
    ta = run.dispatch(a, 1)
    run.start(ta)
    run.do(ConsoleTurnProgress(turn=ta))
    answer_a = run.end_payload(ta, chars=None)
    assert answer_a.message is not None
    bodies.write_message(answer_a.message, StoredMessage(text="A 的结论"))
    run.do(answer_a)
    # first disconnect: the page reconnects while the round is still sealed
    seen = page_read(run, bodies, conversation, cursor)
    assert seen == {answer_a.message: None}
    page.update(seen)
    cursor = run.seq
    tb = run.dispatch(b, 1, upto=run.state.console.messages[answer_a.message].seq - 1)
    run.start(tb)
    answer_b = run.end_payload(tb, chars=None)
    assert answer_b.message is not None
    bodies.write_message(answer_b.message, StoredMessage(text="B 的结论"))
    run.do(answer_b)
    run.do(ConsoleRoundRevealed(conversation=conversation, round=1))
    # second disconnect: the page comes back after the reveal
    seen = page_read(run, bodies, conversation, cursor)
    assert seen == {answer_a.message: "A 的结论", answer_b.message: "B 的结论"}
    page.update(seen)
    assert page_read(run, bodies, conversation, run.seq) == {}
    assert list(page) == [opener, answer_a.message, answer_b.message]


def test_a_partial_answer_checkpoint_survives_a_restart() -> None:
    run = ConsoleRun()
    bodies = MemoryBodies()
    conversation = run.conversation()
    member = run.member(conversation)
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    bodies.write_partial(turn, StoredPartial(text="已经写了一半", steps=1))
    run.do(ConsoleTurnProgress(turn=turn, chars=6, steps=1))
    for payload in restart_payloads(run.state, AT):
        run.do(payload)
    record = run.state.console.turns[turn]
    assert record.reason_code is TurnEndReason.RESTART and record.chars == 6
    partial = bodies.read_partial(turn)
    assert partial is not None and partial.text == "已经写了一半"
