import json
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli import doctor as cli_doctor
from orchestra.cli.doctor import (
    CommandOutput,
    DoctorReport,
    ResolvedCommand,
    format_doctor_report,
    run_doctor,
)
from orchestra.cli.main import app
from orchestra.client import KernelClient, KernelNotRunningError
from orchestra.drivers.base import QuotaReading, QuotaWindow
from orchestra.kernel import server as kernel_server
from orchestra.kernel.config import ConfigError, ConfigIssue, ensure_default_configs
from orchestra.kernel.store import StoreLockedError
from orchestra.project.init import init_project
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.common import Vendor

from support import TS

runner = CliRunner()


def _write_kernel_info(config_dir: Path, port: int = 45678) -> None:
    info = KernelInfo(port=port, pid=os.getpid(), project=str(config_dir), started_at=TS)
    (config_dir / "kernel.json").write_text(info.model_dump_json(), encoding="utf-8")


def _all_passing_runner(args: Sequence[str], _timeout: float) -> CommandOutput:
    cmd = args[0]
    if cmd == "git":
        return CommandOutput(returncode=0, stdout="git version 2.47.1.windows.1\n", stderr="")
    return CommandOutput(returncode=0, stdout=f"{cmd} 1.2.3\n", stderr="")


def _all_passing_quota(
    _vendor: Vendor, _cmd: ResolvedCommand | None, _timeout: float
) -> QuotaReading:
    return QuotaReading(
        windows=(
            QuotaWindow(name="five_hour", used_percent=12.5),
            QuotaWindow(name="weekly", used_percent=34.0),
        )
    )


def _patch_health_transport(monkeypatch: pytest.MonkeyPatch, handler: httpx.MockTransport) -> None:
    def _open(config_dir: Path) -> KernelClient:
        return KernelClient.for_health(config_dir, entry="cli", transport=handler)

    monkeypatch.setattr(cli_doctor, "open_health_client", _open)


def test_doctor_all_checks_pass(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    proj_dir = tmp_path / "proj"
    ensure_default_configs(cfg_dir)
    _write_kernel_info(cfg_dir)
    init_project(proj_dir)
    _patch_health_transport(
        monkeypatch,
        httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True, "seq": 7})),
    )

    report = run_doctor(
        config_dir=cfg_dir,
        project_dir=proj_dir,
        command_runner=_all_passing_runner,
        quota_prober=_all_passing_quota,
        python_version=(3, 12, 11),
    )
    by_name = {item.name: item for item in report.items}

    for name in (
        "claude CLI",
        "codex CLI",
        "agy CLI",
        "git",
        "Python",
        "全局配置",
        "内核状态",
        "项目初始化",
        "登录状态",
        "额度接口",
        "插件",
        "能力表",
    ):
        assert by_name[name].status == "pass", name

    assert "claude: five_hour=12.5%, weekly=34%" in by_name["额度接口"].detail
    assert "orchestra-worker" in by_name["插件"].detail

    lines = format_doctor_report(report)
    rendered = "\n".join(lines)
    assert "[通过]" in rendered
    assert "[未实现]" not in rendered
    assert "汇总: 通过 12 项, 失败 0 项" in rendered


def test_doctor_cli_failures_not_found_timeout_and_nonzero(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg_dir = tmp_path / "cfg"
    proj_dir = tmp_path / "proj"
    ensure_default_configs(cfg_dir)
    _write_kernel_info(cfg_dir)
    init_project(proj_dir)
    _patch_health_transport(
        monkeypatch,
        httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True, "seq": 1})),
    )

    def _failing_runner(args: Sequence[str], timeout: float) -> CommandOutput:
        cmd = args[0]
        if cmd == "claude":
            raise FileNotFoundError(cmd)
        if cmd == "codex":
            raise subprocess.TimeoutExpired(cmd=list(args), timeout=timeout)
        if cmd == "agy":
            return CommandOutput(returncode=2, stdout="", stderr="broken binary")
        return CommandOutput(returncode=0, stdout="git version 2.45.0\n", stderr="")

    report = run_doctor(
        config_dir=cfg_dir,
        project_dir=proj_dir,
        command_runner=_failing_runner,
        quota_prober=_all_passing_quota,
        python_version=(3, 12, 0),
    )
    by_name = {item.name: item for item in report.items}

    assert by_name["claude CLI"].status == "fail"
    assert "未找到命令" in by_name["claude CLI"].detail
    assert by_name["claude CLI"].suggestion

    assert by_name["codex CLI"].status == "fail"
    assert "超时" in by_name["codex CLI"].detail
    assert by_name["codex CLI"].suggestion

    assert by_name["agy CLI"].status == "fail"
    assert "broken binary" in by_name["agy CLI"].detail
    assert by_name["agy CLI"].suggestion


def test_doctor_git_version_too_low_and_unparseable(tmp_path: Path) -> None:
    def _old_git(args: Sequence[str], _timeout: float) -> CommandOutput:
        if args[0] == "git":
            return CommandOutput(returncode=0, stdout="git version 2.39.5\n", stderr="")
        return CommandOutput(returncode=0, stdout="1.0.0\n", stderr="")

    report_old = run_doctor(
        config_dir=tmp_path / "missing_cfg",
        project_dir=tmp_path / "missing_proj",
        command_runner=_old_git,
        quota_prober=_all_passing_quota,
        python_version=(3, 11, 9),
    )
    by_name_old = {item.name: item for item in report_old.items}
    assert by_name_old["git"].status == "fail"
    assert "2.40" in by_name_old["git"].detail
    assert "升级" in by_name_old["git"].suggestion
    assert by_name_old["Python"].status == "fail"
    assert "3.11.9" in by_name_old["Python"].detail
    assert by_name_old["全局配置"].status == "fail"
    assert by_name_old["内核状态"].status == "fail"
    assert "未找到 kernel.json" in by_name_old["内核状态"].detail
    assert by_name_old["项目初始化"].status == "fail"

    def _weird_git(args: Sequence[str], _timeout: float) -> CommandOutput:
        if args[0] == "git":
            return CommandOutput(returncode=0, stdout="git unknown\n", stderr="")
        return CommandOutput(returncode=0, stdout="1.0.0\n", stderr="")

    report_weird = run_doctor(
        config_dir=tmp_path / "missing_cfg",
        project_dir=tmp_path / "missing_proj",
        command_runner=_weird_git,
        quota_prober=_all_passing_quota,
        python_version=(3, 12, 1),
    )
    by_name_weird = {item.name: item for item in report_weird.items}
    assert by_name_weird["git"].status == "fail"
    assert "无法解析" in by_name_weird["git"].detail


def test_doctor_kernel_json_present_but_unreachable_or_unhealthy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    _write_kernel_info(cfg_dir)

    def _connect_error(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    _patch_health_transport(monkeypatch, httpx.MockTransport(_connect_error))
    report_down = run_doctor(
        config_dir=cfg_dir,
        project_dir=tmp_path,
        command_runner=_all_passing_runner,
        quota_prober=_all_passing_quota,
        python_version=(3, 12, 0),
    )
    kernel_item = next(i for i in report_down.items if i.name == "内核状态")
    assert kernel_item.status == "fail"
    assert "未响应" in kernel_item.detail

    _patch_health_transport(
        monkeypatch,
        httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": False, "seq": 0})),
    )
    report_bad = run_doctor(
        config_dir=cfg_dir,
        project_dir=tmp_path,
        command_runner=_all_passing_runner,
        quota_prober=_all_passing_quota,
        python_version=(3, 12, 0),
    )
    kernel_item_bad = next(i for i in report_bad.items if i.name == "内核状态")
    assert kernel_item_bad.status == "fail"
    assert "ok=false" in kernel_item_bad.detail


def test_doctor_cli_json_and_human_output(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    proj_dir = tmp_path / "proj"
    ensure_default_configs(cfg_dir)
    _write_kernel_info(cfg_dir)
    init_project(proj_dir)

    monkeypatch.setattr(cli_doctor, "default_run_command", _all_passing_runner)
    monkeypatch.setattr(cli_doctor, "default_probe_quota", _all_passing_quota)
    _patch_health_transport(
        monkeypatch,
        httpx.MockTransport(lambda _r: httpx.Response(200, json={"ok": True, "seq": 3})),
    )

    res_json = runner.invoke(
        app,
        ["doctor", "--config-dir", str(cfg_dir), "--project", str(proj_dir), "--json"],
    )
    assert res_json.exit_code == 0
    parsed = DoctorReport.model_validate_json(res_json.output)
    raw = json.loads(res_json.output)
    assert len(parsed.items) == 12
    for entry in raw["items"]:
        assert {"name", "status", "detail", "suggestion"} <= entry.keys()

    res_human = runner.invoke(
        app,
        ["doctor", "--config-dir", str(cfg_dir), "--project", str(proj_dir)],
    )
    assert res_human.exit_code == 0
    assert "[通过]" in res_human.output
    assert "[未实现]" not in res_human.output
    assert "汇总:" in res_human.output


def test_client_for_health_errors(tmp_path: Path) -> None:
    with pytest.raises(KernelNotRunningError, match="未找到内核运行信息"):
        KernelClient.for_health(tmp_path)

    (tmp_path / "kernel.json").write_text("{bad json", encoding="utf-8")
    with pytest.raises(KernelNotRunningError, match="无法读取或解析"):
        KernelClient.for_health(tmp_path)


def test_cli_serve_fake_drivers_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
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
    res = runner.invoke(
        app,
        ["serve", str(proj), "--config-dir", str(cfg), "--port", "51234", "--fake-drivers"],
    )
    assert res.exit_code == 0
    assert captured == {
        "project": proj.resolve(),
        "config_dir": cfg.resolve(),
        "port": 51234,
        "fake_drivers": True,
    }


def test_cli_serve_handles_store_locked_and_config_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def _locked_serve(
        project: Path,
        *,
        config_dir: Path,
        port: int = 0,
        fake_drivers: bool = False,
        notify_sender: object = None,
    ) -> None:
        del project, config_dir, port
        raise StoreLockedError("lock held")

    monkeypatch.setattr(kernel_server, "serve", _locked_serve)
    res_locked = runner.invoke(app, ["serve", str(tmp_path), "--config-dir", str(tmp_path)])
    assert res_locked.exit_code != 0
    assert "已有另一个 Orchestra 内核正在运行" in res_locked.output
    assert "建议:" in res_locked.output
    assert "Traceback" not in res_locked.output

    def _bad_cfg_serve(
        project: Path,
        *,
        config_dir: Path,
        port: int = 0,
        fake_drivers: bool = False,
        notify_sender: object = None,
    ) -> None:
        del project, config_dir, port
        raise ConfigError(
            [
                ConfigIssue(
                    file="config.yaml",
                    path="vendors.codex.deny",
                    reason="命中禁用模型",
                    suggestion="移除 *astra* 之外的违规模型",
                )
            ]
        )

    monkeypatch.setattr(kernel_server, "serve", _bad_cfg_serve)
    res_cfg = runner.invoke(app, ["serve", str(tmp_path), "--config-dir", str(tmp_path)])
    assert res_cfg.exit_code != 0
    assert "配置校验失败" in res_cfg.output
    assert "config.yaml" in res_cfg.output
    assert "建议:" in res_cfg.output
    assert "Traceback" not in res_cfg.output
