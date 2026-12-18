"""Session environments never go through the kernel's own environment (T-088, NFR-11).

Each task's session carries its token and project in ``SessionSpec.env``; ``os.environ`` of the
kernel process stays the same however many sessions start, run in parallel, or end.
"""

import asyncio
import os
from collections.abc import Mapping

import pytest

from effects_support import runnable
from orchestra.drivers.base import Session, SessionSpec
from orchestra.drivers.fake import FakeDriver
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.common import Vendor
from scenario_support import KernelHarness, delivered

T1, T2 = "T-0001", "T-0002"
TOKEN_ENV = "ORCHESTRA_TASK_TOKEN"  # noqa: S105 - a variable name, not a secret
PROJECT_ENV = "ORCHESTRA_PROJECT"
OPEN_WAIT = 20.0


def _child_view(spec: SessionSpec) -> Mapping[str, str]:
    """What a driver hands its child: the kernel's environment, then the session's own."""
    return {**os.environ, **spec.env}


async def _until_token_gone() -> None:
    """Yield to the loop until the kernel's environment has no task token (bounded, no clock)."""
    for _ in range(10_000):
        if TOKEN_ENV not in os.environ:
            return
        await asyncio.sleep(0)


def _run_two_parallel_sessions(
    harness: KernelHarness, monkeypatch: pytest.MonkeyPatch
) -> dict[str, Mapping[str, str]]:
    """Run T-0001 (Codex) and T-0002 (Claude) with overlapping opens; return what each saw."""
    monkeypatch.delenv(TOKEN_ENV, raising=False)
    monkeypatch.delenv(PROJECT_ENV, raising=False)
    seen: dict[str, Mapping[str, str]] = {}
    barrier: dict[str, asyncio.Barrier] = {}
    arrivals: list[str] = []
    orig_open = FakeDriver.open

    async def wrapped_open(self: FakeDriver, spec: SessionSpec) -> Session:
        # Both sessions are inside open() at once when they look at their environment, and
        # neither leaves open() before the other has looked.
        gate = barrier.setdefault("gate", asyncio.Barrier(2))
        arrivals.append(spec.task)
        await asyncio.wait_for(gate.wait(), OPEN_WAIT)
        seen[spec.task] = dict(_child_view(spec))
        await asyncio.wait_for(gate.wait(), OPEN_WAIT)
        if spec.task == arrivals[-1]:
            # The later session leaves open() only after the earlier one has finished its open:
            # anything the earlier one undid in the kernel's environment is gone by then.
            await _until_token_gone()
        return await orig_open(self, spec)

    monkeypatch.setattr(FakeDriver, "open", wrapped_open)
    harness.start()
    harness.prepare_mission()
    harness.script(T1, delivered(T1, "One."))
    harness.script(T2, delivered(T2, "Two."))
    harness.submit(runnable(T1, pin_vendor=Vendor.CODEX))
    harness.submit(runnable(T2, pin_vendor=Vendor.CLAUDE))
    harness.wait_status(T1, TaskStatus.VERIFIED)
    harness.wait_status(T2, TaskStatus.VERIFIED)
    return seen


def test_parallel_sessions_each_get_their_own_token_and_project(
    harness: KernelHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = _run_two_parallel_sessions(harness, monkeypatch)
    one, two = seen[T1].get(TOKEN_ENV), seen[T2].get(TOKEN_ENV)
    assert one and two
    assert one != two, "both sessions saw the same task token"
    for task in (T1, T2):
        assert seen[task].get(PROJECT_ENV) == str(harness.layout.root)


def test_sessions_leave_no_token_or_project_in_the_kernel_environment(
    harness: KernelHarness, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = {
        k: v
        for k, v in os.environ.items()
        if k.upper().startswith("ORCHESTRA_") and k.upper() not in {TOKEN_ENV, PROJECT_ENV}
    }
    _run_two_parallel_sessions(harness, monkeypatch)
    # Booleans only: a failing ``in os.environ`` would print the whole environment.
    token_left = TOKEN_ENV in os.environ
    project_left = PROJECT_ENV in os.environ
    assert not token_left, "a task token stayed in the kernel's environment"
    assert not project_left, "a project path stayed in the kernel's environment"
    after = {k: v for k, v in os.environ.items() if k.upper().startswith("ORCHESTRA_")}
    assert after == before
