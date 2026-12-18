"""WP2.10 scenarios: stall detection, retries, automatic retries, cascade and reviewer reroute.

The real reducers, effect runner, scheduler, timers and git run against scripted fake drivers.
Time only moves with the manual clock (ADR-08): a timer fires when the test advances the clock
and calls ``fire_due``; nothing sleeps.
"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest

from effects_support import MemoryKernel, load_policy, runnable
from orchestra.drivers.base import ExecutionError
from orchestra.drivers.fake import Crash, Hang
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.reducers import replay
from orchestra.kernel.reducers.state import TaskRecord, TaskStatus
from orchestra.kernel.timers import Timers
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventType, UserActor
from orchestra.schemas.payloads import (
    InterruptReason,
    Payload,
    RetryBy,
    ReviewRequested,
    TaskCancelled,
    TaskReady,
    TaskSubmitted,
    VendorPaused,
    typed_draft,
)
from orchestra.schemas.spec import ReviewPolicy, TaskSpec
from scenario.test_review_pipeline import (
    AUTHOR,
    Scripted,
    init_repo,
    reviewed_task,
    start_mission,
    verdict,
    work,
)

STALL = timedelta(minutes=15)
T = AUTHOR
USER = UserActor(entry="cli")


@dataclass(slots=True)
class Rig:
    kernel: MemoryKernel
    runner: EffectRunner
    timers: Timers
    git: GitOps
    codex: Scripted
    claude: Scripted
    agy: Scripted
    clock: ManualClock

    async def submit(self, spec: TaskSpec) -> None:
        await self.kernel.write(TaskSubmitted(spec=spec), branch=spec.branch)

    async def settled(self) -> None:
        await asyncio.wait_for(self.runner.wait_idle(), 60)

    async def running(self, task: str = T) -> None:
        await self.kernel.until(
            lambda s: task in s.tasks and s.tasks[task].status is TaskStatus.RUNNING
        )

    async def command(self, payload: Payload) -> Event:
        record = self.kernel.state.tasks[getattr(payload, "task")]  # noqa: B009
        draft = typed_draft(
            payload, actor=USER, mission=record.spec.mission, branch=record.spec.branch
        )
        return await self.kernel.emit(draft)

    async def fire(self, delta: timedelta) -> tuple[Event, ...]:
        """Move the clock and commit the timers that fell due; then let the effects finish."""
        self.clock.advance(delta)
        fired = await self.timers.fire_due()
        if fired:  # a hanging worker keeps the runner busy until its timer fires
            await self.settled()
        return fired

    async def yield_loop(self) -> None:
        """Let the runner consume what a driver queued (no real time passes)."""
        for _ in range(20):
            await asyncio.sleep(0)

    def record(self, task: str = T) -> TaskRecord:
        return self.kernel.state.tasks[task]

    def of_type(self, type_: EventType) -> list[Event]:
        return [e for e in self.kernel.events if e.type is type_]

    async def worktree(self, task: str) -> Path:
        return await self.git.task_worktree("M-0001", task)


@pytest.fixture
async def rig(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Rig]:
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "test.gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    await init_repo(tmp_path / "project")
    clock = ManualClock()
    kernel = MemoryKernel(clock)
    await start_mission(kernel)
    config = load_policy(tmp_path / "config")
    limits = config.global_config.concurrency.model_copy(
        update={"claude": 1, "codex": 1, "agy": 1, "total": 2}
    )
    config = config.model_copy(
        update={"global_config": config.global_config.model_copy(update={"concurrency": limits})}
    )
    git = GitOps(tmp_path / "project", tmp_path / "worktrees")
    codex, claude, agy = Scripted(Vendor.CODEX), Scripted(Vendor.CLAUDE), Scripted(Vendor.AGY)
    timers = Timers(kernel, clock=clock)
    runner = EffectRunner(
        kernel,
        kernel,
        config,
        git=git,
        drivers={Vendor.CODEX: codex, Vendor.CLAUDE: claude, Vendor.AGY: agy},
        clock=clock,
        timers=timers,
    )
    try:
        yield Rig(kernel, runner, timers, git, codex, claude, agy, clock)
    finally:
        timers.stop()
        await runner.close()


def plain(task: str = T) -> TaskSpec:
    return runnable(task).model_copy(update={"review": ReviewPolicy.NONE})


# ---------------------------------------------------------------------------- stall detection


async def test_a_silent_worker_is_interrupted_as_stalled_and_keeps_its_worktree(rig: Rig) -> None:
    rig.codex.use(Hang())
    await rig.submit(plain())
    await rig.running()

    assert await rig.fire(STALL - timedelta(seconds=1)) == ()
    assert rig.record().status is TaskStatus.RUNNING
    (fired,) = await rig.fire(timedelta(seconds=2))

    record = rig.record()
    assert record.status is TaskStatus.INTERRUPTED
    assert record.interrupt_reason is InterruptReason.STALLED
    (interrupted,) = rig.of_type(EventType.TASK_INTERRUPTED)
    assert interrupted.causation == fired.id and fired.type is EventType.TIMER_FIRED
    assert "15 minutes" in str(interrupted.payload["detail"])
    assert [call.method for call in rig.codex.calls][-2:] == ["interrupt", "close"]
    assert (await rig.worktree(T)).is_dir()  # the worktree stays for inspection
    assert not rig.of_type(EventType.TASK_READY)  # a stall is never retried by itself


async def test_events_that_keep_arriving_are_not_mistaken_for_a_stall(rig: Rig) -> None:
    rig.codex.use(Hang())
    await rig.submit(plain())
    await rig.running()
    logged = len(rig.kernel.events)

    for step in range(4):  # 40 minutes in all, never 15 without an event
        rig.clock.advance(timedelta(minutes=10))
        rig.codex.push_progress(f"step {step}")
        await rig.yield_loop()
        assert await rig.timers.fire_due() == ()
    assert rig.record().status is TaskStatus.RUNNING
    assert len(rig.kernel.events) == logged  # re-arming the deadline writes nothing to the log

    await rig.fire(timedelta(minutes=14))
    assert rig.record().status is TaskStatus.RUNNING
    await rig.fire(timedelta(minutes=2))  # 16 minutes of silence
    assert rig.record().interrupt_reason is InterruptReason.STALLED


async def test_a_task_that_finishes_leaves_no_stall_deadline_behind(rig: Rig) -> None:
    rig.codex.use(work(T, "x = 1\n"))
    await rig.submit(plain())
    await rig.settled()
    assert rig.record().status is TaskStatus.VERIFIED
    assert await rig.fire(timedelta(hours=3)) == ()


# ---------------------------------------------------------------------------- :retry


async def test_a_stalled_task_is_retried_and_the_executor_is_told_why(rig: Rig) -> None:
    rig.codex.use(Hang(), work(T, "x = 1\n"))
    await rig.submit(plain())
    await rig.running()
    await rig.fire(STALL + timedelta(seconds=1))
    assert rig.record().status is TaskStatus.INTERRUPTED

    await rig.command(TaskReady(task=T, reason="skip the slow test", retry=RetryBy.USER))
    await rig.settled()

    record = rig.record()
    assert (record.status, record.attempts) == (TaskStatus.VERIFIED, 2)
    assert record.attempt_log[-1].retry == "skip the slow test"
    context = (await rig.worktree(T)) / ".orchestra-task" / "context.md"
    text = context.read_text(encoding="utf-8")
    assert "Why this task is retried" in text and "skip the slow test" in text
    assert "skip the slow test" in rig.codex.sends()[-1]  # the first message carries the context
    assert replay(rig.kernel.events) == rig.kernel.state


# ---------------------------------------------------------------------------- automatic retries


async def test_a_transient_error_is_retried_once_automatically(rig: Rig) -> None:
    rig.codex.use(ExecutionError(category="transient", raw="502 from the vendor"), work(T, "x\n"))
    await rig.submit(plain())
    await rig.settled()

    record = rig.record()
    assert (record.status, record.attempts, record.auto_retries) == (TaskStatus.VERIFIED, 2, 1)
    (ready,) = rig.of_type(EventType.TASK_READY)
    assert ready.payload["retry"] == "kernel" and "automatic retry 1 of 1" in str(
        ready.payload["reason"]
    )
    assert "502 from the vendor" in str(record.attempt_log[-1].retry)


async def test_the_second_transient_error_is_left_to_a_person(rig: Rig) -> None:
    err = ExecutionError(category="transient", raw="still down")
    rig.codex.use(err, err)
    await rig.submit(plain())
    await rig.settled()

    record = rig.record()
    assert record.status is TaskStatus.INTERRUPTED
    assert record.interrupt_reason is InterruptReason.TRANSIENT_ERROR
    assert (record.attempts, record.auto_retries) == (2, 1)
    assert len(rig.of_type(EventType.TASK_READY)) == 1


@pytest.mark.parametrize("failure", [Crash(), Hang()], ids=["crash", "stall"])
async def test_a_crash_or_a_stall_is_never_retried_automatically(
    rig: Rig, failure: Crash | Hang
) -> None:
    rig.codex.use(failure)
    await rig.submit(plain())
    if isinstance(failure, Hang):
        await rig.running()
        await rig.fire(STALL + timedelta(seconds=1))
    await rig.settled()
    assert rig.record().status is TaskStatus.INTERRUPTED
    assert not rig.of_type(EventType.TASK_READY)


# ---------------------------------------------------------------------------- cascade on cancel


async def test_cancelling_a_running_review_stops_it_and_leaves_the_task_verified(
    rig: Rig,
) -> None:
    rig.codex.use(work(T, "x = 1\n"))
    rig.claude.use(Hang())
    await rig.submit(reviewed_task())
    await rig.settled()
    assert rig.record().status is TaskStatus.VERIFIED
    await rig.command(ReviewRequested(task=T))
    await rig.running("T-0002")

    await rig.command(TaskCancelled(task="T-0002", reason="wrong direction"))
    await rig.settled()

    review = rig.record("T-0002")
    assert review.status is TaskStatus.CANCELLED and "wrong direction" in str(review.end_reason)
    assert rig.record().status is TaskStatus.VERIFIED
    assert [call.method for call in rig.claude.calls][-2:] == ["interrupt", "close"]
    assert len(rig.of_type(EventType.TASK_CANCELLED)) == 1  # one command, one event
    assert replay(rig.kernel.events) == rig.kernel.state


# ---------------------------------------------------------------------------- :review


async def test_a_failed_review_is_asked_for_again_through_the_user_command(rig: Rig) -> None:
    rig.codex.use(work(T, "x = 1\n"))
    rig.claude.use(verdict("maybe"), verdict("approve"))
    await rig.submit(reviewed_task())
    await rig.settled()
    await rig.command(ReviewRequested(task=T))
    await rig.settled()
    assert rig.record("T-0002").status is TaskStatus.FAILED
    assert rig.record().status is TaskStatus.VERIFIED  # the failed review changed nothing

    await rig.command(ReviewRequested(task=T))
    await rig.settled()

    assert rig.record("T-0003").spec.review_of == T
    assert rig.record("T-0003").status is TaskStatus.VERIFIED
    assert rig.record().status is TaskStatus.VERIFIED
    assert rig.record().review_round == 1  # asking again did not use up a round


# ---------------------------------------------------------------------------- reviewer reroute


async def pause(rig: Rig, vendor: Vendor) -> None:
    until = rig.clock.now() + timedelta(hours=5)
    await rig.kernel.write(VendorPaused(vendor=vendor, until=until, resume_at=until))


async def test_a_review_goes_to_the_next_vendor_when_the_first_has_no_quota(rig: Rig) -> None:
    await pause(rig, Vendor.CLAUDE)
    rig.codex.use(work(T, "x = 1\n"))
    rig.agy.use(verdict("approve"))
    await rig.submit(reviewed_task())
    await rig.settled()
    await rig.command(ReviewRequested(task=T))
    await rig.settled()

    review = rig.record("T-0002")
    assert review.vendor is Vendor.AGY and review.status is TaskStatus.VERIFIED
    assert rig.record().status is TaskStatus.VERIFIED
    assert not rig.claude.calls
    routes = rig.of_type(EventType.TASK_DISPATCHED)
    dispatched = [e for e in routes if e.payload["task"] == "T-0002"]
    assert "preferred reviewer had no quota" in str(dispatched[0].payload["reason"])


async def test_a_review_waits_with_a_reason_when_no_candidate_has_quota(rig: Rig) -> None:
    rig.codex.use(work(T, "x = 1\n"))
    await rig.submit(reviewed_task())
    await rig.settled()
    for vendor in (Vendor.CLAUDE, Vendor.AGY, Vendor.CODEX):
        await pause(rig, vendor)
    await rig.command(ReviewRequested(task=T))
    await rig.settled()

    review = rig.record("T-0002")
    assert review.status is TaskStatus.READY
    assert "claude hit its usage limit" in str(review.deferred_reason)
    assert "add a reviewer from another vendor" in str(review.deferred_reason)
    assert rig.record().status is TaskStatus.VERIFIED  # waiting for a reviewer changes nothing
