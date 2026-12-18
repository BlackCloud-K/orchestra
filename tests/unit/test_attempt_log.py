"""WP2.7: the per-task attempt log is a projection of events, and old data still loads."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.reducers import STATE_VERSION, KernelState, initial_state, reduce, replay
from orchestra.kernel.reducers.state import (
    MAX_ATTEMPTS_KEPT,
    AttemptOutcome,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.store import EventStore, restore, write_snapshot
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import (
    InterruptReason,
    TaskAccepted,
    TaskAnswered,
    TaskCostAttributed,
    TaskDispatched,
    TaskFailed,
    TaskInterrupted,
    TaskReady,
    TaskReported,
    TaskStarted,
)

from support import KERNEL, Run, as_draft, report, sample_run, task_spec

AT = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
T1 = "T-0001"


def started_run() -> Run:
    run = Run()
    run.mission()
    run.submit(task_spec(T1))
    run.drive(T1, TaskStatus.READY)
    run.do(TaskDispatched(task=T1, vendor=Vendor.CLAUDE, model="opus", reason="r"), actor=KERNEL)
    run.do(TaskAccepted(task=T1, session="handle", at=AT), actor=KERNEL)
    run.do(TaskStarted(task=T1, session="conv-1"), actor=KERNEL)
    return run


def test_events_fill_the_attempt_record() -> None:
    run = started_run()
    run.do(
        TaskCostAttributed(
            task=T1, vendor=Vendor.CLAUDE, input_tokens=100, cached_tokens=900, output_tokens=5
        ),
        actor=KERNEL,
    )
    run.do(
        TaskReported(report=report(T1), at=AT + timedelta(minutes=3), attempt_note="tried A"),
        actor=KERNEL,
    )
    (attempt,) = run.state.tasks[T1].attempt_log
    assert attempt.number == 1 and (attempt.vendor, attempt.model) == (Vendor.CLAUDE, "opus")
    assert attempt.started_at == AT and attempt.ended_at == AT + timedelta(minutes=3)
    assert attempt.session == "conv-1"  # the confirmed id, not the accepted handle
    assert attempt.context_tokens == 1000
    assert attempt.outcome is AttemptOutcome.REPORTED and attempt.note == "tried A"


def test_the_first_ending_event_fixes_time_and_note_and_the_last_sets_the_outcome() -> None:
    run = started_run()
    run.do(
        TaskReported(report=report(T1), at=AT + timedelta(minutes=3), attempt_note="first"),
        actor=KERNEL,
    )
    run.do(
        TaskFailed(
            task=T1, reason="out of scope", at=AT + timedelta(minutes=9), attempt_note="later"
        ),
        actor=KERNEL,
    )
    (attempt,) = run.state.tasks[T1].attempt_log
    assert attempt.ended_at == AT + timedelta(minutes=3) and attempt.note == "first"
    assert attempt.outcome is AttemptOutcome.FAILED and attempt.detail == "out of scope"


def test_a_restart_interruption_without_a_time_leaves_the_end_unknown() -> None:
    run = started_run()
    run.do(
        TaskInterrupted(task=T1, reason=InterruptReason.KERNEL_RESTART, detail="restart"),
        actor=KERNEL,
    )
    (attempt,) = run.state.tasks[T1].attempt_log
    assert attempt.ended_at is None and attempt.outcome is AttemptOutcome.INTERRUPTED
    assert attempt.detail == "restart"


def test_questions_and_the_answer_are_kept_on_the_attempt() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec(T1))
    run.drive(T1, TaskStatus.BLOCKED)
    run.do(TaskAnswered(task=T1, answer="use JSON"), actor=KERNEL)
    (attempt,) = run.state.tasks[T1].attempt_log
    assert attempt.questions == ("which file?",) and attempt.answer == "use JSON"


def test_each_dispatch_adds_an_attempt_and_only_the_latest_are_kept() -> None:
    run = started_run()
    for number in range(2, MAX_ATTEMPTS_KEPT + 4):
        run.do(TaskInterrupted(task=T1, reason=InterruptReason.CRASHED), actor=KERNEL)
        run.do(TaskReady(task=T1), actor=KERNEL)
        run.do(TaskDispatched(task=T1, vendor=Vendor.CODEX, model="m", reason="r"), actor=KERNEL)
        assert run.state.tasks[T1].attempts == number
    log = run.state.tasks[T1].attempt_log
    assert len(log) == MAX_ATTEMPTS_KEPT
    assert [a.number for a in log] == list(
        range(run.state.tasks[T1].attempts - 4, run.state.tasks[T1].attempts + 1)
    )
    assert log[-1].outcome is AttemptOutcome.RUNNING and log[-1].session is None


def test_events_written_before_wp2_7_replay_with_unknown_facts() -> None:
    run = sample_run()  # none of its payloads carries the new fields
    state = replay(run.events)
    assert state == run.state
    done = state.tasks[T1]
    assert done.status is TaskStatus.VERIFIED
    (attempt,) = done.attempt_log
    assert attempt.started_at is None and attempt.ended_at is None and attempt.session is None
    assert attempt.outcome is AttemptOutcome.REPORTED and attempt.context_tokens is None


def test_a_task_record_without_the_new_field_still_loads() -> None:
    record = sample_run().state.tasks[T1]
    data = json.loads(record.model_dump_json())
    del data["attempt_log"]
    loaded = TaskRecord.model_validate(data)
    assert loaded.attempt_log == () and loaded.status is record.status


async def test_a_snapshot_of_the_previous_state_version_is_replaced_by_a_replay(
    tmp_path: Path, clock: ManualClock
) -> None:
    run = sample_run()
    log = tmp_path / "log" / "events.jsonl"
    store = EventStore.open(log, clock=clock)
    try:
        for event in run.events:
            await store.append(as_draft(event))
        old = run.state.model_copy(
            update={
                "tasks": {
                    key: record.model_copy(update={"attempt_log": ()})
                    for key, record in run.state.tasks.items()
                }
            }
        )
        snapshot = tmp_path / "log" / "snapshot.json"
        write_snapshot(snapshot, seq=old.seq, state=old, state_version=STATE_VERSION - 1)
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
    assert restored.state == run.state and restored.state.tasks[T1].attempt_log
