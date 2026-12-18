"""Steering reaches the worker (INT-05): into the running turn when the driver can take it, and
at the start of the next turn otherwise."""

import asyncio
import shutil
import subprocess
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from effects_support import MemoryKernel, load_policy, runnable
from orchestra.drivers.fake import Delivery, FakeDriver, Hang, Reply, ScriptStep
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.payloads import (
    BranchCreated,
    MissionActivated,
    MissionCreated,
    TaskAccepted,
    TaskCancelled,
    TaskSteered,
    TaskSubmitted,
)
from orchestra.schemas.spec import TaskConstraints, TaskSpec

from support import mission_spec, report

T1 = "T-0001"
T2 = "T-0002"


class ScriptedWorker(FakeDriver):
    def use(self, *steps: ScriptStep) -> None:
        super().__init__(steps)


@dataclass(slots=True)
class Execution:
    kernel: MemoryKernel
    runner: EffectRunner
    git: GitOps
    driver: ScriptedWorker

    async def submit(self, spec: TaskSpec) -> Event:
        return await self.kernel.write(TaskSubmitted(spec=spec), branch=spec.branch)

    async def settled(self) -> None:
        await asyncio.wait_for(self.runner.wait_idle(), 40)

    async def artifacts(self, task: str = T1) -> Path:
        return await self.git.task_worktree("M-0001", task) / ".orchestra-task"


@pytest.fixture
async def execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Execution]:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "test.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    repo = tmp_path / "project"
    repo.mkdir()
    executable = shutil.which("git")
    assert executable is not None
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Orchestra Test"),
        ("config", "user.email", "orchestra@example.invalid"),
        ("commit", "--allow-empty", "-m", "baseline"),
    ):
        await asyncio.to_thread(
            subprocess.run,
            (executable, *args),
            cwd=repo,
            capture_output=True,
            check=True,
        )

    clock = ManualClock()
    kernel = MemoryKernel(clock)
    await kernel.write(MissionCreated(spec=mission_spec()))
    await kernel.write(MissionActivated())
    await kernel.write(BranchCreated(title="main"), branch="B-01")
    config = load_policy(tmp_path / "config")
    limits = config.global_config.concurrency.model_copy(
        update={"claude": 1, "codex": 1, "agy": 1, "total": 1}
    )
    config = config.model_copy(
        update={
            "global_config": config.global_config.model_copy(update={"concurrency": limits}),
        }
    )
    git = GitOps(repo, tmp_path / "w")  # short: the integration checkout has a longer name
    driver = ScriptedWorker(())
    runner = EffectRunner(
        kernel, kernel, config, git=git, drivers={Vendor.CODEX: driver}, clock=clock
    )
    try:
        yield Execution(kernel, runner, git, driver)
    finally:
        await runner.close()


def delivery(task: str, name: str = "src/output.py", *, questions: tuple[str, ...] = ()) -> Reply:
    worker_report = report(task, questions=questions).model_copy(
        update={"summary": f"Summary for {task}", "files_changed": (name,)}
    )
    files = {name: "hi\n"}
    return Reply("delivered", delivery=Delivery(files, worker_report.model_dump(mode="json")))


async def steered(execution: Execution) -> None:
    """Let the background steering job run (the turn itself hangs, so the runner is not idle)."""
    for _ in range(1000):
        if any(c.method == "steer" for c in execution.driver.calls):
            break
        await asyncio.sleep(0)
    await asyncio.sleep(0)


def scoped(task: str, *, upstream: tuple[str, ...] = ()) -> TaskSpec:
    spec = runnable(task, upstream=upstream)
    return spec.model_copy(update={"constraints": TaskConstraints(paths_allowed=("src/**",))})


async def test_a_note_joins_the_running_turn(execution: Execution) -> None:
    execution.driver.use(Hang())
    await execution.submit(scoped(T1))
    await execution.kernel.until(lambda state: state.tasks[T1].status is TaskStatus.RUNNING)
    assert execution.runner.can_steer(T1)
    await execution.kernel.write(
        TaskSteered(task=T1, text="also cover empty input", queued=False), branch="B-01"
    )
    await steered(execution)
    (call,) = [c for c in execution.driver.calls if c.method == "steer"]
    assert call.input is not None
    assert call.input.text == "also cover empty input"
    assert execution.kernel.state.tasks[T1].pending_steers == ()


async def test_a_note_for_a_deferred_task_opens_its_first_turn(execution: Execution) -> None:
    execution.driver.use(Hang(), delivery(T2, "src/second.py"))
    await execution.submit(scoped(T1))
    await execution.kernel.until(lambda state: state.tasks[T1].status is TaskStatus.RUNNING)
    await execution.submit(scoped(T2))  # the limit is one worker at a time: T-0002 waits
    await execution.kernel.until(lambda state: state.tasks[T2].deferred_reason is not None)
    assert execution.kernel.state.tasks[T2].status is TaskStatus.READY
    assert not execution.runner.can_steer(T2)  # no turn to join
    await execution.kernel.write(
        TaskSteered(task=T2, text="use the second dataset", queued=True), branch="B-01"
    )
    assert execution.kernel.state.tasks[T2].pending_steers == ("use the second dataset",)
    await execution.kernel.write(TaskCancelled(task=T1, reason="make room"), branch="B-01")
    await execution.kernel.until(lambda state: state.tasks[T2].status is TaskStatus.VERIFIED)
    await execution.settled()
    sent = [c.input.text for c in execution.driver.calls if c.method == "send" and c.input]
    assert len(sent) == 2  # T-0001's turn, then T-0002's first
    assert "Notes from the commander" not in sent[0]
    assert sent[1].startswith("## Notes from the commander since your last turn")
    assert "- use the second dataset" in sent[1]
    accepted = [
        TaskAccepted.model_validate(e.payload)
        for e in execution.kernel.events
        if e.type is EventType.TASK_ACCEPTED and e.payload["task"] == T2
    ]
    assert [a.steers_delivered for a in accepted] == [1]
    assert execution.kernel.state.tasks[T2].pending_steers == ()


async def test_a_failed_live_note_is_kept_for_the_next_turn(execution: Execution) -> None:
    execution.driver.use(Hang())
    await execution.submit(scoped(T1))
    await execution.kernel.until(lambda state: state.tasks[T1].status is TaskStatus.RUNNING)
    execution.driver.caps = execution.driver.caps.model_copy(update={"steer": False})  # refuses
    await execution.kernel.write(
        TaskSteered(task=T1, text="late note", queued=False), branch="B-01"
    )
    await steered(execution)
    assert [c.method for c in execution.driver.calls].count("steer") == 1
    assert execution.runner._late_steers[T1] == ["late note"]  # pyright: ignore[reportPrivateUsage]
