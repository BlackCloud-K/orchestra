"""Unit tests for background jobs, detached process tokens, scheduler gating, API, and CLI."""

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli.main import app as cli_app
from orchestra.drivers.process import get_process_start_token, spawn_detached
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import ensure_default_configs, load_configs
from orchestra.kernel.core import Kernel
from orchestra.kernel.jobs import JobManager, run_wrapper
from orchestra.kernel.reducers.state import JobStatus, TaskStatus
from orchestra.kernel.scheduler import schedule
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BranchCreated,
    JobFinished,
    JobStarted,
    MissionActivated,
    MissionCreated,
    TaskAccepted,
    TaskDispatched,
    TaskQueued,
    TaskStarted,
    TaskSubmitted,
    typed_draft,
)
from orchestra.schemas.spec import OnJobDone
from process_support import force_kill, pid_alive, wait_until

from support import TOKEN, mission_spec, poll_until, task_spec

MISSION = "M-0001"
BRANCH = "B-01"
NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
USER = UserActor(entry="cli")


async def _setup_running_task(tmp_path: Path, *, on_job_done: OnJobDone | None = None) -> Kernel:
    kernel = Kernel.open(tmp_path, clock=ManualClock(NOW))
    await kernel.emit(typed_draft(MissionCreated(spec=mission_spec()), actor=USER, mission=MISSION))
    await kernel.emit(
        typed_draft(BranchCreated(title="main"), actor=USER, mission=MISSION, branch=BRANCH)
    )
    await kernel.emit(typed_draft(MissionActivated(), actor=USER, mission=MISSION))
    spec = task_spec("T-0001").model_copy(update={"on_job_done": on_job_done})
    await kernel.emit(
        typed_draft(TaskSubmitted(spec=spec), actor=USER, mission=MISSION, branch=BRANCH)
    )
    await kernel.emit(
        typed_draft(TaskQueued(task="T-0001"), actor=KernelActor(), mission=MISSION, branch=BRANCH)
    )
    await kernel.emit(
        typed_draft(
            TaskDispatched(
                task="T-0001",
                vendor=spec.routing.pin_vendor or Vendor.CODEX,
                model="m",
                reason="r",
            ),
            actor=KernelActor(),
            mission=MISSION,
            branch=BRANCH,
        )
    )
    await kernel.emit(
        typed_draft(
            TaskAccepted(task="T-0001"), actor=KernelActor(), mission=MISSION, branch=BRANCH
        )
    )
    await kernel.emit(
        typed_draft(TaskStarted(task="T-0001"), actor=KernelActor(), mission=MISSION, branch=BRANCH)
    )
    return kernel


def test_get_process_start_token_and_spawn_detached(tmp_path: Path) -> None:
    marker = tmp_path / "started.txt"
    code = f"import pathlib, time; pathlib.Path({str(marker)!r}).write_text('ok'); time.sleep(30)"
    pid = spawn_detached([sys.executable, "-c", code], cwd=tmp_path)
    try:
        assert wait_until(marker.is_file)
        assert pid_alive(pid)
        token1 = get_process_start_token(pid)
        token2 = get_process_start_token(pid)
        assert token1 is not None and token1 == token2
    finally:
        force_kill(pid)
    assert wait_until(lambda: not pid_alive(pid))
    assert get_process_start_token(pid) is None
    assert get_process_start_token(-1) is None


def test_wrapper_captures_stdout_stderr_and_exit_code(tmp_path: Path) -> None:
    exit_file = tmp_path / "exit_code"
    log_file = tmp_path / "output.log"
    rc = run_wrapper(
        [
            str(exit_file),
            str(log_file),
            "--",
            sys.executable,
            "-c",
            "import sys; print('hello'); sys.stderr.write('oops\\n'); sys.exit(7)",
        ]
    )
    assert rc == 7
    assert exit_file.read_text(encoding="utf-8").strip() == "7"
    log_text = log_file.read_text(encoding="utf-8")
    assert "hello" in log_text and "oops" in log_text


async def test_job_manager_token_lifecycle_and_start_monitor(tmp_path: Path) -> None:
    kernel = await _setup_running_task(tmp_path)
    mgr = JobManager(tmp_path, poll_interval=0.05)
    try:
        token = mgr.issue_token("T-0001")
        assert mgr.issue_token("T-0001") == token
        assert mgr.verify_token(token, kernel.state) == "T-0001"
        assert mgr.verify_token("wrong-token", kernel.state) is None
        assert mgr.verify_token(None, kernel.state) is None

        ev = await mgr.start_job(
            kernel,
            task_id="T-0001",
            name="quick-job",
            cmd=[sys.executable, "-c", "print('job-ok')"],
            cwd=tmp_path,
        )
        assert ev.type is EventType.JOB_STARTED
        job_id = ev.payload["job"]
        assert job_id == "J-0001"

        # A detached Python start can take seconds when every core runs tests in parallel.
        await poll_until(lambda: kernel.state.jobs["J-0001"].status is not JobStatus.RUNNING, 30)

        job = kernel.state.jobs["J-0001"]
        assert job.status is JobStatus.FINISHED
        assert job.exit_code == 0
        assert "job-ok" in Path(job.log_path).read_text(encoding="utf-8")

        mgr.revoke_token("T-0001")
        assert mgr.verify_token(token, kernel.state) is None
    finally:
        await mgr.close()
        await kernel.close()


async def test_reattach_detects_pid_reuse_and_exited_jobs(tmp_path: Path) -> None:
    kernel = await _setup_running_task(tmp_path)
    mgr = JobManager(tmp_path, poll_interval=0.05)
    try:
        job_dir = tmp_path / ".orchestra" / "missions" / MISSION / "jobs" / "J-0001"
        job_dir.mkdir(parents=True)
        log_path = job_dir / "output.log"
        exit_path = job_dir / "exit_code"
        # Use our own PID (definitely alive!) with a bogus start_token to simulate PID reuse.
        meta = {
            "job": "J-0001",
            "task": "T-0001",
            "mission": MISSION,
            "name": "reused",
            "cmd": "sleep 60",
            "pid": os.getpid(),
            "start_token": 123456789,
            "log_path": str(log_path),
            "exit_code_path": str(exit_path),
        }
        (job_dir / "job.json").write_text(json.dumps(meta), encoding="utf-8")
        await kernel.emit(
            typed_draft(
                JobStarted(
                    job="J-0001",
                    task="T-0001",
                    name="reused",
                    cmd="sleep 60",
                    pid=os.getpid(),
                    log_path=str(log_path),
                ),
                actor=KernelActor(),
                mission=MISSION,
                branch=BRANCH,
            )
        )

        await mgr.reattach_jobs(kernel)
        job = kernel.state.jobs["J-0001"]
        assert job.status is JobStatus.FINISHED
        assert job.exit_code is None
        assert not any(ev.type is EventType.JOB_REATTACHED for ev in kernel.events())
    finally:
        await mgr.close()
        await kernel.close()


async def test_scheduler_gates_follow_up_task_on_job_done(tmp_path: Path) -> None:
    ensure_default_configs(tmp_path / "cfg")
    configs = load_configs(tmp_path / "cfg")
    kernel = await _setup_running_task(
        tmp_path, on_job_done=OnJobDone(action="dispatch", task="T-0002")
    )
    try:
        spec2 = task_spec("T-0002")
        await kernel.emit(
            typed_draft(TaskSubmitted(spec=spec2), actor=USER, mission=MISSION, branch=BRANCH)
        )
        await kernel.emit(
            typed_draft(
                TaskQueued(task="T-0002"), actor=KernelActor(), mission=MISSION, branch=BRANCH
            )
        )
        assert kernel.state.tasks["T-0002"].status is TaskStatus.READY

        await kernel.emit(
            typed_draft(
                JobStarted(
                    job="J-0001",
                    task="T-0001",
                    name="train",
                    cmd="python train.py",
                    pid=None,
                    log_path=str(tmp_path / "output.log"),
                ),
                actor=KernelActor(),
                mission=MISSION,
                branch=BRANCH,
            )
        )

        # While J-0001 is running, T-0002 is deferred.
        planned = schedule(kernel.state, configs)
        assert len(planned) == 1
        assert planned[0].type is EventType.TASK_DEFERRED
        assert "J-0001" in str(planned[0].payload["reason"])
        await kernel.emit(planned[0])

        # Non-zero exit keeps T-0002 deferred with failure reason.
        await kernel.emit(
            typed_draft(
                JobFinished(job="J-0001", exit_code=2, log_path=str(tmp_path / "output.log")),
                actor=KernelActor(),
                mission=MISSION,
                branch=BRANCH,
            )
        )
        planned_fail = schedule(kernel.state, configs)
        assert len(planned_fail) == 1
        assert planned_fail[0].type is EventType.TASK_DEFERRED
        assert "exited with code 2" in str(planned_fail[0].payload["reason"])

        # A subsequent zero-exit job releases T-0002 for dispatch.
        await kernel.emit(
            typed_draft(
                JobStarted(
                    job="J-0002",
                    task="T-0001",
                    name="train",
                    cmd="python train.py",
                    pid=None,
                    log_path=str(tmp_path / "output.log"),
                ),
                actor=KernelActor(),
                mission=MISSION,
                branch=BRANCH,
            )
        )
        await kernel.emit(
            typed_draft(
                JobFinished(job="J-0002", exit_code=0, log_path=str(tmp_path / "output.log")),
                actor=KernelActor(),
                mission=MISSION,
                branch=BRANCH,
            )
        )
        planned_ok = schedule(kernel.state, configs)
        assert len(planned_ok) == 1
        assert planned_ok[0].type is EventType.TASK_DISPATCHED
        assert planned_ok[0].payload["task"] == "T-0002"
    finally:
        await kernel.close()


async def test_jobs_api_rejects_bad_token_and_lists_jobs(tmp_path: Path) -> None:
    kernel = await _setup_running_task(tmp_path)
    mgr = JobManager(tmp_path, poll_interval=0.05)
    try:
        token = mgr.issue_token("T-0001")
        app = create_app(kernel, TOKEN, 8000, jobs=mgr)
        headers = {"Authorization": f"Bearer {TOKEN}"}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8000"
        ) as client:
            bad = await client.post(
                "/api/v1/jobs",
                json={"name": "j1", "cmd": ["python", "-V"], "cwd": str(tmp_path)},
                headers={**headers, "X-Orchestra-Task-Token": "wrong"},
            )
            assert bad.status_code == 403
            assert bad.json()["code"] == "invalid_task_token"

            ok = await client.post(
                "/api/v1/jobs",
                json={
                    "name": "j1",
                    "cmd": [sys.executable, "-c", "print('hi')"],
                    "cwd": str(tmp_path),
                },
                headers={**headers, "X-Orchestra-Task-Token": token},
            )
            assert ok.status_code == 201
            listed = await client.get("/api/v1/jobs", headers=headers)
            assert listed.status_code == 200
            assert len(listed.json()) == 1
            detail = await client.get("/api/v1/jobs/J-0001", headers=headers)
            assert detail.status_code == 200 and detail.json()["name"] == "j1"
            missing = await client.get("/api/v1/jobs/J-9999", headers=headers)
            assert missing.status_code == 404
    finally:
        await mgr.close()
        await kernel.close()


def test_cli_job_start_requires_task_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ORCHESTRA_TASK_TOKEN", raising=False)
    result = CliRunner().invoke(cli_app, ["job", "start", "--name", "build", "--", "echo", "hi"])
    assert result.exit_code == 1
    assert "ORCHESTRA_TASK_TOKEN" in result.output
