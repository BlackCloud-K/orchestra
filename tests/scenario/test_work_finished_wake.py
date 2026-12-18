"""The kernel notices when the last unfinished order of a mission ends (T-049, part 5): it writes
``mission.work_finished`` once at that moment, only for a mission that has a commander."""

import asyncio
import shutil
import subprocess
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from effects_support import MemoryKernel, load_policy, runnable
from orchestra.drivers.fake import FakeDriver, Hang
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor
from orchestra.schemas.payloads import (
    BranchCreated,
    MissionCreated,
    SeatClaimed,
    TaskCancelled,
    TaskSubmitted,
    typed_draft,
)

from support import COMMANDER, COMMANDER_ID, TOKEN, mission_spec


@dataclass(slots=True)
class Setup:
    kernel: MemoryKernel
    runner: EffectRunner


async def open_mission(kernel: MemoryKernel, mission: str, *, seat: bool) -> None:
    for payload, branch in (
        (MissionCreated(spec=mission_spec(mission), active=True), None),
        (BranchCreated(title="main"), "B-01"),
    ):
        await kernel.emit(typed_draft(payload, actor=KernelActor(), mission=mission, branch=branch))
    if seat:
        claim = SeatClaimed(holder=COMMANDER_ID, token_sha256=TOKEN)
        await kernel.emit(typed_draft(claim, actor=COMMANDER, mission=mission))


@pytest.fixture
async def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Setup]:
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
            subprocess.run, (executable, *args), cwd=repo, capture_output=True, check=True
        )
    clock = ManualClock()
    kernel = MemoryKernel(clock)
    await open_mission(kernel, "M-0001", seat=True)
    await open_mission(kernel, "M-0002", seat=False)  # nobody commands it
    config = load_policy(tmp_path / "config")
    git = GitOps(repo, tmp_path / "w")
    driver = FakeDriver((Hang(), Hang(), Hang(), Hang()))
    runner = EffectRunner(
        kernel, kernel, config, git=git, drivers={Vendor.CODEX: driver}, clock=clock
    )
    try:
        yield Setup(kernel, runner)
    finally:
        await runner.close()


def notices(kernel: MemoryKernel, mission: str) -> list[int]:
    return [
        e.seq
        for e in kernel.events
        if e.type is EventType.MISSION_WORK_FINISHED and e.mission == mission
    ]


async def submit(kernel: MemoryKernel, task: str, mission: str) -> None:
    spec = runnable(task).model_copy(update={"mission": mission})
    await kernel.emit(
        typed_draft(TaskSubmitted(spec=spec), actor=KernelActor(), mission=mission, branch="B-01")
    )
    await kernel.until(lambda state: state.tasks[task].status is TaskStatus.RUNNING)


async def end(kernel: MemoryKernel, task: str, mission: str) -> None:
    cancel = TaskCancelled(task=task, reason="done with it")
    await kernel.emit(typed_draft(cancel, actor=KernelActor(), mission=mission, branch="B-01"))
    await kernel.until(lambda state: state.tasks[task].status is TaskStatus.CANCELLED)
    for _ in range(50):  # the notice is written by a job of its own, right after the event
        await asyncio.sleep(0)


async def test_the_commander_is_told_once_when_the_last_order_ends_and_again_after_new_work(
    setup: Setup,
) -> None:
    kernel = setup.kernel
    await submit(kernel, "T-0001", "M-0001")
    await submit(kernel, "T-0002", "M-0001")
    await end(kernel, "T-0001", "M-0001")
    assert notices(kernel, "M-0001") == []  # T-0002 is still running
    await end(kernel, "T-0002", "M-0001")
    first = notices(kernel, "M-0001")
    assert len(first) == 1
    notice = next(e for e in kernel.events if e.seq == first[0])
    assert notice.payload["tasks"] == ["T-0001", "T-0002"]
    assert notice.causation is not None  # it follows the event that ended the last order
    # nothing more happens by itself
    await asyncio.sleep(0.05)
    assert len(notices(kernel, "M-0001")) == 1
    # new work and another end: another notice
    await submit(kernel, "T-0003", "M-0001")
    await end(kernel, "T-0003", "M-0001")
    assert len(notices(kernel, "M-0001")) == 2


async def test_a_mission_without_a_commander_is_not_told_and_the_other_mission_is_not_mixed_in(
    setup: Setup,
) -> None:
    kernel = setup.kernel
    await submit(kernel, "T-0010", "M-0002")
    await end(kernel, "T-0010", "M-0002")
    assert notices(kernel, "M-0002") == []
    assert notices(kernel, "M-0001") == []
