"""Scenario tests for background jobs (TSK-11, architecture 3.15 & 5.7 step 4)."""

import json
import sys
from datetime import timedelta

import pytest

from effects_support import runnable
from orchestra.drivers.base import Session, SessionSpec
from orchestra.drivers.fake import FakeDriver, Hang
from orchestra.kernel.reducers.state import JobStatus, TaskStatus
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import TaskReported
from orchestra.schemas.report import Confidence, SelfCheck, WorkerReport
from orchestra.schemas.spec import OnJobDone
from process_support import force_kill, pid_alive, wait_until
from scenario_support import BRANCH, MISSION, KernelHarness, delivered

T1, T2 = "T-0001", "T-0002"


def _capture_tokens(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    tokens: dict[str, str] = {}
    orig_open = FakeDriver.open

    async def wrapped_open(self: FakeDriver, spec: SessionSpec) -> Session:
        tokens[spec.task] = spec.env.get("ORCHESTRA_TASK_TOKEN", "")
        return await orig_open(self, spec)

    monkeypatch.setattr(FakeDriver, "open", wrapped_open)
    return tokens


def _capture_sessions(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[dict[str, SessionSpec], dict[str, str | None]]:
    """The spec each task's session opened with, and the ORCHESTRA_PROJECT it carries."""
    specs: dict[str, SessionSpec] = {}
    projects: dict[str, str | None] = {}
    orig_open = FakeDriver.open

    async def wrapped_open(self: FakeDriver, spec: SessionSpec) -> Session:
        specs[spec.task] = spec
        projects[spec.task] = spec.env.get("ORCHESTRA_PROJECT")
        return await orig_open(self, spec)

    monkeypatch.setattr(FakeDriver, "open", wrapped_open)
    return specs, projects


def test_ten_minute_background_job_dispatches_follow_up_without_holding_session(
    harness: KernelHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TSK-11: 10-minute job runs with no active model session, then auto-dispatches T-0002."""
    tokens = _capture_tokens(monkeypatch)
    specs, projects = _capture_sessions(monkeypatch)
    harness.start()
    harness.prepare_mission()

    marker = harness.layout.root / "job_go.txt"
    harness.script(T1, Hang())
    harness.script(T2, delivered(T2, "Analyzed background job output."))

    harness.submit(
        runnable(T1).model_copy(update={"on_job_done": OnJobDone(action="dispatch", task=T2)})
    )
    harness.submit(runnable(T2))

    harness.wait_status(T1, TaskStatus.RUNNING)
    token = tokens.get(T1, "")
    assert token

    job_cmd = [
        sys.executable,
        "-c",
        (
            "import pathlib, time; "
            f"p = pathlib.Path({str(marker)!r}); "
            "\nwhile not p.exists(): time.sleep(0.05)\n"
            "print('10-min job done')"
        ),
    ]
    harness.client.start_job("long-sim", job_cmd, cwd=harness.layout.root, task_token=token)
    harness.emit(
        TaskReported(
            report=WorkerReport(
                task=T1,
                summary="Started long-sim background job.",
                self_check=SelfCheck(passed=True),
                confidence=Confidence.HIGH,
            )
        ),
        branch=BRANCH,
    )
    harness.wait_status(T1, TaskStatus.VERIFIED)

    # Advance ManualClock by 10 minutes while the job is running; no model session is held.
    harness.clock.advance(timedelta(minutes=10))
    view = harness.client.status(MISSION)
    assert len(view.jobs) == 1 and view.jobs[0].status == "running"
    t2_summary = next(t for t in view.tasks if t.id == T2)
    assert t2_summary.status == "ready"
    assert t2_summary.deferred_reason and "J-0001" in t2_summary.deferred_reason

    # Let the background job finish; T-0002 must automatically dispatch and verify.
    marker.write_text("go", encoding="utf-8")
    harness.wait_status(T2, TaskStatus.VERIFIED)
    assert harness.events_of(EventType.JOB_FINISHED)
    assert harness.client.get_job("J-0001").exit_code == 0
    # CON-11: the session knows which project's kernel to talk to.
    assert projects[T1] == str(harness.layout.root)
    # T-066: the follow-up is told where the job's output is.
    contract = specs[T2].instructions
    for text in ("Background job output", "J-0001", "long-sim", "Exit code: 0", "output.log"):
        assert text in contract
    assert str(harness.layout.root) in contract  # the job's working directory


def test_job_survives_kernel_restart_and_reattaches_or_finalizes(
    harness: KernelHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Architecture 5.7 step 4: running job reattaches; exited job finalizes."""
    tokens = _capture_tokens(monkeypatch)
    harness.start()
    harness.prepare_mission()

    marker1 = harness.layout.root / "j1_go.txt"
    marker2 = harness.layout.root / "j2_go.txt"

    harness.script(T1, Hang())
    harness.submit(runnable(T1))
    harness.wait_status(T1, TaskStatus.RUNNING)
    token = tokens[T1]

    for name, m in (("stay-alive", marker1), ("exit-while-down", marker2)):
        cmd = [
            sys.executable,
            "-c",
            f"import pathlib, time; p = pathlib.Path({str(m)!r}); "
            "\nwhile not p.exists(): time.sleep(0.05)\n",
        ]
        harness.client.start_job(name, cmd, cwd=harness.layout.root, task_token=token)

    jobs_dir = harness.layout.root / ".orchestra" / "missions" / MISSION / "jobs"
    pid1 = int(json.loads((jobs_dir / "J-0001" / "job.json").read_text(encoding="utf-8"))["pid"])
    pid2 = int(json.loads((jobs_dir / "J-0002" / "job.json").read_text(encoding="utf-8"))["pid"])

    try:
        # Stop the kernel; both detached job processes MUST keep running.
        harness.stop()
        assert pid_alive(pid1)
        assert pid_alive(pid2)

        # Let J-0002 exit while the kernel is down.
        marker2.write_text("done", encoding="utf-8")
        assert wait_until((jobs_dir / "J-0002" / "exit_code").is_file)

        # Restart the kernel: J-0001 reattaches, J-0002 finalizes immediately.
        harness.start()
        assert wait_until(
            lambda: any(
                ev.type is EventType.JOB_REATTACHED and ev.payload.get("job") == "J-0001"
                for ev in harness.events()
            )
        )
        assert wait_until(
            lambda: harness.client.get_job("J-0002").status == JobStatus.FINISHED.value
        )
        assert harness.client.get_job("J-0002").exit_code == 0

        # Now let J-0001 finish too.
        marker1.write_text("done", encoding="utf-8")
        assert wait_until(
            lambda: harness.client.get_job("J-0001").status == JobStatus.FINISHED.value
        )
        assert harness.client.get_job("J-0001").exit_code == 0
    finally:
        force_kill(pid1)
        force_kill(pid2)
