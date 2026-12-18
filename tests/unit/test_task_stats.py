"""T-058 (RTE-06): per-task statistics, their CSV export, the route and the CLI."""

import csv
import io
import json
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli import common as cli_common
from orchestra.cli.main import app
from orchestra.client import KernelClient
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.stats import CSV_COLUMNS, stats_csv, task_stats
from orchestra.schemas.api import KernelInfo, TaskStatRow
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import (
    RetryBy,
    TaskAccepted,
    TaskChecksCompleted,
    TaskCostAttributed,
    TaskDispatched,
    TaskFailed,
    TaskReady,
    TaskReported,
    TaskStarted,
)
from orchestra.schemas.spec import TaskKind

from support import KERNEL, TOKEN, TS, Run, checks, mission_spec, plain, report, task_spec

PORT = 51235
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
runner = CliRunner()


def _checks(run: Run, task: str, *, passed: bool) -> None:
    run.do(
        TaskChecksCompleted(checks=checks(task, run.state.tasks[task].spec, passed=passed)),
        actor=KERNEL,
    )


def _run_once(run: Run, task: str, *, passed: bool) -> None:
    run.do(
        TaskDispatched(task=task, vendor=Vendor.CLAUDE, model="sonnet", reason="r"), actor=KERNEL
    )
    run.do(TaskAccepted(task=task, session="h"), actor=KERNEL)
    run.do(TaskStarted(task=task, session="c"), actor=KERNEL)
    run.do(TaskReported(report=report(task)), actor=KERNEL)
    _checks(run, task, passed=passed)


def test_first_verified_is_true_when_the_first_checks_pass() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.drive("T-0001", TaskStatus.READY)
    assert run.state.tasks["T-0001"].first_verified is None
    _run_once(run, "T-0001", passed=True)
    assert run.state.tasks["T-0001"].first_verified is True


def test_first_verified_stays_false_when_a_later_attempt_passes() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.drive("T-0001", TaskStatus.READY)
    _run_once(run, "T-0001", passed=False)
    assert run.state.tasks["T-0001"].first_verified is False
    run.do(TaskFailed(task="T-0001", reason="checks failed"), actor=KERNEL)
    run.do(TaskReady(task="T-0001", retry=RetryBy.USER), actor=KERNEL)
    _run_once(run, "T-0001", passed=True)
    assert run.state.tasks["T-0001"].first_verified is False


def test_first_verified_is_none_when_never_verified() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    (row,) = task_stats(run.state)
    assert row.first_verified is None


def test_no_tasks_gives_no_rows_and_a_header_only_csv() -> None:
    run = Run()
    run.mission()
    assert task_stats(run.state) == ()
    assert stats_csv(()) == ",".join(CSV_COLUMNS) + "\n"


def test_every_field_of_a_row() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001", kind=TaskKind.IMPLEMENT))
    run.drive("T-0001", TaskStatus.READY)
    run.do(
        TaskDispatched(task="T-0001", vendor=Vendor.CODEX, model="sol", reason="r"), actor=KERNEL
    )
    run.do(
        TaskCostAttributed(
            task="T-0001",
            vendor=Vendor.CODEX,
            input_tokens=1,
            cached_tokens=0,
            output_tokens=1,
            quota_pct=1.5,
        ),
        actor=KERNEL,
    )
    before = run.state
    (row,) = task_stats(before)
    assert row.task == "T-0001" and row.mission == "M-0001"
    assert row.kind == "implement" and row.vendor is Vendor.CODEX and row.model == "sol"
    assert row.effort == before.tasks["T-0001"].effort
    assert row.first_verified is None and row.review_rounds == 0
    assert row.quota_pct == 1.5 and row.state == "dispatched"
    assert task_stats(before) == (row,) and run.state is before  # read-only


def test_the_mission_filter_and_the_csv_cells() -> None:
    run = Run()
    run.mission()
    run.mission("M-0002")
    run.submit(task_spec("T-0001"))
    run.submit(task_spec("T-0002", mission="M-0002"))
    assert [r.task for r in task_stats(run.state, mission="M-0002")] == ["T-0002"]
    rows = task_stats(run.state)
    parsed = list(csv.reader(io.StringIO(stats_csv(rows))))
    assert tuple(parsed[0]) == CSV_COLUMNS
    assert parsed[1][0] == "T-0001" and parsed[1][CSV_COLUMNS.index("first_verified")] == ""
    assert parsed[1][CSV_COLUMNS.index("state")] == "submitted"


def test_csv_writes_booleans_in_lower_case() -> None:
    row = TaskStatRow(
        task="T-0001",
        mission="M-0001",
        kind="implement",
        state="verified",
        first_verified=True,
        vendor=Vendor.CLAUDE,
    )
    (_, data) = list(csv.reader(io.StringIO(stats_csv((row,)))))
    assert data[CSV_COLUMNS.index("first_verified")] == "true"
    assert data[CSV_COLUMNS.index("vendor")] == "claude"


# ---------------------------------------------------------------------------- HTTP and CLI


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    api = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=api, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


def _dump(model: Any) -> Any:
    return model.model_dump(mode="json")


async def test_route_returns_json_by_default_and_csv_on_request(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    empty = await client.get("/stats/tasks")
    assert empty.status_code == 200 and empty.json() == []
    await client.post("/missions", json=_dump(mission_spec("M-0001")))
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001:activate")
    await client.post("/tasks", json=_dump(task_spec("T-0001")))
    seq = kernel.state.seq

    rows = (await client.get("/stats/tasks")).json()
    assert [r["task"] for r in rows] == ["T-0001"] and set(rows[0]) == set(CSV_COLUMNS)
    as_csv = await client.get("/stats/tasks", params={"format": "csv"})
    assert as_csv.headers["content-type"].startswith("text/csv")
    assert as_csv.text.splitlines()[0] == ",".join(CSV_COLUMNS)
    assert (await client.get("/stats/tasks", params={"mission": "M-0001"})).json() == rows
    assert (await client.get("/stats/tasks", params={"mission": "M-0002"})).status_code == 404
    assert (await client.get("/stats/tasks", params={"format": "xml"})).status_code == 422
    assert kernel.state.seq == seq  # no event was written


def _cli_transport(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seen: list[str]) -> None:
    info = KernelInfo(port=45678, pid=os.getpid(), project=str(tmp_path), started_at=TS)
    (tmp_path / "kernel.json").write_text(info.model_dump_json(), encoding="utf-8")
    (tmp_path / "token").write_text(TOKEN, encoding="utf-8")
    row = TaskStatRow(task="T-0001", mission="M-0001", kind="implement", state="verified")

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.query.decode("utf-8"))
        if request.url.params.get("format") == "csv":
            return httpx.Response(200, content=stats_csv((row,)).encode("utf-8"))
        return httpx.Response(200, content=json.dumps([_dump(row)]).encode("utf-8"))

    def _open(config_dir: Path | None, *, project: Path | None = None) -> KernelClient:
        return KernelClient.from_config_dir(
            config_dir, entry="cli", transport=httpx.MockTransport(handler)
        )

    monkeypatch.setattr(cli_common, "open_client", _open)


def test_cli_stats_tasks_json_and_csv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    seen: list[str] = []
    _cli_transport(monkeypatch, tmp_path, seen)
    res = runner.invoke(app, ["stats", "tasks", "--config-dir", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)[0]["task"] == "T-0001"
    res = runner.invoke(
        app,
        ["stats", "tasks", "--format", "csv", "--mission", "M-0001", "--config-dir", str(tmp_path)],
    )
    assert res.exit_code == 0, res.output
    assert res.output.splitlines()[0] == ",".join(CSV_COLUMNS)
    assert "format=csv" in seen[-1] and "mission=M-0001" in seen[-1]
    bad = runner.invoke(app, ["stats", "tasks", "--format", "xml"])
    assert bad.exit_code != 0


def test_cli_stats_help_names_the_options() -> None:
    res = runner.invoke(app, ["stats", "tasks", "--help"])
    text = plain(res.output)
    assert res.exit_code == 0 and "--format" in text and "--mission" in text
