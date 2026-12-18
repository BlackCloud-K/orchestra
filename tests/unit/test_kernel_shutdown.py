"""An open console (SSE stream) must not keep the kernel from stopping (T-039, item 5)."""

import asyncio
from pathlib import Path

import httpx

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.server import GRACEFUL_SHUTDOWN_SECONDS, TOKEN_FILE, run_kernel
from orchestra.schemas.api import KernelInfo

from support import write_default_configs


async def test_the_kernel_stops_while_a_console_stream_is_open(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    config_dir = tmp_path / "cfg"
    write_default_configs(config_dir)
    stop = asyncio.Event()
    ready: asyncio.Future[KernelInfo] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(
        run_kernel(
            project,
            config_dir=config_dir,
            clock=ManualClock(),
            stop=stop,
            on_ready=ready.set_result,
        )
    )
    info = await asyncio.wait_for(ready, 20)
    token = (config_dir / TOKEN_FILE).read_text(encoding="utf-8").strip()
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{info.port}/api/v1", trust_env=False)
    try:
        async with client.stream(
            "GET", "/stream", headers={"Authorization": f"Bearer {token}"}
        ) as response:
            assert response.status_code == 200
            stop.set()  # `orchestra stop`, Ctrl+C, ...
            done, _ = await asyncio.wait({task}, timeout=8)
            assert done, "run_kernel is still waiting for the open stream to finish"
            await task  # the normal shutdown path ran without an error
    finally:
        stop.set()
        await client.aclose()
        if not task.done():
            await asyncio.wait_for(task, 20)


async def test_stopping_the_kernel_ends_open_streams_without_waiting_for_the_timeout(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    config_dir = tmp_path / "cfg"
    write_default_configs(config_dir)
    stop = asyncio.Event()
    ready: asyncio.Future[KernelInfo] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(
        run_kernel(
            project,
            config_dir=config_dir,
            clock=ManualClock(),
            stop=stop,
            on_ready=ready.set_result,
        )
    )
    info = await asyncio.wait_for(ready, 20)
    token = (config_dir / TOKEN_FILE).read_text(encoding="utf-8").strip()
    client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{info.port}/api/v1", trust_env=False)

    async def read_to_end(response: httpx.Response) -> None:
        async for _ in response.aiter_bytes():
            pass

    try:
        async with client.stream(
            "GET", "/stream", headers={"Authorization": f"Bearer {token}"}
        ) as response:
            assert response.status_code == 200
            stop.set()
            # The stream must end on its own, well before the graceful-shutdown timeout.
            await asyncio.wait_for(read_to_end(response), GRACEFUL_SHUTDOWN_SECONDS - 1)
    finally:
        stop.set()
        await client.aclose()
        await asyncio.wait_for(task, 20)
