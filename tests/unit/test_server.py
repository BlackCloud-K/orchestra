"""``serve()`` and its helpers: token file, kernel.json, refusal to start, real port."""

import asyncio
import os
import stat
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import ConfigError, kernel_info_path
from orchestra.kernel.core import Kernel
from orchestra.kernel.server import (
    TOKEN_FILE,
    load_or_create_token,
    restrict_to_current_user,
    run_kernel,
    serve,
)
from orchestra.kernel.store import StoreLockedError
from orchestra.schemas.api import KernelInfo

from support import dump_yaml, write_default_configs


def test_token_is_generated_once_and_reused(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    token = load_or_create_token(config_dir)
    assert len(token) == 64
    int(token, 16)  # hex
    assert load_or_create_token(config_dir) == token
    assert (config_dir / TOKEN_FILE).read_text(encoding="utf-8").strip() == token


def test_empty_token_file_is_replaced(tmp_path: Path) -> None:
    (tmp_path / TOKEN_FILE).write_text("\n", encoding="utf-8")
    assert len(load_or_create_token(tmp_path)) == 64


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_token_file_is_private_on_posix(tmp_path: Path) -> None:
    load_or_create_token(tmp_path)
    mode = stat.S_IMODE((tmp_path / TOKEN_FILE).stat().st_mode)
    assert mode == 0o600


@pytest.mark.skipif(sys.platform != "win32", reason="Windows ACLs")
@pytest.mark.parametrize("own_entry", [False, True])
def test_token_file_acl_keeps_only_the_current_user_on_windows(
    tmp_path: Path, own_entry: bool
) -> None:
    path = tmp_path / "secret"
    path.write_text("x", encoding="utf-8")
    icacls = Path(os.environ["SYSTEMROOT"]) / "System32" / "icacls.exe"
    if own_entry:  # set on the file itself, not inherited: Everyone may read
        subprocess.run(  # noqa: S603 - fixed arguments
            [str(icacls), str(path), "/grant", "*S-1-1-0:(R)"], capture_output=True, check=True
        )
    restrict_to_current_user(path)
    out = subprocess.run(  # noqa: S603 - fixed arguments
        [str(icacls), str(path)], capture_output=True, check=True
    ).stdout.decode("utf-8", errors="replace")
    assert out.count(":(") == 1  # exactly one entry: the current user


def test_restrict_failure_only_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setenv("SYSTEMROOT", str(tmp_path / "no-such-dir"))
    path = tmp_path / "secret"
    path.write_text("x", encoding="utf-8")
    restrict_to_current_user(path)
    assert "icacls" in caplog.text


def prepare(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / "project"
    project.mkdir()
    config_dir = tmp_path / "cfg"
    write_default_configs(config_dir)
    return project, config_dir


async def test_serve_end_to_end_on_a_random_port(tmp_path: Path) -> None:
    project, config_dir = prepare(tmp_path)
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
    info_file = kernel_info_path(config_dir, project)
    try:
        info = await asyncio.wait_for(ready, 20)
        on_disk = KernelInfo.model_validate_json(info_file.read_text(encoding="utf-8"))
        assert on_disk == info
        assert info.project == str(project.resolve())
        token = (config_dir / TOKEN_FILE).read_text(encoding="utf-8").strip()
        base = f"http://127.0.0.1:{info.port}/api/v1"
        async with httpx.AsyncClient(base_url=base, trust_env=False) as client:
            health = await client.get("/health")
            assert health.json() == {"ok": True, "seq": 0}
            denied = await client.get("/status")
            assert denied.status_code == 401
            status = await client.get("/status", headers={"Authorization": f"Bearer {token}"})
            assert status.status_code == 200
            assert status.json()["seq"] == 0

        # a second kernel on the same project is refused while the first runs
        with pytest.raises(StoreLockedError):
            await run_kernel(project, config_dir=tmp_path / "cfg", clock=ManualClock())
        assert info_file.exists()  # the refused start must not delete it
    finally:
        stop.set()
        await asyncio.wait_for(task, 20)
    assert not info_file.exists()
    # the log lock was released: the project can be opened again
    async with Kernel.open(project, clock=ManualClock()):
        pass


def test_serve_refuses_an_invalid_config(tmp_path: Path) -> None:
    project, config_dir = prepare(tmp_path)
    global_raw, _ = write_default_configs(config_dir)
    global_raw["vendors"] = "not a mapping"
    dump_yaml(config_dir / "config.yaml", global_raw)
    with pytest.raises(ConfigError) as info:
        serve(project, config_dir=config_dir)
    assert info.value.issues
    assert not kernel_info_path(config_dir, project).exists()
    assert not (project / ".orchestra").exists()


def test_serve_refuses_missing_config(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        serve(tmp_path, config_dir=tmp_path / "empty")


async def test_port_in_use_is_reported_with_advice(tmp_path: Path) -> None:
    project, config_dir = prepare(tmp_path)
    blocker = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = blocker.sockets[0].getsockname()[1]
    try:
        with pytest.raises(OSError, match="free port"):
            await run_kernel(project, config_dir=config_dir, port=port, clock=ManualClock())
    finally:
        blocker.close()
        await blocker.wait_closed()
    assert not kernel_info_path(config_dir, project).exists()
    async with Kernel.open(project, clock=ManualClock()):
        pass  # the failed start released the lock
