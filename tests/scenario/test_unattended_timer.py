"""T-054a: the end time of an unattended run is a timer; when it fires the kernel ends the run."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest

from effects_support import MemoryKernel, load_policy, runnable
from orchestra.drivers.fake import FakeDriver, Hang
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects import EffectRunner
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.timers import Timers, unattended_end_timer
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BranchCreated,
    ConsentChannel,
    MissionCreated,
    TaskSubmitted,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UnattendedStatus,
    UserConsent,
    typed_draft,
)

from support import COMMANDER, USER, mission_spec, poll_until, step_payload


@dataclass(slots=True)
class Setup:
    kernel: MemoryKernel
    timers: Timers
    clock: ManualClock


@pytest.fixture
async def setup(tmp_path: Path) -> AsyncIterator[Setup]:
    clock = ManualClock()
    kernel = MemoryKernel(clock)
    for payload, branch in (
        (MissionCreated(spec=mission_spec("M-0001"), active=True), None),
        (BranchCreated(title="main"), "B-01"),
    ):
        await kernel.emit(
            typed_draft(payload, actor=KernelActor(), mission="M-0001", branch=branch)
        )
    spec = runnable("T-0001")
    await kernel.emit(
        typed_draft(TaskSubmitted(spec=spec), actor=KernelActor(), mission="M-0001", branch="B-01")
    )
    timers = Timers(kernel, clock=clock)
    # no drivers: the work order stays queued, which is all a plan needs
    runner = EffectRunner(
        kernel,
        kernel,
        load_policy(tmp_path / "config"),
        git=GitOps(tmp_path / "repo", tmp_path / "w"),
        drivers={Vendor.CODEX: FakeDriver((Hang(),))},
        clock=clock,
        timers=timers,
        drivers_enabled=False,
    )
    try:
        yield Setup(kernel, timers, clock)
    finally:
        await runner.close()


async def drain() -> None:
    for _ in range(50):
        await asyncio.sleep(0)


async def plan_and_start(setup: Setup, *, hours: int = 6) -> None:
    kernel = setup.kernel
    ends = setup.clock.now() + timedelta(hours=hours)
    card = ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan")
    await kernel.emit(typed_draft(card, actor=COMMANDER))
    plan = UnattendedPlanned(approval="A-0001", tickets=("T-0001",), ends_at=ends)
    await kernel.emit(typed_draft(plan, actor=COMMANDER))
    yes = ApprovalResolved(
        approval="A-0001", approved=True, consent=UserConsent(channel=ConsentChannel.CONSOLE)
    )
    await kernel.emit(typed_draft(yes, actor=USER))
    await kernel.emit(typed_draft(UnattendedStarted(approval="A-0001"), actor=COMMANDER))


def ended_events(kernel: MemoryKernel) -> list[int]:
    return [e.seq for e in kernel.events if e.type is EventType.UNATTENDED_ENDED]


async def test_the_timer_fires_at_ends_at_and_the_kernel_ends_the_run(setup: Setup) -> None:
    kernel = setup.kernel
    await plan_and_start(setup)
    await drain()
    # the timer is armed for ends_at and does nothing before it
    setup.clock.advance(timedelta(hours=5, minutes=59))
    assert await setup.timers.fire_due() == ()
    assert ended_events(kernel) == []
    setup.clock.advance(timedelta(minutes=2))
    (fired,) = await setup.timers.fire_due()
    assert fired.payload["name"] == unattended_end_timer("A-0001")
    await kernel.until(lambda s: s.unattended is not None and s.unattended.status.value == "ended")
    (seq,) = ended_events(kernel)
    ended = next(e for e in kernel.events if e.seq == seq)
    assert ended.payload == {
        "approval": "A-0001",
        "reason": "expired",
        "spent": {},
        "started": True,
    }
    assert ended.causation == fired.id  # it follows the timer.fired event (ADR-08)
    # nothing more happens by itself
    await drain()
    assert len(ended_events(kernel)) == 1


async def test_an_early_end_cancels_the_timer(setup: Setup) -> None:
    kernel = setup.kernel
    await plan_and_start(setup)
    await drain()
    early = UnattendedEnded(approval="A-0001", reason="requested")
    await kernel.emit(typed_draft(early, actor=USER))
    await drain()
    setup.clock.advance(timedelta(hours=7))
    assert await setup.timers.fire_due() == ()
    assert len(ended_events(kernel)) == 1
    assert kernel.state.unattended is not None
    assert kernel.state.unattended.status is UnattendedStatus.ENDED


async def test_a_plan_that_never_starts_arms_no_timer(setup: Setup) -> None:
    kernel = setup.kernel
    ends = setup.clock.now() + timedelta(hours=1)
    card = ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan")
    await kernel.emit(typed_draft(card, actor=COMMANDER))
    plan = UnattendedPlanned(approval="A-0001", tickets=("T-0001",), ends_at=ends)
    await kernel.emit(typed_draft(plan, actor=COMMANDER))
    await drain()
    setup.clock.advance(timedelta(hours=2))
    assert await setup.timers.fire_due() == ()
    assert ended_events(kernel) == []
    assert kernel.state.tasks["T-0001"].status is not TaskStatus.RUNNING


async def test_the_kernel_ends_the_run_when_its_plan_is_done(setup: Setup) -> None:
    """T-055: nothing left to plan and every work order of the plan has an end: plan_complete."""
    kernel = setup.kernel
    await plan_and_start(setup)
    await drain()
    assert ended_events(kernel) == []  # T-0001 is still queued
    cancel = step_payload(kernel, "T-0001", "cancelled")
    await kernel.emit(typed_draft(cancel, actor=KernelActor(), mission="M-0001", branch="B-01"))
    await poll_until(lambda: len(ended_events(kernel)) == 1)
    (seq,) = ended_events(kernel)
    ended = next(e for e in kernel.events if e.seq == seq)
    assert ended.payload["reason"] == "plan_complete"
    assert ended.actor == KernelActor()
    assert kernel.state.unattended is not None
    assert kernel.state.unattended.status is UnattendedStatus.ENDED
    await drain()
    assert len(ended_events(kernel)) == 1
