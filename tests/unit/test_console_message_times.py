"""T-180: console messages carry the time of the event that wrote them (reducer, replay, view,
search); snapshots of the previous state shape are discarded so old messages get their time."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

from console_support import AT, CONSOLE, ConsoleRun
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.search import plan_search, run_search
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.reducers import STATE_VERSION, KernelState, initial_state, reduce, replay
from orchestra.kernel.store import EventStore, restore, write_snapshot
from orchestra.schemas.console import RoundMode, StoredMessage
from orchestra.schemas.payloads import ConsoleMessagePosted, ConsoleTurnEnded

from support import as_draft

POSTED = AT + timedelta(minutes=5)
ENDED = AT + timedelta(minutes=9)


class Holder:
    def __init__(self, run: ConsoleRun) -> None:
        self.run = run

    @property
    def state(self) -> KernelState:
        return self.run.state


def timed_run() -> tuple[ConsoleRun, str, str, str]:
    run = ConsoleRun()
    c = run.conversation()
    m = run.member(c)
    run.bind(m)
    posted: ConsoleMessagePosted = run.post_payload(c, [m], RoundMode.SINGLE).model_copy(
        update={"at": POSTED}
    )
    run.do(posted, CONSOLE)
    turn = run.dispatch(m, 1)
    run.start(turn)
    ended: ConsoleTurnEnded = run.end_payload(turn).model_copy(update={"at": ENDED})
    run.do(ended)
    assert ended.message is not None
    return run, c, posted.message, ended.message


def test_the_reducer_records_the_event_times() -> None:
    run, _, user, answer = timed_run()
    messages = run.state.console.messages
    assert messages[user].at == POSTED
    assert messages[answer].at == ENDED


def test_replaying_the_log_gives_old_messages_their_time() -> None:
    run, _, user, answer = timed_run()
    state = replay(run.run.events)
    assert state.console.messages[user].at == POSTED
    assert state.console.messages[answer].at == ENDED


async def test_an_older_snapshot_is_dropped_and_the_replay_restores_the_times(
    tmp_path: Path,
) -> None:
    run, _, user, answer = timed_run()
    store = EventStore.open(tmp_path / "events.jsonl", clock=ManualClock())
    try:
        for event in run.run.events:
            await store.append(as_draft(event))
        snapshot = tmp_path / "snapshot.json"
        write_snapshot(snapshot, seq=run.seq, state=run.state, state_version=STATE_VERSION - 1)
        restored = restore(
            store,
            snapshot,
            model=KernelState,
            state_version=STATE_VERSION,
            initial=initial_state(),
            reduce=reduce,
        )
    finally:
        await store.close()
    assert not restored.from_snapshot
    assert restored.state.console.messages[user].at == POSTED
    assert restored.state.console.messages[answer].at == ENDED


def test_the_view_and_the_search_hit_carry_the_time(tmp_path: Path) -> None:
    run, c, user, answer = timed_run()
    store = FileConsoleStore(tmp_path / "console")
    store.write_message(user, StoredMessage(text="needle question"))
    store.write_message(answer, StoredMessage(text="needle answer"))
    views = ConsoleViews(Holder(run), store, ManualClock(AT))
    by_id = {m.id: m for m in views.conversation(c).messages}
    assert by_id[user].at == POSTED
    assert by_id[answer].at == ENDED
    result = run_search(plan_search(run.state), store, "needle", 10)
    assert {h.message: h.at for h in result.messages} == {user: POSTED, answer: ENDED}
    assert all(h.at is not None and h.at.tzinfo is not None for h in result.messages)
    assert datetime(2026, 12, 14, 9, 5, tzinfo=UTC) == POSTED
