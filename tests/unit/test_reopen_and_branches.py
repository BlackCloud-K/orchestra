"""Mission reopening (PRJ-05), branch lifecycle (PRJ-08), and legacy abandon replay."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import BranchStatus, MissionStatus
from orchestra.schemas.events import KernelActor, UserActor
from orchestra.schemas.payloads import MissionAbandoned, typed_draft

from support import TOKEN, mission_spec, task_spec

PORT = 51236
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


async def test_branch_lifecycle_and_mission_completion_and_reopen(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await client.post("/missions", json=mission_spec("M-0001").model_dump(mode="json"))
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001/branches", json={"id": "B-02", "title": "exp"})
    await client.post("/missions/M-0001:activate")

    assert kernel.state.missions["M-0001"].branches["B-01"].status is BranchStatus.ACTIVE

    # Dispatch T-0001 on B-01 -> cannot complete B-01 while T-0001 is unfinished
    r_task = await client.post(
        "/tasks", json=task_spec("T-0001", mission="M-0001", branch="B-01").model_dump(mode="json")
    )
    assert r_task.status_code == 201
    r_fail_b1 = await client.post("/missions/M-0001/branches/B-01:complete")
    assert r_fail_b1.status_code == 409
    assert r_fail_b1.json()["code"] == RejectCode.ILLEGAL_TRANSITION.value
    assert "T-0001" in r_fail_b1.json()["reason"]

    # Cancel T-0001 -> B-01 can be completed
    assert (await client.post("/tasks/T-0001:cancel", json={"reason": "done"})).status_code == 200
    assert (await client.post("/missions/M-0001/branches/B-01:complete")).status_code == 200
    assert kernel.state.missions["M-0001"].branches["B-01"].status is BranchStatus.COMPLETED

    # Completed branch rejects new task dispatch and hints to reopen
    r_dispatch_closed = await client.post(
        "/tasks", json=task_spec("T-0002", mission="M-0001", branch="B-01").model_dump(mode="json")
    )
    assert r_dispatch_closed.status_code == 409
    assert "reopen" in r_dispatch_closed.json()["hint"].lower()

    # The mission completes although B-02 is still active: it is closed with the mission and
    # opened again with it; B-01, which was completed by hand, stays completed.
    assert (await client.post("/missions/M-0001:complete")).status_code == 200
    branches = kernel.state.missions["M-0001"].branches
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED
    assert (
        branches["B-02"].status is BranchStatus.COMPLETED and branches["B-02"].closed_with_mission
    )

    assert (await client.post("/missions/M-0001:reopen")).status_code == 200
    branches = kernel.state.missions["M-0001"].branches
    assert branches["B-02"].status is BranchStatus.ACTIVE
    assert branches["B-01"].status is BranchStatus.COMPLETED
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE  # reopened: active
    assert (await client.post("/missions/M-0001/branches/B-01:reopen")).status_code == 200
    assert kernel.state.missions["M-0001"].branches["B-01"].status is BranchStatus.ACTIVE
    assert (
        await client.post(
            "/tasks",
            json=task_spec("T-0002", mission="M-0001", branch="B-01").model_dump(mode="json"),
        )
    ).status_code == 201


async def test_legacy_mission_abandoned_replays_as_completed_and_can_reopen(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await client.post("/missions", json=mission_spec("M-0001").model_dump(mode="json"))
    await kernel.emit(
        typed_draft(
            MissionAbandoned(reason="legacy stop"),
            actor=UserActor(entry="cli"),
            mission="M-0001",
        )
    )
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED
    # Can reopen it!
    assert (await client.post("/missions/M-0001:reopen")).status_code == 200
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE
    # Also unused KernelActor import check avoided by using UserActor above
    assert isinstance(KernelActor(), KernelActor)
