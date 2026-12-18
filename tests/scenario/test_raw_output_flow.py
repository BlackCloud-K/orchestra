"""End-to-end scenario test for raw CLI output saving, API/CLI retrieval, and JSON logs."""

import asyncio
import json
import time
from pathlib import Path

from typer.testing import CliRunner

from orchestra.cli.main import app
from orchestra.client import KernelClient
from orchestra.drivers.process import raw_stream_path
from orchestra.kernel import server
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import ensure_default_configs
from orchestra.project.init import init_project
from orchestra.schemas.api import BranchBody, KernelInfo, TaskRawResponse
from unit.test_gitops import git

from support import TS, mission_spec, task_spec

runner = CliRunner()


def _init_repo(proj: Path) -> None:
    proj.mkdir()
    git(proj, "init")
    git(proj, "config", "user.email", "test@example.com")
    git(proj, "config", "user.name", "Test User")
    (proj / "README.md").write_text("hello\n", encoding="utf-8")
    git(proj, "add", ".")
    git(proj, "commit", "-m", "init")
    init_project(proj)


async def test_fake_driver_saves_raw_output_and_kernel_writes_json_logs(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    cfg = tmp_path / "cfg"
    _init_repo(proj)
    ensure_default_configs(cfg)

    stop = asyncio.Event()
    ready = asyncio.Event()

    def on_ready(_info: KernelInfo) -> None:
        ready.set()

    serving = asyncio.create_task(
        server.run_kernel(
            proj,
            config_dir=cfg,
            port=0,
            clock=ManualClock(TS),
            stop=stop,
            on_ready=on_ready,
            fake_drivers=True,
        )
    )
    try:
        await asyncio.wait_for(ready.wait(), timeout=10.0)

        def _drive() -> TaskRawResponse:
            with KernelClient.from_config_dir(cfg) as client:
                client.create_mission(mission_spec("M-0001"))
                client.create_branch("M-0001", BranchBody(id="B-01", title="main"))
                client.activate_mission("M-0001")
                client.dispatch_task(task_spec("T-0001"))

                # Up to 30 s: under a parallel run the fake task can take well over 5 s.
                for _ in range(600):
                    detail = client.get_task("T-0001")
                    if detail.summary.status in {"verified", "failed", "reported"}:
                        break
                    time.sleep(0.05)

                return client.get_task_raw("T-0001")

        raw = await asyncio.to_thread(_drive)
        assert raw.task == "T-0001"
        assert raw.attempt >= 1
        assert len(raw.lines) >= 2
        assert any(line.stream == "stdout" for line in raw.lines)
        assert raw_stream_path(proj, "T-0001", raw.attempt).is_file()

        res_cli = await asyncio.to_thread(
            runner.invoke, app, ["task", "raw", "T-0001", "--config-dir", str(cfg), "--json"]
        )
        assert res_cli.exit_code == 0, res_cli.output
        assert len(TaskRawResponse.model_validate_json(res_cli.output).lines) == len(raw.lines)

        res_human = await asyncio.to_thread(
            runner.invoke, app, ["task", "raw", "T-0001", "--config-dir", str(cfg)]
        )
        assert res_human.exit_code == 0, res_human.output
        assert "工单: T-0001" in res_human.output
        assert "[stdout]" in res_human.output
    finally:
        stop.set()
        await serving

    log_file = cfg / "logs" / "kernel.log"
    assert log_file.is_file()
    log_lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(log_lines) >= 1
    for line in log_lines:
        assert {"ts", "level", "module", "message"} <= json.loads(line).keys()
