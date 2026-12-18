"""Environment diagnostics for ``orchestra doctor`` (OBS-01, NFR-20)."""

import asyncio
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Literal

from pydantic import ValidationError

from orchestra.client import KernelApiError, KernelClient, KernelNotRunningError
from orchestra.drivers.agy.driver import AgyDriver
from orchestra.drivers.agy.errors import AgyNotFoundError
from orchestra.drivers.agy.launch import AgyCommand, locate_agy
from orchestra.drivers.base import Capabilities, QuotaReading
from orchestra.drivers.caps import capabilities_for
from orchestra.drivers.claude.driver import ClaudeDriver
from orchestra.drivers.claude.errors import ClaudeNotFoundError
from orchestra.drivers.claude.launch import ClaudeCommand, locate_claude
from orchestra.drivers.codex.driver import CodexDriver
from orchestra.drivers.codex.errors import CodexNotFoundError
from orchestra.drivers.codex.launch import CodexCommand, locate_codex
from orchestra.drivers.process import NO_WINDOW
from orchestra.kernel.config import ConfigError, LoadedConfigs, default_config_dir, load_configs
from orchestra.kernel.effects.skills import skill_text
from orchestra.schemas.common import FrozenModel, Vendor

COMMAND_TIMEOUT_SECONDS = 10.0
QUOTA_TIMEOUT_SECONDS = 15.0
MIN_GIT_VERSION = (2, 40)
MIN_PYTHON_VERSION = (3, 12)

_VERSION_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")

DoctorStatus = Literal["pass", "fail", "skipped", "not_implemented"]

_STATUS_LABELS: dict[DoctorStatus, str] = {
    "pass": "通过",
    "fail": "失败",
    "skipped": "跳过",
    "not_implemented": "未实现",
}


class CommandOutput(FrozenModel):
    """Captured output of a short-lived diagnostic command."""

    returncode: int
    stdout: str
    stderr: str


CommandRunner = Callable[[Sequence[str], float], CommandOutput]
ResolvedCommand = ClaudeCommand | CodexCommand | AgyCommand
QuotaProber = Callable[[Vendor, ResolvedCommand | None, float], QuotaReading]


class DoctorItem(FrozenModel):
    """One diagnostic item produced by ``orchestra doctor``."""

    name: str
    status: DoctorStatus
    detail: str
    suggestion: str = ""
    capabilities: dict[str, Capabilities] | None = None


class DoctorReport(FrozenModel):
    """Full diagnostic report of ``orchestra doctor``."""

    items: tuple[DoctorItem, ...]


def default_run_command(args: Sequence[str], timeout: float) -> CommandOutput:
    """Run ``args`` with ``timeout`` seconds without shell invocation."""
    candidate = Path(args[0])
    executable = str(candidate) if candidate.is_file() else shutil.which(args[0])
    if executable is None:
        raise FileNotFoundError(args[0])
    proc = subprocess.run(  # noqa: S603 - resolved executable with fixed args, no shell
        [executable, *args[1:]],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        creationflags=NO_WINDOW,
    )
    return CommandOutput(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)


def default_probe_quota(
    vendor: Vendor,
    command: ResolvedCommand | None,
    timeout_seconds: float,
) -> QuotaReading:
    """Read quota for ``vendor`` without calling a model or reading credential files."""

    async def _probe() -> QuotaReading:
        if vendor is Vendor.CLAUDE:
            cmd = command if isinstance(command, ClaudeCommand) else locate_claude()
            driver = ClaudeDriver(
                command=cmd,
                quota_timeout=timeout_seconds,
                request_timeout=timeout_seconds,
            )
            try:
                return await asyncio.wait_for(driver.read_quota(), timeout=timeout_seconds)
            finally:
                await driver.aclose()
        if vendor is Vendor.CODEX:
            cmd = command if isinstance(command, CodexCommand) else locate_codex()
            codex_driver = CodexDriver(
                command=cmd,
                request_timeout=timeout_seconds,
                startup_timeout=timeout_seconds,
            )
            try:
                return await asyncio.wait_for(codex_driver.read_quota(), timeout=timeout_seconds)
            finally:
                await codex_driver.aclose()
        cmd = command if isinstance(command, AgyCommand) else locate_agy()
        agy_driver = AgyDriver(
            gemini_root=Path(tempfile.gettempdir()) / "orchestra-doctor-agy",
            command=cmd,
            quota_timeout=timeout_seconds,
        )
        try:
            return await asyncio.wait_for(agy_driver.read_quota(), timeout=timeout_seconds)
        finally:
            await agy_driver.aclose()

    return asyncio.run(_probe())


def open_health_client(config_dir: Path) -> KernelClient:
    """Open an unauthenticated :class:`KernelClient` for ``/health`` (overrideable in tests)."""
    return KernelClient.for_health(config_dir, entry="cli", timeout=COMMAND_TIMEOUT_SECONDS)


def run_doctor(
    *,
    config_dir: Path | None = None,
    project_dir: Path | None = None,
    command_runner: CommandRunner | None = None,
    quota_prober: QuotaProber | None = None,
    python_version: tuple[int, int, int] | None = None,
    timeout_seconds: float = COMMAND_TIMEOUT_SECONDS,
    quota_timeout_seconds: float = QUOTA_TIMEOUT_SECONDS,
    local_app_data: Path | None = None,
) -> DoctorReport:
    """Run all read-only environment checks and return a :class:`DoctorReport`."""
    resolved_config_dir = (config_dir if config_dir is not None else default_config_dir()).resolve()
    resolved_project_dir = (project_dir if project_dir is not None else Path.cwd()).resolve()
    py_ver = python_version if python_version is not None else sys.version_info[:3]
    runner = command_runner if command_runner is not None else default_run_command
    prober = quota_prober if quota_prober is not None else default_probe_quota
    use_locator = command_runner is None

    configs, config_item = _check_config(resolved_config_dir)
    cli_items: list[DoctorItem] = []
    resolved_commands: dict[Vendor, ResolvedCommand | None] = {}
    available_vendors: dict[Vendor, bool] = {}

    vendor_specs: tuple[tuple[Vendor, str, str, str], ...] = (
        (
            Vendor.CLAUDE,
            "claude CLI",
            "claude",
            "请安装 Claude Code CLI 并确保 `claude` 在 PATH 中.",
        ),
        (
            Vendor.CODEX,
            "codex CLI",
            "codex",
            "请安装 Codex CLI / Codex Desktop, 或在 config.yaml 的 `vendors.codex.command` "
            "中指定路径.",
        ),
        (
            Vendor.AGY,
            "agy CLI",
            "agy",
            "请安装 Antigravity CLI 并确保 `agy` 在 PATH 中.",
        ),
    )

    for vendor, item_name, fallback_cmd, install_hint in vendor_specs:
        configured = configs.global_config.vendors[vendor].command if configs is not None else None
        resolved_cmd, probe_cmd, locate_err = _resolve_vendor_command(
            vendor,
            fallback_cmd=fallback_cmd,
            configured=configured,
            use_locator=use_locator,
            local_app_data=local_app_data,
        )
        resolved_commands[vendor] = resolved_cmd
        if locate_err is not None:
            cli_items.append(
                DoctorItem(
                    name=item_name,
                    status="fail",
                    detail=locate_err,
                    suggestion=install_hint,
                )
            )
            available_vendors[vendor] = False
            continue
        item = _check_cli(
            name=item_name,
            cmd=probe_cmd,
            install_hint=install_hint,
            command_runner=runner,
            timeout_seconds=timeout_seconds,
            resolved_path=resolved_cmd.argv[0] if resolved_cmd is not None else None,
        )
        cli_items.append(item)
        available_vendors[vendor] = item.status == "pass"

    login_item, quota_item = _check_login_and_quota(
        available_vendors=available_vendors,
        resolved_commands=resolved_commands,
        prober=prober,
        timeout_seconds=quota_timeout_seconds,
    )

    items: list[DoctorItem] = [
        *cli_items,
        _check_git(command_runner=runner, timeout_seconds=timeout_seconds),
        _check_python(py_ver),
        config_item,
        _check_kernel(resolved_config_dir),
        _check_project_init(resolved_project_dir),
        login_item,
        quota_item,
        _check_plugins(),
        _check_capabilities(),
    ]
    return DoctorReport(items=tuple(items))


def format_doctor_report(report: DoctorReport) -> list[str]:
    """Render ``report`` as human-readable Chinese lines."""
    lines: list[str] = []
    counts: dict[DoctorStatus, int] = {
        "pass": 0,
        "fail": 0,
        "skipped": 0,
        "not_implemented": 0,
    }
    for item in report.items:
        counts[item.status] += 1
        label = _STATUS_LABELS[item.status]
        lines.append(f"[{label}] {item.name}: {item.detail}")
        if item.suggestion:
            lines.append(f"  建议: {item.suggestion}")
    parts = [f"通过 {counts['pass']} 项", f"失败 {counts['fail']} 项"]
    if counts["skipped"] > 0:
        parts.append(f"跳过 {counts['skipped']} 项")
    if counts["not_implemented"] > 0:
        parts.append(f"未实现 {counts['not_implemented']} 项")
    lines.append("汇总: " + ", ".join(parts))
    return lines


def _check_capabilities() -> DoctorItem:
    table = {vendor.value: capabilities_for(vendor) for vendor in Vendor}
    parts = [
        f"{name}: 插话={_yn(c.steer)}, 可唤醒={_tri(c.wakeable)}, "
        f"hook={_yn(c.user_message_hook)}, 沙盒={c.sandbox or '无'}, 并发={c.concurrency}, "
        f"额度={c.quota_command}({c.quota_precision})"
        for name, c in table.items()
    ]
    return DoctorItem(
        name="能力表",
        status="pass",
        detail="; ".join(parts),
        suggestion="CLI 升级后请运行契约测试复核能力表.",
        capabilities=table,
    )


def _yn(value: bool) -> str:
    return "是" if value else "否"


def _tri(value: bool | None) -> str:
    return "未知" if value is None else _yn(value)


def _first_line(output: CommandOutput) -> str:
    text = output.stdout.strip() or output.stderr.strip()
    if not text:
        return ""
    return text.splitlines()[0].strip()


def _run_version_probe(
    *,
    name: str,
    cmd: str,
    install_hint: str,
    command_runner: CommandRunner,
    timeout_seconds: float,
) -> CommandOutput | DoctorItem:
    try:
        output = command_runner([cmd, "--version"], timeout_seconds)
    except FileNotFoundError:
        return DoctorItem(
            name=name,
            status="fail",
            detail=f"未找到命令 `{cmd}`",
            suggestion=install_hint,
        )
    except subprocess.TimeoutExpired:
        return DoctorItem(
            name=name,
            status="fail",
            detail=f"执行 `{cmd} --version` 超时 (>{timeout_seconds:g} 秒)",
            suggestion=f"请检查 `{cmd}` 是否卡住或存在环境阻塞后重试.",
        )
    except OSError as exc:
        return DoctorItem(
            name=name,
            status="fail",
            detail=f"执行 `{cmd} --version` 失败: {exc}",
            suggestion=install_hint,
        )

    if output.returncode != 0:
        detail = _first_line(output) or f"退出码 {output.returncode}"
        return DoctorItem(
            name=name,
            status="fail",
            detail=f"`{cmd} --version` 返回错误: {detail}",
            suggestion=install_hint,
        )
    return output


def _resolve_vendor_command(
    vendor: Vendor,
    *,
    fallback_cmd: str,
    configured: str | None,
    use_locator: bool,
    local_app_data: Path | None,
) -> tuple[ResolvedCommand | None, str, str | None]:
    if not use_locator and configured is None:
        return None, fallback_cmd, None
    try:
        cmd = _locate_vendor(vendor, configured=configured, local_app_data=local_app_data)
    except (ClaudeNotFoundError, CodexNotFoundError, AgyNotFoundError) as exc:
        return None, fallback_cmd, str(exc)
    if cmd is None:
        return None, configured or fallback_cmd, f"配置的 {vendor.value} 路径不存在: {configured}"
    return cmd, cmd.argv[0], None


def _locate_vendor(
    vendor: Vendor,
    *,
    configured: str | None,
    local_app_data: Path | None,
) -> ResolvedCommand | None:
    if vendor is Vendor.CODEX:
        return locate_codex(local_app_data=local_app_data, explicit_path=configured)
    if configured is not None:
        candidate = Path(configured)
        if not candidate.is_file():
            return None
        if vendor is Vendor.CLAUDE:
            return ClaudeCommand(argv=(str(candidate),))
        return AgyCommand(argv=(str(candidate),))
    if vendor is Vendor.CLAUDE:
        return locate_claude()
    return locate_agy(local_app_data=local_app_data)


def _check_cli(
    *,
    name: str,
    cmd: str,
    install_hint: str,
    command_runner: CommandRunner,
    timeout_seconds: float,
    resolved_path: str | None = None,
) -> DoctorItem:
    result = _run_version_probe(
        name=name,
        cmd=cmd,
        install_hint=install_hint,
        command_runner=command_runner,
        timeout_seconds=timeout_seconds,
    )
    if isinstance(result, DoctorItem):
        return result
    version_text = _first_line(result) or "已安装 (未输出版本号)"
    detail = f"{version_text} (路径: {resolved_path})" if resolved_path else version_text
    return DoctorItem(name=name, status="pass", detail=detail)


def _check_git(*, command_runner: CommandRunner, timeout_seconds: float) -> DoctorItem:
    result = _run_version_probe(
        name="git",
        cmd="git",
        install_hint="请安装 Git >= 2.40 并确保 `git` 在 PATH 中.",
        command_runner=command_runner,
        timeout_seconds=timeout_seconds,
    )
    if isinstance(result, DoctorItem):
        return result
    line = _first_line(result)
    match = _VERSION_RE.search(line)
    if match is None:
        return DoctorItem(
            name="git",
            status="fail",
            detail=f"无法解析 git 版本号: {line or '(空输出)'}",
            suggestion="请确认 `git --version` 输出正常, 并安装 Git >= 2.40.",
        )
    major, minor = int(match.group(1)), int(match.group(2))
    if (major, minor) < MIN_GIT_VERSION:
        return DoctorItem(
            name="git",
            status="fail",
            detail=f"当前版本 {line} 低于要求的 {MIN_GIT_VERSION[0]}.{MIN_GIT_VERSION[1]}",
            suggestion=f"请将 Git 升级至 {MIN_GIT_VERSION[0]}.{MIN_GIT_VERSION[1]} 或更高版本.",
        )
    return DoctorItem(name="git", status="pass", detail=line)


def _check_python(py_ver: tuple[int, int, int]) -> DoctorItem:
    major, minor, micro = py_ver
    ver_str = f"{major}.{minor}.{micro}"
    if (major, minor) < MIN_PYTHON_VERSION:
        return DoctorItem(
            name="Python",
            status="fail",
            detail=f"当前 Python 版本为 {ver_str}, 低于要求的 3.12",
            suggestion="请安装 Python 3.12 并使用 `uv sync` 同步环境.",
        )
    return DoctorItem(name="Python", status="pass", detail=f"Python {ver_str}")


def _check_config(config_dir: Path) -> tuple[LoadedConfigs | None, DoctorItem]:
    try:
        configs = load_configs(config_dir)
    except ConfigError as exc:
        issues_text = "; ".join(issue.format_line() for issue in exc.issues)
        return None, DoctorItem(
            name="全局配置",
            status="fail",
            detail=issues_text,
            suggestion=f"请修复配置文件后运行 `orchestra config check --dir {config_dir}` 复核.",
        )
    return configs, DoctorItem(
        name="全局配置", status="pass", detail=f"配置校验通过 ({config_dir})"
    )


def _check_kernel(config_dir: Path) -> DoctorItem:
    kernels_dir = config_dir / "kernels"
    has_per_project = kernels_dir.is_dir() and any(kernels_dir.glob("*.json"))
    legacy_file = config_dir / "kernel.json"
    if not has_per_project and not legacy_file.is_file():
        return DoctorItem(
            name="内核状态",
            status="fail",
            detail=f"未找到 kernel.json ({legacy_file}), 内核未运行",
            suggestion="如需启动内核, 请运行 `orchestra serve`.",
        )
    try:
        with open_health_client(config_dir) as client:
            health = client.health()
    except (KernelNotRunningError, KernelApiError, ValidationError, ValueError) as exc:
        reason = exc.reason if isinstance(exc, KernelNotRunningError) else str(exc)
        return DoctorItem(
            name="内核状态",
            status="fail",
            detail=f"存在 kernel.json 但内核未响应: {reason}",
            suggestion="内核可能已异常退出, 请检查进程状态或重启 `orchestra serve`.",
        )
    if not health.ok:
        return DoctorItem(
            name="内核状态",
            status="fail",
            detail=f"内核健康检查返回 ok=false (seq={health.seq})",
            suggestion="请检查内核日志并考虑重启 `orchestra serve`.",
        )
    return DoctorItem(name="内核状态", status="pass", detail=f"内核运行正常 (seq={health.seq})")


def _check_project_init(project_dir: Path) -> DoctorItem:
    orchestra_dir = project_dir / ".orchestra"
    if orchestra_dir.is_dir():
        return DoctorItem(name="项目初始化", status="pass", detail=f"已初始化 ({orchestra_dir})")
    return DoctorItem(
        name="项目初始化",
        status="fail",
        detail=f"当前目录尚未初始化 ({project_dir})",
        suggestion="请运行 `orchestra init` 初始化项目.",
    )


def _format_quota_reading(reading: QuotaReading) -> str:
    if not reading.windows:
        return "可读 (无窗口数据)"
    return ", ".join(f"{w.name}={w.used_percent:g}%" for w in reading.windows)


def _check_login_and_quota(
    *,
    available_vendors: dict[Vendor, bool],
    resolved_commands: dict[Vendor, ResolvedCommand | None],
    prober: QuotaProber,
    timeout_seconds: float,
) -> tuple[DoctorItem, DoctorItem]:
    login_parts: list[str] = []
    quota_parts: list[str] = []
    login_failures: list[str] = []
    quota_failures: list[str] = []

    for vendor in Vendor:
        if not available_vendors.get(vendor, False):
            login_parts.append(f"{vendor.value}: 未安装")
            quota_parts.append(f"{vendor.value}: 未安装")
            login_failures.append(vendor.value)
            quota_failures.append(vendor.value)
            continue
        try:
            reading = prober(vendor, resolved_commands.get(vendor), timeout_seconds)
        except TimeoutError:
            login_parts.append(f"{vendor.value}: 检查超时")
            quota_parts.append(f"{vendor.value}: 超时 (>{timeout_seconds:g}s)")
            login_failures.append(vendor.value)
            quota_failures.append(vendor.value)
        except Exception as exc:  # noqa: BLE001 - isolate per-vendor probe failures
            reason = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            login_parts.append(f"{vendor.value}: 未登录或不可用")
            quota_parts.append(f"{vendor.value}: 失败 ({reason})")
            login_failures.append(vendor.value)
            quota_failures.append(vendor.value)
        else:
            login_parts.append(f"{vendor.value}: 已登录")
            quota_parts.append(f"{vendor.value}: {_format_quota_reading(reading)}")

    if not login_failures:
        login_item = DoctorItem(
            name="登录状态",
            status="pass",
            detail="; ".join(login_parts),
        )
    else:
        login_item = DoctorItem(
            name="登录状态",
            status="fail",
            detail="; ".join(login_parts),
            suggestion=(
                f"请检查 {', '.join(login_failures)} 的 CLI 安装与登录状态 "
                "(例如运行 `claude`、`codex login` 或 `agy` 完成订阅登录)."
            ),
        )

    if not quota_failures:
        quota_item = DoctorItem(
            name="额度接口",
            status="pass",
            detail="; ".join(quota_parts),
        )
    else:
        quota_item = DoctorItem(
            name="额度接口",
            status="fail",
            detail="; ".join(quota_parts),
            suggestion=(
                f"请确认 {', '.join(quota_failures)} 已登录且额度查询命令可用 (不消耗模型额度)."
            ),
        )
    return login_item, quota_item


def _check_plugins() -> DoctorItem:
    try:
        content = skill_text().strip()
    except OSError as exc:
        return DoctorItem(
            name="插件",
            status="fail",
            detail=f"无法读取内置 worker skill: {exc}",
            suggestion="请重新安装或同步 orchestra 包 (`uv sync`).",
        )
    if not content:
        return DoctorItem(
            name="插件",
            status="fail",
            detail="内置 worker skill (orchestra-worker) 内容为空",
            suggestion="请检查 `defaults/skills/orchestra-worker/SKILL.md` 是否完整.",
        )
    dirs = ", ".join(
        f"{vendor.value}={'/'.join(capabilities_for(vendor).skill_directories)}"
        for vendor in Vendor
    )
    return DoctorItem(
        name="插件",
        status="pass",
        detail=f"内置 worker skill (orchestra-worker) 就绪; 技能目录: {dirs}",
        suggestion="派发工单时内核会自动将 orchestra-worker 安装到 worktree.",
    )
