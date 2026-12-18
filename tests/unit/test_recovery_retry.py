"""NFR-02, architecture 5.7: after a restart only idempotent night tasks are retried, once."""

import pytest

from effects_support import MemoryKernel
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.context import render_context, render_resume
from orchestra.kernel.recovery import plan_recovery, record_recovery
from orchestra.kernel.reducers.state import AttemptOutcome, AttemptRecord, TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.mission import Mode
from orchestra.schemas.payloads import (
    BranchCreated,
    MissionActivated,
    MissionCreated,
    TaskAccepted,
    TaskDispatched,
    TaskQueued,
    TaskStarted,
    TaskSubmitted,
)

from support import mission_spec, task_spec

T = "T-0001"


async def running_kernel(mode: Mode, *, idempotent: bool) -> MemoryKernel:
    kernel = MemoryKernel(ManualClock())
    await kernel.write(MissionCreated(spec=mission_spec(mode=mode)))
    await kernel.write(BranchCreated(title="main"), branch="B-01")
    await kernel.write(MissionActivated())
    spec = task_spec(T).model_copy(update={"idempotent": idempotent})
    await kernel.write(TaskSubmitted(spec=spec), branch="B-01")
    await kernel.write(TaskQueued(task=T), branch="B-01")
    await kernel.write(
        TaskDispatched(task=T, vendor=Vendor.CODEX, model="sol", reason="r"), branch="B-01"
    )
    await kernel.write(TaskAccepted(task=T), branch="B-01")
    await kernel.write(TaskStarted(task=T), branch="B-01")
    return kernel


@pytest.mark.parametrize(
    ("mode", "idempotent", "max_auto", "retried"),
    [
        (Mode.NIGHT, True, 1, True),
        (Mode.NIGHT, False, 1, False),
        (Mode.EXPLORE, True, 1, False),
        (Mode.NIGHT, True, 0, False),
    ],
)
async def test_only_an_idempotent_night_task_is_retried_after_a_restart(
    mode: Mode, idempotent: bool, max_auto: int, retried: bool
) -> None:
    kernel = await running_kernel(mode, idempotent=idempotent)
    plan = plan_recovery(kernel.state, kernel.events)
    await record_recovery(kernel, plan, max_auto=max_auto)

    types = [event.type for event in kernel.events[-3:]]
    record = kernel.state.tasks[T]
    if retried:
        assert types == [
            EventType.KERNEL_RECOVERED,
            EventType.TASK_INTERRUPTED,
            EventType.TASK_READY,
        ]
        assert record.status is TaskStatus.READY and record.auto_retries == 1
        ready = kernel.events[-1]
        assert ready.causation == kernel.events[-2].id  # one command, one event, linked
        assert ready.payload["retry"] == "kernel"
    else:
        assert types[-1] is EventType.TASK_INTERRUPTED
        assert record.status is TaskStatus.INTERRUPTED and record.auto_retries == 0


def test_a_resumed_session_and_a_fresh_one_both_read_the_retry_reason() -> None:
    spec = task_spec(T)
    attempt = AttemptRecord(
        number=1,
        vendor=Vendor.CODEX,
        model="sol",
        outcome=AttemptOutcome.INTERRUPTED,
        detail="stalled",
    )
    resumed = render_resume(spec, (T, attempt), answer=None, context=None, retry="try the cache")
    assert "Retry requested: try the cache" in resumed
    fresh = render_context(spec, {}, retry="try the cache")
    assert "## Why this task is retried\ntry the cache" in fresh
    assert "Why this task is retried" not in render_context(spec, {})
    assert "Retry requested" not in render_resume(spec, (T, attempt), answer=None, context=None)
