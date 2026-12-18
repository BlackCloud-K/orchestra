"""Run the real loopback service and verify the lifetime of its effects."""

import asyncio
import shutil
import subprocess
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from effects_support import MemoryKernel, load_policy, runnable
from orchestra.drivers.fake import FakeDriver, Hang
from orchestra.kernel import server
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import kernel_info_path
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.gitops import MAX_WORKTREE_PATH, GitOps, GitOpsError
from orchestra.kernel.recovery import plan_recovery
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.timers import Timers
from orchestra.schemas.api import BranchBody, KernelInfo, TaskDetail
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventType, KernelActor
from orchestra.schemas.payloads import (
    BranchCreated,
    InterruptReason,
    MissionActivated,
    MissionCreated,
    Payload,
    TaskAccepted,
    TaskChecksCompleted,
    TaskDispatched,
    TaskQueued,
    TaskReported,
    TaskStarted,
    TaskSubmitted,
    typed_draft,
)
from orchestra.schemas.spec import RoutingHint, TaskConstraints, TaskSpec
from unit.test_gitops import git
from unit.test_verify import assert_process_stopped

from support import checks, mission_spec, report

MISSION = "M-0001"
BRANCH = "B-01"
T1 = "T-0001"
T2 = "T-0002"
T3 = "T-0003"
T4 = "T-0004"
T5 = "T-0005"
T6 = "T-0006"


@dataclass(frozen=True, slots=True)
class Project:
    root: Path
    config: Path
    git: GitOps
    clock: ManualClock

    @asynccontextmanager
    async def serve(self, *, fake_drivers: bool) -> AsyncGenerator[httpx.AsyncClient]:
        stop = asyncio.Event()
        ready: asyncio.Future[KernelInfo] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(
            server.run_kernel(
                self.root,
                config_dir=self.config,
                port=0,
                clock=self.clock,
                stop=stop,
                on_ready=ready.set_result,
                fake_drivers=fake_drivers,
            )
        )
        info_file = kernel_info_path(self.config, self.root)
        try:
            info = await asyncio.wait_for(ready, 20)
            assert info.port > 0 and info_file.is_file()
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{info.port}/api/v1",
                headers={"Authorization": "Bearer runtime-test-only"},
                trust_env=False,
            ) as client:
                yield client
        finally:
            stop.set()
            await asyncio.wait_for(task, 20)
            assert not info_file.exists()


@pytest.fixture
def project(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Project:
    service_root = tmp_path_factory.mktemp("svc")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(service_root))

    def local_credential(_: Path) -> str:
        return "runtime-test-only"

    monkeypatch.setattr(server, "load_or_create_token", local_credential)
    root = tmp_path / "repo"
    root.mkdir()
    git = shutil.which("git")
    assert git is not None
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Local Test"),
        ("config", "user.email", "local@example.invalid"),
        ("commit", "--allow-empty", "-m", "baseline"),
    ):
        subprocess.run((git, *args), cwd=root, capture_output=True, check=True)  # noqa: S603
    config = service_root / "cfg"
    load_policy(config)
    wt = service_root / "Orchestra" / "wt" if sys.platform == "win32" else config / "wt"
    return Project(root, config, GitOps(root, wt), ManualClock())


async def prepare_mission(client: httpx.AsyncClient) -> None:
    result = await client.post("/missions", json=mission_spec().model_dump(mode="json"))
    assert result.status_code == 201, result.text
    body = BranchBody(id=BRANCH, title="main").model_dump(mode="json")
    result = await client.post(f"/missions/{MISSION}/branches", json=body)
    assert result.status_code == 201, result.text
    result = await client.post(f"/missions/{MISSION}:activate")
    assert result.status_code == 200, result.text


async def submit(client: httpx.AsyncClient, spec: TaskSpec) -> None:
    result = await client.post("/tasks", json=spec.model_dump(mode="json"))
    assert result.status_code == 201, result.text


async def wait_status(client: httpx.AsyncClient, task: str, status: TaskStatus) -> TaskDetail:
    async with asyncio.timeout(25):
        while True:
            response = await client.get(f"/tasks/{task}")
            response.raise_for_status()
            detail = TaskDetail.model_validate_json(response.content)
            if detail.summary.status == status:
                return detail
            assert detail.summary.status not in {
                "failed",
                "cancelled",
                "rejected",
                "interrupted",
                "paused_quota",
                "blocked",
            }, detail


async def test_real_http_service_autonomously_verifies_with_all_fake_drivers(
    project: Project,
) -> None:
    async with project.serve(fake_drivers=True) as client:
        await prepare_mission(client)
        for task, vendor in zip((T1, T2, T3), Vendor, strict=True):
            spec = runnable(task).model_copy(update={"routing": RoutingHint(pin_vendor=vendor)})
            await submit(client, spec)
            detail = await wait_status(client, task, TaskStatus.VERIFIED)
            assert detail.summary.vendor is vendor
            assert detail.report is not None and detail.report.task == task
            assert detail.checks is not None and detail.checks.passed
            worktree = await project.git.task_worktree(MISSION, task)
            assert (worktree / ".orchestra-task" / "checks.json").is_file()


async def test_service_without_drivers_stays_dispatched(
    project: Project,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with project.serve(fake_drivers=False) as client:
        await prepare_mission(client)
        await submit(client, runnable(T1))
        await wait_status(client, T1, TaskStatus.DISPATCHED)
    assert "No worker driver available" in caplog.text
    async with Kernel.open(project.root, clock=project.clock) as kernel:
        assert kernel.state.tasks[T1].status is TaskStatus.DISPATCHED
        assert not any(event.type is EventType.TASK_ACCEPTED for event in kernel.events())


async def write(
    kernel: Kernel, payload: Payload, *, branch: str | None = None, causation: str | None = None
) -> Event:
    return await kernel.emit(
        typed_draft(
            payload,
            actor=KernelActor(),
            mission=MISSION,
            branch=branch,
            causation=causation,
        )
    )


@pytest.mark.parametrize("restart_fake_drivers", [True, False])
async def test_restart_recovers_interrupted_tasks_and_replays_only_unfinished_checks(
    project: Project,
    tmp_path: Path,
    restart_fake_drivers: bool,
) -> None:
    counter = tmp_path / "count"
    script = tmp_path / "count_check.py"
    script.write_text(
        "from pathlib import Path\nimport sys\n"
        "with Path(sys.argv[1]).open('a', encoding='utf-8') as stream:\n"
        "    stream.write('check\\n')\n",
        encoding="utf-8",
        newline="\n",
    )
    command = f'"{sys.executable}" "{script}" "{counter}"'
    await project.git.create_integration(MISSION, "HEAD")
    await project.git.create_task(MISSION, T4)
    # Commit the pre-crash states through the real kernel. Close only the log handle,
    # so no runner cleanup or verifier writes results before startup recovery.
    async with Kernel.open(project.root, clock=project.clock) as kernel:
        await write(kernel, MissionCreated(spec=mission_spec()))
        await write(kernel, BranchCreated(title="main"), branch=BRANCH)
        await write(kernel, MissionActivated())
        for index, task in enumerate((T1, T2, T3, T4, T5, T6), start=1):
            spec = runnable(task, command=command)
            await write(kernel, TaskSubmitted(spec=spec), branch=BRANCH)
            await write(kernel, TaskQueued(task=task), branch=BRANCH)
            if index == 6:
                continue  # Already-ready tasks must be scheduled on startup.
            await write(
                kernel,
                TaskDispatched(
                    task=task,
                    vendor=Vendor.CODEX,
                    model="test-model",
                    reason="crash fixture",
                ),
                branch=BRANCH,
            )
            if index >= 2:
                await write(kernel, TaskAccepted(task=task), branch=BRANCH)
            if index >= 3:
                await write(kernel, TaskStarted(task=task), branch=BRANCH)
            if index >= 4:
                delivered = await write(kernel, TaskReported(report=report(task)), branch=BRANCH)
                if index == 5:
                    await write(
                        kernel,
                        TaskChecksCompleted(checks=checks(task, spec)),
                        branch=BRANCH,
                        causation=delivered.id,
                    )
        before = tuple(kernel.events())
        reported_without_result, reported_with_result = (
            event for event in before if event.type is EventType.TASK_REPORTED
        )
        plan = plan_recovery(kernel.state, iter(before))
        assert reported_with_result.id in plan.resolved
        assert reported_without_result in plan.pending and reported_with_result not in plan.pending

    async with project.serve(fake_drivers=restart_fake_drivers) as client:
        for task in (T1, T2, T3):
            await wait_status(client, task, TaskStatus.INTERRUPTED)
        await wait_status(client, T4, TaskStatus.VERIFIED)
        await wait_status(client, T5, TaskStatus.VERIFIED)
        expected = TaskStatus.VERIFIED if restart_fake_drivers else TaskStatus.DISPATCHED
        await wait_status(client, T6, expected)

    async with project.serve(fake_drivers=False) as client:
        await wait_status(client, T4, TaskStatus.VERIFIED)
        await wait_status(client, T5, TaskStatus.VERIFIED)
    expected_count = 2 if restart_fake_drivers else 1
    assert counter.read_text(encoding="utf-8").splitlines() == ["check"] * expected_count

    async with Kernel.open(project.root, clock=project.clock) as kernel:
        history = tuple(kernel.events())
        assert sum(event.type is EventType.KERNEL_RECOVERED for event in history) == 2
        for task in (T1, T2, T3):
            task_events = [event for event in history if event.payload.get("task") == task]
            assert sum(event.type is EventType.TASK_DISPATCHED for event in task_events) == 1
            (interrupted,) = (e for e in task_events if e.type is EventType.TASK_INTERRUPTED)
            assert interrupted.payload["reason"] == "kernel_restart"
        for report_event in (reported_without_result, reported_with_result):
            (result,) = (
                e
                for e in history
                if e.causation == report_event.id and e.type is EventType.TASK_CHECKS_COMPLETED
            )
            assert result.seq > report_event.seq


async def test_stop_cleans_up_running_check_descendants_and_kernel_info(
    project: Project,
    tmp_path: Path,
) -> None:
    pid_path = tmp_path / "pid"
    child = tmp_path / "child.py"
    child.write_text(
        "import os, sys, threading\nfrom pathlib import Path\n"
        "path = Path(sys.argv[1])\n"
        "partial = path.with_suffix('.tmp')\n"
        "partial.write_text(str(os.getpid()), encoding='utf-8')\npartial.replace(path)\n"
        "threading.Event().wait()\n",
        encoding="utf-8",
        newline="\n",
    )
    parent = tmp_path / "parent.py"
    parent.write_text(
        "import subprocess, sys\nsubprocess.run([sys.executable, *sys.argv[1:]], check=True)\n",
        encoding="utf-8",
        newline="\n",
    )
    command = f'"{sys.executable}" "{parent}" "{child}" "{pid_path}"'
    async with project.serve(fake_drivers=True) as client:
        await prepare_mission(client)
        spec = runnable(T1, command=command)
        check = spec.checks[0].model_copy(update={"timeout_s": 60})
        await submit(client, spec.model_copy(update={"checks": (check,)}))
        async with asyncio.timeout(20):
            while not pid_path.is_file():
                (await client.get("/health")).raise_for_status()
        pid = int(pid_path.read_text(encoding="utf-8"))

    assert_process_stopped(pid)
    async with Kernel.open(project.root, clock=project.clock) as kernel:
        assert kernel.state.tasks[T1].status is TaskStatus.REPORTED
        assert kernel.state.tasks[T1].checks is None


async def test_runtime_limit_interrupts_from_committed_timer(project: Project) -> None:
    clock = project.clock
    kernel = MemoryKernel(clock)
    timers = Timers(kernel, clock=clock)
    driver = FakeDriver([Hang()])
    runner = EffectRunner(
        kernel,
        kernel,
        load_policy(project.config),
        git=project.git,
        drivers={Vendor.CODEX: driver},
        clock=clock,
        timers=timers,
    )
    try:
        await kernel.write(MissionCreated(spec=mission_spec()))
        await kernel.write(BranchCreated(title="main"), branch="B-01")
        await kernel.write(MissionActivated())
        spec = runnable(T1).model_copy(update={"constraints": TaskConstraints(max_minutes=1)})
        await kernel.write(TaskSubmitted(spec=spec), branch="B-01")
        await kernel.until(lambda state: state.tasks[T1].status is TaskStatus.RUNNING)

        clock.advance(timedelta(seconds=59))
        assert await timers.fire_due() == ()
        assert kernel.state.tasks[T1].status is TaskStatus.RUNNING
        clock.advance(timedelta(seconds=2))
        (fired,) = await timers.fire_due()
        await asyncio.wait_for(runner.wait_idle(), 15)
        record = kernel.state.tasks[T1]
        assert record.status is TaskStatus.INTERRUPTED
        assert record.interrupt_reason is InterruptReason.TIMEOUT
        assert record.attempts == 1
        (interrupted,) = (e for e in kernel.events if e.type is EventType.TASK_INTERRUPTED)
        assert interrupted.causation == fired.id
        assert fired.type is EventType.TIMER_FIRED
        assert "1-minute runtime limit" in str(interrupted.payload["detail"])
        assert [call.method for call in driver.calls][-2:] == ["interrupt", "close"]
        await runner.on_event(fired, kernel.states[fired.id])
        await asyncio.wait_for(runner.wait_idle(), 15)
        assert kernel.events[-1] == interrupted
    finally:
        timers.stop()
        await runner.close()


async def test_long_worktree_path_is_rejected_before_branch_creation(
    project: Project,
    tmp_path: Path,
) -> None:
    long_root = tmp_path / ("x" * MAX_WORKTREE_PATH)
    ops = GitOps(project.root, long_root)
    await ops.create_integration("M-0001", "main")
    with pytest.raises(
        GitOpsError, match=rf"{MAX_WORKTREE_PATH}-character limit.*shorter Orchestra worktree root"
    ):
        await ops.create_task("M-0001", T1)
    assert not long_root.exists()
    assert not git(project.root, "branch", "--list", f"orchestra/M-0001/{T1}").stdout
