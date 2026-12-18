"""Multi-project concurrent kernels & discovery order (CON-11)."""

import os
from datetime import UTC, datetime
from pathlib import Path

import pytest

from orchestra.client import KernelClient, KernelNotRunningError
from orchestra.desktop.launcher import read_running_kernel
from orchestra.kernel.config import ensure_default_configs, kernel_info_path
from orchestra.project.init import init_project
from orchestra.schemas.api import KernelInfo

TS = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def _write_project_kernel(
    config_dir: Path, project: Path, *, port: int, pid: int | None = None
) -> Path:
    info = KernelInfo(
        port=port, pid=pid or os.getpid(), project=str(project.resolve()), started_at=TS
    )
    path = kernel_info_path(config_dir, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(info.model_dump_json(), encoding="utf-8")
    return path


def test_desktop_launcher_supports_two_concurrent_projects(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "token").write_text("tok-123", encoding="utf-8")
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    _write_project_kernel(config_dir, proj_a, port=41001, pid=101)
    _write_project_kernel(config_dir, proj_b, port=41002, pid=102)

    res_a = read_running_kernel(
        proj_a, config_dir, health_check=lambda p: p == 41001, pid_alive=lambda pid: pid == 101
    )
    res_b = read_running_kernel(
        proj_b, config_dir, health_check=lambda p: p == 41002, pid_alive=lambda pid: pid == 102
    )
    assert res_a == (41001, "tok-123")
    assert res_b == (41002, "tok-123")


def test_desktop_launcher_legacy_kernel_json_compat_without_blocking_other_projects(
    tmp_path: Path,
) -> None:
    config_dir = tmp_path / "cfg"
    config_dir.mkdir()
    (config_dir / "token").write_text("tok-legacy", encoding="utf-8")
    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()

    legacy = KernelInfo(port=41010, pid=201, project=str(proj_a.resolve()), started_at=TS)
    (config_dir / "kernel.json").write_text(legacy.model_dump_json(), encoding="utf-8")

    assert read_running_kernel(
        proj_a, config_dir, health_check=lambda p: p == 41010, pid_alive=lambda pid: pid == 201
    ) == (41010, "tok-legacy")
    # Another project does not error when legacy kernel.json belongs to proj_a
    assert (
        read_running_kernel(
            proj_b,
            config_dir,
            health_check=lambda p: True,
            pid_alive=lambda pid: True,
        )
        is None
    )


def test_client_discovery_order_and_ambiguity_error(tmp_path: Path) -> None:
    config_dir = tmp_path / "cfg"
    ensure_default_configs(config_dir)
    (config_dir / "token").write_text("tok-xyz", encoding="utf-8")

    proj_a = tmp_path / "proj_a"
    proj_b = tmp_path / "proj_b"
    proj_a.mkdir()
    proj_b.mkdir()
    init_project(proj_a)
    init_project(proj_b)

    sub_b = proj_b / "src" / "nested"
    sub_b.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()

    # Only proj_a running -> sole kernel fallback works even from outside
    path_a = _write_project_kernel(config_dir, proj_a, port=42001)
    with KernelClient.from_config_dir(config_dir, cwd=outside) as c:
        assert c.base_url == "http://127.0.0.1:42001"

    # Now both proj_a and proj_b running
    _write_project_kernel(config_dir, proj_b, port=42002)

    # 1. Explicit --project wins even when cwd is inside proj_b
    with KernelClient.from_config_dir(config_dir, project=proj_a, cwd=sub_b) as c:
        assert c.base_url == "http://127.0.0.1:42001"

    # 2. CWD inside proj_b/src/nested finds proj_b
    with KernelClient.from_config_dir(config_dir, cwd=sub_b) as c:
        assert c.base_url == "http://127.0.0.1:42002"

    # 3. Outside any project with 2 running kernels -> error listing both and hinting --project
    with pytest.raises(KernelNotRunningError) as exc_info:
        KernelClient.from_config_dir(config_dir, cwd=outside)
    assert "42001" in exc_info.value.reason
    assert "42002" in exc_info.value.reason
    assert str(proj_a.resolve()) in exc_info.value.reason
    assert str(proj_b.resolve()) in exc_info.value.reason
    assert "--project" in exc_info.value.hint

    # Clean up proj_a -> sole running kernel proj_b is selected again
    path_a.unlink()
    with KernelClient.from_config_dir(config_dir, cwd=outside) as c:
        assert c.base_url == "http://127.0.0.1:42002"
