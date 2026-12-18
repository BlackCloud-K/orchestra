"""ACC-14: a project kernel and the personal service run side by side, and stopping the personal
service leaves the project's work orders running (fake drivers, real loopback servers). The
unattended plan has no personal-service dependency; tests/unit/test_unattended.py covers it."""

import asyncio
import shutil
import subprocess
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest

from effects_support import load_policy, runnable
from orchestra.kernel import server
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import kernel_info_path, personal_state_dir
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.api import KernelInfo, TaskDetail

from support import mission_spec

TOKEN = "coexist-test-only"  # noqa: S105 - a test value
MISSION = "M-0001"
BRANCH = "B-01"


@dataclass(frozen=True, slots=True)
class World:
    root: Path
    config: Path
    clock: ManualClock


@pytest.fixture
def world(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> World:
    service_root = tmp_path_factory.mktemp("svc")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(service_root))
    monkeypatch.delenv("ORCHESTRA_PROJECT", raising=False)

    def local_credential(_: Path) -> str:
        return TOKEN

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
    return World(root, config, ManualClock())


@asynccontextmanager
async def serving(
    world: World, *, personal: bool
) -> AsyncGenerator[tuple[httpx.AsyncClient, KernelInfo, asyncio.Event]]:
    """One kernel on the shared configuration directory; ``stop`` ends it."""
    stop = asyncio.Event()
    ready: asyncio.Future[KernelInfo] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(
        server.run_kernel(
            None if personal else world.root,
            config_dir=world.config,
            port=0,
            clock=world.clock,
            stop=stop,
            on_ready=ready.set_result,
            fake_drivers=True,
            personal=personal,
        )
    )
    try:
        info = await asyncio.wait_for(ready, 20)
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{info.port}/api/v1",
            headers={"Authorization": f"Bearer {TOKEN}"},
            trust_env=False,
        ) as client:
            yield client, info, stop
    finally:
        stop.set()
        await asyncio.wait_for(task, 20)


async def wait_verified(client: httpx.AsyncClient, task: str) -> TaskDetail:
    async with asyncio.timeout(25):
        while True:
            response = await client.get(f"/tasks/{task}")
            response.raise_for_status()
            detail = TaskDetail.model_validate_json(response.content)
            if detail.summary.status == TaskStatus.VERIFIED:
                return detail
            assert detail.summary.status not in {
                "failed",
                "cancelled",
                "rejected",
                "interrupted",
            }, detail
            await asyncio.sleep(0.02)


async def event_types(client: httpx.AsyncClient) -> list[str]:
    """Without the quota readings a service takes by itself soon after it starts."""
    result = await client.get("/events")
    assert result.status_code == 200, result.text
    return [event["type"] for event in result.json() if event["type"] != "quota.snapshot"]


async def test_stopping_the_personal_service_leaves_the_project_work_running(world: World) -> None:
    info_file = kernel_info_path(world.config, world.root)
    state = personal_state_dir(world.config)
    async with serving(world, personal=False) as (project, project_info, _):
        created = await project.post("/missions", json=mission_spec().model_dump(mode="json"))
        assert created.status_code == 201, created.text
        branch = await project.post(
            f"/missions/{MISSION}/branches", json={"id": BRANCH, "title": "main"}
        )
        assert branch.status_code == 201, branch.text
        assert (await project.post(f"/missions/{MISSION}:activate")).status_code == 200
        async with serving(world, personal=True) as (personal, personal_info, stop_personal):
            # Two servers: own ports, own state directories, own registrations.
            assert project_info.port != personal_info.port
            assert Path(project_info.project) == world.root.resolve()
            assert Path(personal_info.project) == state.resolve()
            assert info_file.is_file() and (state / "kernel.json").is_file()
            before = await event_types(personal)
            # A work order runs while the personal service is up ...
            spec = runnable("T-0001")
            assert (
                await project.post("/tasks", json=spec.model_dump(mode="json"))
            ).status_code == 201
            await wait_verified(project, "T-0001")
            # ... and the personal service takes no part in it and has no project routes.
            assert await event_types(personal) == before
            for path in ("/missions", "/tasks", "/project/unattended"):
                assert (await personal.get(path)).status_code == 404
            stop_personal.set()
        # The personal service is gone; its registration is removed, the project's stays.
        assert not (state / "kernel.json").exists()
        assert info_file.is_file()
        # An older work order still runs to the end with the personal service stopped.
        spec = runnable("T-0002")
        assert (await project.post("/tasks", json=spec.model_dump(mode="json"))).status_code == 201
        detail = await wait_verified(project, "T-0002")
        assert detail.checks is not None and detail.checks.passed
        assert (await project.get("/health")).status_code == 200
