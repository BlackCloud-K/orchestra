import json
import os
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli import common as cli_common
from orchestra.cli.main import app
from orchestra.client import KernelClient
from orchestra.kernel import server as kernel_server
from orchestra.kernel.ids import encode_ulid
from orchestra.schemas.api import (
    ApiError,
    ApprovalSummary,
    KernelInfo,
    MissionSummary,
    Receipt,
    StatusView,
    TaskDetail,
    TaskSummary,
)
from orchestra.schemas.checks import CheckResult, ChecksReport
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.report import Confidence, SelfCheck, WorkerReport
from orchestra.schemas.spec import TaskKind

from support import TOKEN, TS, mission_spec, task_spec

runner = CliRunner()


def _receipt(seq: int, event_type: EventType) -> Receipt:
    return Receipt(seq=seq, id=encode_ulid(1700000000000 + seq), type=event_type)


def _setup_config_dir(config_dir: Path) -> None:
    info = KernelInfo(port=45678, pid=os.getpid(), project=str(config_dir), started_at=TS)
    (config_dir / "kernel.json").write_text(info.model_dump_json(), encoding="utf-8")
    (config_dir / "token").write_text(TOKEN, encoding="utf-8")


def _patch_transport(monkeypatch: pytest.MonkeyPatch, handler: httpx.MockTransport) -> None:
    def _open(config_dir: Path | None) -> KernelClient:
        return KernelClient.from_config_dir(config_dir, entry="cli", transport=handler)

    monkeypatch.setattr(cli_common, "open_client", _open)


def test_cli_kernel_not_running_missing_kernel_json(tmp_path: Path) -> None:
    res = runner.invoke(app, ["status", "--config-dir", str(tmp_path)])
    assert res.exit_code != 0
    assert "orchestra serve" in res.output
    assert "Traceback" not in res.output

    res_json = runner.invoke(app, ["status", "--config-dir", str(tmp_path), "--json"])
    assert res_json.exit_code != 0
    data = json.loads(res_json.output)
    assert data["code"] == "kernel_not_running"


def test_cli_kernel_not_running_connect_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_config_dir(tmp_path)

    def _fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    _patch_transport(monkeypatch, httpx.MockTransport(_fail))
    res = runner.invoke(app, ["status", "--config-dir", str(tmp_path)])
    assert res.exit_code != 0
    assert "orchestra serve" in res.output
    assert "Traceback" not in res.output
    assert TOKEN not in res.output


def test_cli_api_error_human_and_json_never_leaks_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_config_dir(tmp_path)
    err = ApiError(
        code="not_found", reason="工单 T-9999 不存在", hint="请先用 status 查看工单列表."
    )
    _patch_transport(
        monkeypatch,
        httpx.MockTransport(lambda _r: httpx.Response(404, content=err.model_dump_json())),
    )

    res_human = runner.invoke(app, ["task", "get", "T-9999", "--config-dir", str(tmp_path)])
    assert res_human.exit_code != 0
    assert "T-9999" in res_human.output
    assert "status" in res_human.output
    assert TOKEN not in res_human.output

    res_json = runner.invoke(
        app, ["task", "get", "T-9999", "--config-dir", str(tmp_path), "--json"]
    )
    assert res_json.exit_code != 0
    assert ApiError.model_validate_json(res_json.output) == err
    assert TOKEN not in res_json.output


def test_cli_serve_passes_arguments(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, object] = {}

    def _fake_serve(
        project: Path,
        *,
        config_dir: Path,
        port: int = 0,
        fake_drivers: bool = False,
        notify_sender: object = None,
    ) -> None:
        captured["project"] = project
        captured["config_dir"] = config_dir
        captured["port"] = port
        captured["fake_drivers"] = fake_drivers

    monkeypatch.setattr(kernel_server, "serve", _fake_serve)
    proj = tmp_path / "proj"
    cfg = tmp_path / "cfg"
    res = runner.invoke(app, ["serve", str(proj), "--config-dir", str(cfg), "--port", "51234"])
    assert res.exit_code == 0
    assert captured == {
        "project": proj.resolve(),
        "config_dir": cfg.resolve(),
        "port": 51234,
        "fake_drivers": False,
    }
    assert (cfg / "config.yaml").is_file() and (cfg / "routing.yaml").is_file()
    assert "已写入默认配置" in res.output


def test_cli_serve_keeps_existing_configs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def _fake_serve(
        project: Path,
        *,
        config_dir: Path,
        port: int = 0,
        fake_drivers: bool = False,
        notify_sender: object = None,
    ) -> None:
        return None

    monkeypatch.setattr(kernel_server, "serve", _fake_serve)
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / "config.yaml").write_text("custom: true\n", encoding="utf-8")
    res = runner.invoke(app, ["serve", str(tmp_path), "--config-dir", str(cfg)])
    assert res.exit_code == 0
    assert (cfg / "config.yaml").read_text(encoding="utf-8") == "custom: true\n"
    assert (cfg / "routing.yaml").is_file()


def test_cli_status_human_and_json(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _setup_config_dir(tmp_path)
    view = StatusView(
        seq=12,
        active_missions=("M-0001",),
        missions=(
            MissionSummary(
                id="M-0001",
                title="Improve accuracy",
                status="active",
                mode="explore",
                seat_holder="claude-code s1",
                task_counts={"running": 1},
            ),
        ),
        tasks=(
            TaskSummary(
                id="T-0001",
                mission="M-0001",
                branch="B-01",
                title="Run ablation",
                kind=TaskKind.EXPERIMENT,
                status="running",
                vendor=Vendor.CODEX,
                model="sol",
                rework=True,
            ),
        ),
        pending_approvals=(
            ApprovalSummary(
                id="A-0001",
                mission="M-0001",
                kind="budget",
                question="Increase cap?",
                task="T-0001",
            ),
        ),
    )
    _patch_transport(
        monkeypatch,
        httpx.MockTransport(lambda _r: httpx.Response(200, content=view.model_dump_json())),
    )

    res_human = runner.invoke(app, ["status", "--mission", "M-0001", "--config-dir", str(tmp_path)])
    assert res_human.exit_code == 0
    assert "M-0001" in res_human.output
    assert "T-0001" in res_human.output
    assert "返工" in res_human.output
    assert "A-0001" in res_human.output
    assert TOKEN not in res_human.output

    res_json = runner.invoke(app, ["status", "--config-dir", str(tmp_path), "--json"])
    assert res_json.exit_code == 0
    assert StatusView.model_validate_json(res_json.output) == view


def test_cli_mission_create_and_lifecycle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _setup_config_dir(tmp_path)
    m_spec = mission_spec("M-0001")
    mission_file = tmp_path / "mission.yaml"
    mission_file.write_text(
        json.dumps(m_spec.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8"
    )

    calls: list[tuple[str, str]] = []

    routes: dict[str, httpx.Response] = {
        "/api/v1/missions": httpx.Response(
            201, content=_receipt(1, EventType.MISSION_CREATED).model_dump_json()
        ),
        "/api/v1/missions/M-0001/branches": httpx.Response(
            201, content=_receipt(2, EventType.BRANCH_CREATED).model_dump_json()
        ),
        "/api/v1/missions/M-0001:activate": httpx.Response(
            200, content=_receipt(3, EventType.MISSION_ACTIVATED).model_dump_json()
        ),
        "/api/v1/missions/M-0001:complete": httpx.Response(
            200, content=_receipt(5, EventType.MISSION_COMPLETED).model_dump_json()
        ),
        "/api/v1/missions/M-0001:reopen": httpx.Response(
            200, content=_receipt(6, EventType.MISSION_REOPENED).model_dump_json()
        ),
    }

    def _handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return routes.get(request.url.path, httpx.Response(404))

    _patch_transport(monkeypatch, httpx.MockTransport(_handler))

    res_create = runner.invoke(
        app, ["mission", "create", str(mission_file), "--config-dir", str(tmp_path)]
    )
    assert res_create.exit_code == 0
    assert "M-0001" in res_create.output
    assert "B-01" in res_create.output
    assert calls[:2] == [("POST", "/api/v1/missions"), ("POST", "/api/v1/missions/M-0001/branches")]

    res_create_json = runner.invoke(
        app,
        [
            "mission",
            "create",
            str(mission_file),
            "--branch",
            "B-02",
            "--config-dir",
            str(tmp_path),
            "--json",
        ],
    )
    assert res_create_json.exit_code == 0
    payload = json.loads(res_create_json.output)
    assert payload["mission"]["seq"] == 1
    assert payload["branch"]["seq"] == 2

    for args, expected_seq in [
        (["mission", "activate", "M-0001", "--config-dir", str(tmp_path)], 3),
        (["mission", "complete", "M-0001", "--config-dir", str(tmp_path)], 5),
        (["mission", "reopen", "M-0001", "--config-dir", str(tmp_path)], 6),
    ]:
        res = runner.invoke(app, args)
        assert res.exit_code == 0
        assert f"seq={expected_seq}" in res.output

        res_j = runner.invoke(app, [*args, "--json"])
        assert res_j.exit_code == 0
        assert json.loads(res_j.output)["seq"] == expected_seq


def test_cli_mission_create_reports_partial_success_when_branch_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _setup_config_dir(tmp_path)
    m_spec = mission_spec("M-0001")
    mission_file = tmp_path / "mission.yaml"
    mission_file.write_text(
        json.dumps(m_spec.model_dump(mode="json"), ensure_ascii=False), encoding="utf-8"
    )
    err = ApiError(code="duplicate", reason="分支 B-01 已存在", hint="请指定其他分支编号.")

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/missions":
            return httpx.Response(
                201, content=_receipt(1, EventType.MISSION_CREATED).model_dump_json()
            )
        return httpx.Response(409, content=err.model_dump_json())

    _patch_transport(monkeypatch, httpx.MockTransport(_handler))

    res = runner.invoke(
        app, ["mission", "create", str(mission_file), "--config-dir", str(tmp_path)]
    )
    assert res.exit_code != 0
    assert "M-0001 已创建" in res.output
    assert "分支 B-01 已存在" in res.output

    res_j = runner.invoke(
        app, ["mission", "create", str(mission_file), "--config-dir", str(tmp_path), "--json"]
    )
    assert res_j.exit_code != 0
    data = json.loads(res_j.output)
    assert data["mission_created"] is True
    assert data["branch_created"] is False
    assert data["error"]["code"] == "duplicate"


def test_cli_task_dispatch_get_cancel(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _setup_config_dir(tmp_path)
    t_spec = task_spec("T-0001")
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(t_spec.model_dump_json(), encoding="utf-8")

    detail = TaskDetail(
        summary=TaskSummary(
            id="T-0001",
            mission="M-0001",
            branch="B-01",
            title=t_spec.title,
            kind=t_spec.kind,
            status="verified",
            vendor=Vendor.CODEX,
            model="sol",
        ),
        spec=t_spec,
        report=WorkerReport(
            task="T-0001",
            summary="Implemented cleanly.",
            self_check=SelfCheck(passed=True),
            confidence=Confidence.HIGH,
        ),
        checks=ChecksReport(
            task="T-0001",
            results=(CheckResult(name="pytest", passed=True, exit_code=0, duration_ms=120),),
        ),
        questions=("Need docs update?",),
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/tasks":
            return httpx.Response(
                201,
                json={
                    **_receipt(10, EventType.TASK_SUBMITTED).model_dump(mode="json"),
                    "task": "T-0001",
                    "status": "ready",
                },
            )
        if request.url.path == "/api/v1/tasks/T-0001":
            return httpx.Response(200, content=detail.model_dump_json())
        if request.url.path == "/api/v1/tasks/T-0001:cancel":
            return httpx.Response(
                200, content=_receipt(11, EventType.TASK_CANCELLED).model_dump_json()
            )
        return httpx.Response(404)

    _patch_transport(monkeypatch, httpx.MockTransport(_handler))

    res_dispatch = runner.invoke(
        app, ["task", "dispatch", str(spec_file), "--config-dir", str(tmp_path)]
    )
    assert res_dispatch.exit_code == 0
    assert "seq=10" in res_dispatch.output

    res_dispatch_j = runner.invoke(
        app, ["task", "dispatch", str(spec_file), "--config-dir", str(tmp_path), "--json"]
    )
    assert res_dispatch_j.exit_code == 0
    assert json.loads(res_dispatch_j.output)["seq"] == 10

    res_get = runner.invoke(app, ["task", "get", "T-0001", "--config-dir", str(tmp_path)])
    assert res_get.exit_code == 0
    assert "Implemented cleanly." in res_get.output
    assert "1/1 通过" in res_get.output
    assert "Need docs update?" in res_get.output

    res_get_j = runner.invoke(
        app, ["task", "get", "T-0001", "--config-dir", str(tmp_path), "--json"]
    )
    assert res_get_j.exit_code == 0
    assert TaskDetail.model_validate_json(res_get_j.output) == detail

    res_cancel = runner.invoke(
        app, ["task", "cancel", "T-0001", "--reason", "superseded", "--config-dir", str(tmp_path)]
    )
    assert res_cancel.exit_code == 0
    assert "seq=11" in res_cancel.output


def test_cli_task_dispatch_accepts_a_utf8_bom(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Windows PowerShell 5.1 ``Set-Content -Encoding utf8`` writes a byte-order mark."""
    _setup_config_dir(tmp_path)
    spec_file = tmp_path / "spec.json"
    spec_file.write_text(task_spec("T-0001").model_dump_json(), encoding="utf-8-sig")

    def _handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            201,
            json={
                **_receipt(10, EventType.TASK_SUBMITTED).model_dump(mode="json"),
                "task": "T-0001",
                "status": "ready",
            },
        )

    _patch_transport(monkeypatch, httpx.MockTransport(_handler))
    res = runner.invoke(app, ["task", "dispatch", str(spec_file), "--config-dir", str(tmp_path)])
    assert res.exit_code == 0, res.output
    assert "seq=10" in res.output
