"""M1 scenarios: the whole kernel with fake drivers over real HTTP, log and git (NFR-18)."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from typer.testing import CliRunner

from effects_support import runnable
from orchestra.client import KernelApiError
from orchestra.drivers.base import QuotaWindow, RateLimitError
from orchestra.drivers.fake import Hang
from orchestra.kernel.commands import CommandRejectedError, Commands
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, EventType, UserActor
from orchestra.schemas.payloads import (
    DecisionRecorded,
    DecisionSuperseded,
    Disposition,
    SeatClaimed,
    TaskReady,
)
from orchestra.schemas.spec import DecisionRef, SupersedeAction, TaskSpec
from scenario_support import BRANCH, MISSION, KernelHarness, delivered, enable_auto_merge

from support import COMMANDER, COMMANDER_ID, OTHER, decision, mission_spec
from support import TOKEN as SEAT_TOKEN

T1, T2, T3, T4 = "T-0001", "T-0002", "T-0003", "T-0004"
CONSOLE = UserActor(entry="console")


def test_two_dependent_tasks_reach_verified_and_downstream_context_has_upstream_summary(
    harness: KernelHarness,
) -> None:
    """TSK-02, TSK-03: the downstream task waits, then reads the upstream summary."""
    enable_auto_merge(harness)  # the downstream starts from the merged upstream work
    harness.start()
    harness.script(T1, delivered(T1, "Parser written with a tolerant tokenizer.", {"a.txt": "1\n"}))
    harness.prepare_mission()
    harness.submit(runnable(T1))
    harness.submit(runnable(T2, upstream=(T1,)))

    first = harness.wait_status(T1, TaskStatus.VERIFIED)
    second = harness.wait_status(T2, TaskStatus.VERIFIED)

    assert first.checks is not None and first.checks.passed
    assert second.report is not None and second.checks is not None and second.checks.passed
    context = harness.task_worktree(T2) / ".orchestra-task" / "context.md"
    text = context.read_text(encoding="utf-8")
    assert "Parser written with a tolerant tokenizer." in text and "a.txt" in text
    verified_first = harness.events_of(EventType.TASK_VERIFIED, T1)[0]
    dispatched_second = harness.events_of(EventType.TASK_DISPATCHED, T2)[0]
    assert verified_first.seq < dispatched_second.seq  # nothing ran before its upstream
    view = harness.client.status(MISSION)
    assert {t.id: t.status for t in view.tasks} == {T1: "verified", T2: "verified"}


def test_superseding_a_decision_cascades_to_unstarted_running_and_finished_tasks(
    harness: KernelHarness,
) -> None:
    """INT-02, INT-03: cancel what has not started, stop what runs, mark what finished."""
    harness.start()
    harness.script(T2, Hang())
    harness.prepare_mission()
    old = DecisionRef(id="D-0001", version=1)
    harness.emit(DecisionRecorded(record=decision()), actor=CONSOLE)

    def based(task: str, upstream: tuple[str, ...] = ()) -> TaskSpec:
        return runnable(task, upstream=upstream).model_copy(update={"from_decision": old})

    harness.submit(based(T1))
    harness.wait_status(T1, TaskStatus.VERIFIED)  # finished
    harness.submit(based(T2))
    harness.wait_status(T2, TaskStatus.RUNNING)  # running (its fake worker hangs)
    harness.submit(based(T3, upstream=(T2,)))
    harness.wait_status(T3, TaskStatus.WAITING_DEPS)  # not started

    replacement = decision("D-0001", 2, supersedes=old)
    superseded = harness.emit(
        DecisionSuperseded(
            record=replacement, dispositions=(Disposition(task=T2, action=SupersedeAction.STOP),)
        ),
        actor=CONSOLE,
    )

    summaries = {t.id: t for t in harness.client.status(MISSION).tasks}
    assert (summaries[T1].status, summaries[T1].superseded) == ("verified", True)
    assert (summaries[T2].status, summaries[T2].superseded) == ("cancelled", True)
    assert (summaries[T3].status, summaries[T3].superseded) == ("cancelled", True)
    assert "D-0001 v1 was superseded" in (summaries[T3].end_reason or "")

    # INT-03: the old version cannot be used any more; the new one can.
    with pytest.raises(KernelApiError) as rejected:
        harness.submit(based(T4))
    assert rejected.value.status_code == 409
    assert rejected.value.error.code == "decision_superseded"
    harness.submit(based(T4).model_copy(update={"from_decision": replacement.ref}))
    harness.wait_status(T4, TaskStatus.VERIFIED)
    # The stopped worker never reports anything after the cascade.
    late = [e for e in harness.events() if e.seq > superseded.seq and e.payload.get("task") == T2]
    assert late == []


def test_a_non_holder_cannot_dispatch_and_the_rejection_is_logged(harness: KernelHarness) -> None:
    """AUT-02: only the seat holder (or the user) commands; others get 409 and a log entry."""
    harness.start()
    harness.prepare_mission()
    harness.emit(SeatClaimed(holder=COMMANDER_ID, token_sha256=SEAT_TOKEN), actor=COMMANDER)

    with pytest.raises(CommandRejectedError) as denied:
        harness.call(lambda kernel: Commands(kernel).submit_task(runnable(T1), actor=OTHER))
    assert denied.value.code == "not_authorized"
    rejections = harness.events_of(EventType.COMMAND_REJECTED)
    assert [(e.payload["code"], e.payload["rejected_type"]) for e in rejections] == [
        ("not_authorized", "task.submitted")
    ]
    assert isinstance(rejections[0].actor, BrainActor) and rejections[0].actor.session == "conv-b"
    assert harness.client.status(MISSION).tasks == ()  # nothing was dispatched

    # The holder is accepted.
    harness.call(lambda kernel: Commands(kernel).submit_task(runnable(T1), actor=COMMANDER))
    harness.wait_status(T1, TaskStatus.VERIFIED)

    # The HTTP surface maps a rejected command to 409. M1 has no brain-actor route (the MCP
    # proxy is M3), so the HTTP rejection is exercised with a rule every actor is held to.
    with pytest.raises(KernelApiError) as duplicate:
        harness.submit(runnable(T1))
    assert duplicate.value.status_code == 409 and duplicate.value.error.code == "duplicate"
    assert len(harness.events_of(EventType.COMMAND_REJECTED)) == 2


def test_quota_limit_pauses_the_task_and_it_completes_after_the_reset(
    harness: KernelHarness,
) -> None:
    """QTA-10, EXE-09, 5.3: a rate limit pauses the vendor; the kernel resumes it by itself."""
    harness.start()
    resets_at = harness.clock.now() + timedelta(hours=5)
    harness.script(
        T1,
        RateLimitError(resets_at=resets_at, raw="5-hour usage limit reached"),
        delivered(T1, "ok"),
    )
    harness.prepare_mission()
    harness.submit(runnable(T1))

    harness.wait_status(T1, TaskStatus.PAUSED_QUOTA)
    (interrupted,) = harness.events_of(EventType.TASK_INTERRUPTED, T1)
    assert interrupted.payload["reason"] == "rate_limited"
    assert datetime.fromisoformat(str(interrupted.payload["until"])) == resets_at
    (paused,) = harness.wait_events(EventType.VENDOR_PAUSED, 1)
    assert paused.causation == interrupted.id and paused.payload["vendor"] == "codex"
    assert datetime.fromisoformat(str(paused.payload["until"])) == resets_at
    resume_at = resets_at + timedelta(minutes=10)
    assert datetime.fromisoformat(str(paused.payload["resume_at"])) == resume_at

    # The reset time passed, but the refresh at "reset + 10 minutes" still shows no quota:
    # the vendor stays paused and the timer is set again for the new reset time.
    new_reset = resets_at + timedelta(hours=2)
    harness.set_quota(
        Vendor.CODEX, QuotaWindow(name="five_hour", used_percent=100, resets_at=new_reset)
    )
    harness.advance_and_fire(timedelta(hours=5, minutes=10))
    again = harness.wait_events(EventType.VENDOR_PAUSED, 2)[1]
    assert datetime.fromisoformat(str(again.payload["resume_at"])) == new_reset + timedelta(
        minutes=10
    )
    assert harness.events_of(EventType.VENDOR_RESUMED) == []
    assert harness.client.get_task(T1).summary.status == "paused_quota"

    # After the second reset the refresh shows free quota: resume, ready, run, done.
    harness.set_quota(
        Vendor.CODEX,
        QuotaWindow(name="five_hour", used_percent=5, resets_at=new_reset + timedelta(hours=5)),
    )
    harness.advance_and_fire(timedelta(hours=2))
    harness.wait_status(T1, TaskStatus.VERIFIED, tolerate=frozenset({TaskStatus.PAUSED_QUOTA}))

    (resumed,) = harness.events_of(EventType.VENDOR_RESUMED)
    (ready,) = harness.events_of(EventType.TASK_READY, T1)
    dispatches = harness.events_of(EventType.TASK_DISPATCHED, T1)
    assert len(dispatches) == 2
    assert ready.causation == resumed.id and "额度已恢复" in str(ready.payload["reason"])
    assert again.seq < resumed.seq < ready.seq < dispatches[1].seq
    timer = next(e for e in harness.events_of(EventType.TIMER_FIRED) if e.seq < resumed.seq)
    assert str(timer.payload["name"]).startswith(("quota-read", "vendor-resume:"))


def test_a_nearly_used_up_vendor_gets_no_new_task_until_the_reading_drops(
    harness: KernelHarness,
) -> None:
    """QTA-03, QTA-10: at 95% used nothing new is dispatched; a lower reading resumes it."""
    harness.start()
    harness.prepare_mission()
    reset = harness.clock.now() + timedelta(hours=3)
    harness.set_quota(Vendor.CODEX, QuotaWindow(name="five_hour", used_percent=96, resets_at=reset))
    harness.advance_and_fire(timedelta(minutes=10))  # the idle read
    harness.wait_events(
        EventType.QUOTA_SNAPSHOT,
        1,
        lambda e: e.payload["vendor"] == "codex" and bool(e.payload["windows"]),
    )

    harness.submit(runnable(T1, pin_vendor=Vendor.CODEX))
    (deferred,) = harness.wait_events(EventType.TASK_DEFERRED, 1)
    reason = str(deferred.payload["reason"])
    assert "codex five_hour quota is nearly used up" in reason and reset.isoformat() in reason
    assert harness.client.get_task(T1).summary.status == "ready"
    assert harness.events_of(EventType.TASK_DISPATCHED, T1) == []

    harness.set_quota(Vendor.CODEX, QuotaWindow(name="five_hour", used_percent=10, resets_at=reset))
    harness.advance_and_fire(timedelta(minutes=10))
    harness.wait_status(T1, TaskStatus.VERIFIED)
    assert len(harness.events_of(EventType.TASK_DEFERRED, T1)) == 1
    (dispatched,) = harness.events_of(EventType.TASK_DISPATCHED, T1)
    assert deferred.seq < dispatched.seq


def test_crash_leaves_running_tasks_interrupted_and_a_retry_completes(
    harness: KernelHarness,
) -> None:
    """NFR-01, NFR-02, architecture 5.7: restart interrupts running work; retry finishes it."""
    harness.start()
    harness.script(T1, Hang())
    harness.prepare_mission()
    harness.submit(runnable(T2))
    harness.wait_status(T2, TaskStatus.VERIFIED)
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.RUNNING)

    harness.crash()
    harness.start()

    harness.wait_status(T1, TaskStatus.INTERRUPTED)
    assert harness.client.get_task(T2).summary.status == "verified"  # finished work survives
    (recovered,) = harness.events_of(EventType.KERNEL_RECOVERED)
    (interrupted,) = harness.events_of(EventType.TASK_INTERRUPTED, T1)
    assert (
        interrupted.causation == recovered.id and interrupted.payload["reason"] == "kernel_restart"
    )
    assert harness.task_worktree(T1).is_dir()  # the worktree is kept for inspection

    # GAP (reported in T-010): the M1 API has no ``POST /tasks/{id}:retry`` (architecture 6.1
    # lists it, the M1 table does not). The test commits the task.ready event the endpoint
    # will write.
    harness.emit(TaskReady(task=T1), actor=CONSOLE, branch=BRANCH)
    harness.wait_status(T1, TaskStatus.VERIFIED)
    assert len(harness.events_of(EventType.TASK_DISPATCHED, T1)) == 2


def test_cli_demo_create_activate_dispatch_and_status_show_verified(
    harness: KernelHarness, tmp_path: Path
) -> None:
    """The commands in notes/m1-demo.md, run through the real CLI against the real kernel."""
    from orchestra.cli.main import app  # noqa: PLC0415

    harness.start()
    runner = CliRunner()
    cfg = ["--config-dir", str(harness.layout.config)]
    mission_file = tmp_path / "mission.yaml"
    mission_file.write_text(
        json.dumps(
            mission_spec().model_dump(mode="json")
        )  # JSON is YAML, encoding="utf-8", newline="\n"
    )
    spec_file = tmp_path / "t1.json"
    spec_file.write_text(runnable(T1).model_dump_json(), encoding="utf-8", newline="\n")

    def cli(*args: str) -> str:
        result = runner.invoke(app, [*args, *cfg])
        assert result.exit_code == 0, result.output
        return result.output

    assert MISSION in cli("mission", "create", str(mission_file))
    assert "成功" in cli("task", "dispatch", str(spec_file))
    harness.wait_status(T1, TaskStatus.VERIFIED)

    assert "状态: verified" in cli("task", "get", T1)
    status = cli("status")
    assert MISSION in status and f"{T1}" in status and "verified" in status
    as_json = json.loads(cli("status", "--json"))
    assert [t["status"] for t in as_json["tasks"]] == ["verified"]
