"""``orchestra service start|stop|status|run``: the personal service (T-092, COOP-21/22).

``start`` runs ``service run`` in the background with no window and returns once the service
answers; its output goes to ``<state>/logs/service-output.log`` (the kernel's own log is
``<state>/logs/``). ``stop`` lists the requests still running and asks for ``--yes`` before
ending them. ``status`` says whether it runs, where, and whether it starts at login. Nothing
here is started by the MCP proxy or any other command: only these commands start it.
"""

import contextlib
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

import typer

from orchestra.autostart import AUTOSTART_NAME, AutostartError, AutostartStore, RunKeyStore
from orchestra.cli.common import echo_json
from orchestra.client import (
    PERSONAL_START_HINT,
    ClientError,
    KernelNotRunningError,
    PersonalConnection,
    PersonalServiceNotRunningError,
    connect_personal,
    read_personal_registration,
)
from orchestra.desktop.instance import is_pid_alive
from orchestra.drivers.process import CREATE_NO_WINDOW, spawn_background
from orchestra.kernel.config import (
    ConfigError,
    default_config_dir,
    ensure_default_configs,
    personal_state_dir,
)
from orchestra.kernel.store import StoreLockedError
from orchestra.schemas.personal import RunningAsk, ServiceStatus, ServiceStopResult

service_app = typer.Typer(
    help="The personal service: start it, stop it, see its status.", no_args_is_help=True
)

SERVICE_OUTPUT_LOG = "service-output.log"
START_TIMEOUT_SECONDS = 30.0
STOP_TIMEOUT_SECONDS = 15.0
POLL_SECONDS = 0.2
_CLI_BOOT = "from orchestra.cli.main import app; app()"

Connector = Callable[[Path], PersonalConnection]
Spawner = Callable[[Sequence[str], Path, Path], int]


def _default_connect(state: Path) -> PersonalConnection:
    return connect_personal(state_dir=state, timeout=10.0)


def end_process_tree(pid: int) -> None:
    """End ``pid`` and its children (``stop --force`` only)."""
    if sys.platform == "win32":
        subprocess.run(  # noqa: S603 - fixed system tool, integer pid, no shell
            ["taskkill", "/PID", str(pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
            check=False,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
        )
    else:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.kill(pid, signal.SIGKILL)


JOB_BOUND_WARNING = (
    "警告: 当前宿主不允许子进程脱离它的 Job, 个人服务会随这个窗口或宿主一起结束。"
    " 建议在独立终端运行 orchestra service start 或 orchestra serve --personal,"
    " 或用 orchestra setup --apply --autostart 安装登录自启"
)


def _warn_job_bound() -> None:
    typer.echo(JOB_BOUND_WARNING, err=True)


def _default_spawn(argv: Sequence[str], cwd: Path, log_path: Path) -> int:
    return spawn_background(argv, cwd=cwd, log_path=log_path, on_job_bound=_warn_job_bound)


@dataclass
class ServiceDeps:
    """What the service commands touch, injectable so tests need no real process or
    registry."""

    connect: Connector = _default_connect
    spawn: Spawner = _default_spawn
    pid_alive: Callable[[int], bool] = is_pid_alive
    kill: Callable[[int], None] = end_process_tree
    autostart: AutostartStore = field(default_factory=RunKeyStore)
    sleep: Callable[[float], None] = time.sleep
    monotonic: Callable[[], float] = time.monotonic
    executable: str = sys.executable


HOST_NOTES: tuple[str, ...] = (
    "关闭打开它的终端或 AI 窗口: `orchestra service start` 启动的服务独立于该窗口, 继续运行",
    "服务退出或崩溃: 运行中的请求在下次启动时记为 interrupted, 不会重新派发",
    "重启电脑: 装了登录自启则登录后自动启动, 否则运行 `orchestra service start`",
)


def resolve_state(config_dir: Path | None, state_dir: Path | None) -> tuple[Path, Path]:
    cfg = config_dir if config_dir is not None else default_config_dir()
    state = state_dir if state_dir is not None else personal_state_dir(cfg)
    return cfg, state.resolve()


def service_status(state: Path, deps: ServiceDeps) -> ServiceStatus:
    """Whether the personal service runs, read from its registration and a verified call."""
    try:
        autostart: bool | None = deps.autostart.read(AUTOSTART_NAME) is not None
    except AutostartError:
        autostart = None
    base = ServiceStatus(
        running=False,
        state_dir=str(state),
        log_dir=str(state / "logs"),
        autostart=autostart,
        autostart_location=f"{deps.autostart.location}\\{AUTOSTART_NAME}",
        host_notes=HOST_NOTES,
    )
    try:
        conn = deps.connect(state)
    except PersonalServiceNotRunningError as exc:
        return base.model_copy(update={"stale_registration": exc.stale, "reason": exc.reason})
    try:
        return base.model_copy(
            update={
                "running": True,
                "pid": conn.info.pid,
                "port": conn.registration.port,
                "version": conn.info.version,
                "capabilities": conn.info.capabilities,
                "running_requests": conn.info.running,
            }
        )
    finally:
        conn.client.close()


def service_argv(config_dir: Path, state: Path, executable: str) -> list[str]:
    """The command ``start`` runs in the background."""
    return [
        executable,
        "-c",
        _CLI_BOOT,
        "service",
        "run",
        "--config-dir",
        str(config_dir),
        "--state-dir",
        str(state),
    ]


class ServiceCommandError(Exception):
    def __init__(self, reason: str, hint: str) -> None:
        self.reason = reason
        self.hint = hint
        super().__init__(f"{reason}. 建议: {hint}")


def start_service(config_dir: Path, state: Path, deps: ServiceDeps) -> ServiceStatus:
    """Start the service in the background unless it already runs; wait until it answers."""
    before = service_status(state, deps)
    if before.running:
        return before
    state.mkdir(parents=True, exist_ok=True)
    log_path = state / "logs" / SERVICE_OUTPUT_LOG
    pid = deps.spawn(service_argv(config_dir, state, deps.executable), state, log_path)
    deadline = deps.monotonic() + START_TIMEOUT_SECONDS
    while True:
        status = service_status(state, deps)
        if status.running:
            return status
        if not deps.pid_alive(pid):
            raise ServiceCommandError(
                f"个人服务进程 {pid} 启动后退出了",
                f"查看 {log_path} 了解原因, 或在终端前台运行 `orchestra serve --personal`",
            )
        if deps.monotonic() >= deadline:
            raise ServiceCommandError(
                f"个人服务进程 {pid} 在 {START_TIMEOUT_SECONDS:.0f} 秒内没有就绪",
                f"查看 {log_path}; 它可能仍在启动, 稍后运行 `orchestra service status`",
            )
        deps.sleep(POLL_SECONDS)


@dataclass(frozen=True)
class StopOutcome:
    stopped: bool
    was_running: bool
    running: tuple[RunningAsk, ...] = ()
    forced: bool = False
    reason: str | None = None


def stop_service(state: Path, deps: ServiceDeps, *, yes: bool, force: bool) -> StopOutcome:
    """Ask the service to stop (it lists running requests first); wait until it exits."""
    try:
        conn = deps.connect(state)
    except PersonalServiceNotRunningError as exc:
        return StopOutcome(stopped=True, was_running=False, reason=exc.reason)
    pid = conn.info.pid
    try:
        result = conn.client.stop_service(confirm_running=yes)
    except KernelNotRunningError:
        result = ServiceStopResult(stopping=True)  # it went away while answering
    finally:
        conn.client.close()
    if not result.stopping:
        return StopOutcome(
            stopped=False, was_running=True, running=result.running, reason=result.reason
        )
    deadline = deps.monotonic() + STOP_TIMEOUT_SECONDS
    while deps.pid_alive(pid):
        if deps.monotonic() >= deadline:
            if not force:
                raise ServiceCommandError(
                    f"个人服务进程 {pid} 在 {STOP_TIMEOUT_SECONDS:.0f} 秒内没有退出",
                    "稍后再看 `orchestra service status`, 或加 --force 结束它",
                )
            deps.kill(pid)
            return StopOutcome(stopped=True, was_running=True, running=result.running, forced=True)
        deps.sleep(POLL_SECONDS)
    return StopOutcome(stopped=True, was_running=True, running=result.running)


# ---------------------------------------------------------------------------- commands

ConfigDirOption = Annotated[
    Path | None, typer.Option("--config-dir", help="Orchestra configuration directory.")
]
StateDirOption = Annotated[
    Path | None, typer.Option("--state-dir", help="State folder of the personal service.")
]


def _deps(ctx: typer.Context) -> ServiceDeps:
    obj = ctx.obj
    return obj if isinstance(obj, ServiceDeps) else ServiceDeps()


def _fail(reason: str, hint: str) -> typer.Exit:
    typer.echo(f"错误: {reason}\n建议: {hint}", err=True)
    return typer.Exit(code=1)


def _running_lines(running: Sequence[RunningAsk]) -> list[str]:
    return [f"  - {r.id} -> {r.target.value} ({r.status.value})" for r in running]


def format_status(status: ServiceStatus) -> str:
    lines: list[str] = []
    if status.running:
        lines.append(f"个人服务: 运行中 (进程 {status.pid}, 端口 {status.port}, {status.version})")
        lines.append(f"  能力: {', '.join(status.capabilities) or '无'}")
        if status.running_requests:
            lines.append(f"  运行中的请求 {len(status.running_requests)} 项:")
            lines.extend(_running_lines(status.running_requests))
    else:
        lines.append(f"个人服务: 未运行 ({status.reason})")
        if status.stale_registration:
            lines.append("  找到的登记已失效, 已忽略, 不会连接它")
        lines.append(f"  启动: {PERSONAL_START_HINT}")
    lines.append(f"  状态目录: {status.state_dir}")
    lines.append(f"  日志: {status.log_dir}")
    if status.autostart is None:
        auto = "无法读取"
    else:
        auto = "已安装" if status.autostart else "未安装 (`orchestra setup --apply --autostart`)"
    lines.append(f"  登录自启: {auto} [{status.autostart_location}]")
    return "\n".join(lines)


@service_app.command("status")
def status_command(
    ctx: typer.Context,
    config_dir: ConfigDirOption = None,
    state_dir: StateDirOption = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """Show whether the personal service runs, its requests and its login autostart."""
    _cfg, state = resolve_state(config_dir, state_dir)
    status = service_status(state, _deps(ctx))
    if as_json:
        echo_json(status)
    else:
        typer.echo(format_status(status))


@service_app.command("start")
def start_command(
    ctx: typer.Context,
    config_dir: ConfigDirOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Start the personal service in the background (no window) and wait until it answers."""
    cfg, state = resolve_state(config_dir, state_dir)
    deps = _deps(ctx)
    try:
        ensure_default_configs(cfg)
        status = start_service(cfg, state, deps)
    except ServiceCommandError as exc:
        raise _fail(exc.reason, exc.hint) from None
    except OSError as exc:
        raise _fail(
            f"无法启动个人服务: {exc}", "在终端前台运行 `orchestra serve --personal`"
        ) from None
    typer.echo(f"个人服务已运行: 进程 {status.pid}, 端口 {status.port}")
    typer.echo(f"  日志: {status.log_dir}; 停止: `orchestra service stop`")


@service_app.command("stop")
def stop_command(
    ctx: typer.Context,
    config_dir: ConfigDirOption = None,
    state_dir: StateDirOption = None,
    yes: Annotated[
        bool, typer.Option("--yes", help="Stop even though requests are still running.")
    ] = False,
    force: Annotated[
        bool, typer.Option("--force", help="End the process if it does not exit in time.")
    ] = False,
) -> None:
    """Stop the personal service. Running requests are listed first and need --yes."""
    _cfg, state = resolve_state(config_dir, state_dir)
    try:
        outcome = stop_service(state, _deps(ctx), yes=yes, force=force)
    except ServiceCommandError as exc:
        raise _fail(exc.reason, exc.hint) from None
    except ClientError as exc:
        raise _fail(exc.reason, exc.hint) from None
    if not outcome.was_running:
        typer.echo(f"个人服务没有运行 ({outcome.reason}); 无需停止.")
        return
    if not outcome.stopped:
        typer.echo(f"个人服务仍有 {len(outcome.running)} 项请求在运行:", err=True)
        for line in _running_lines(outcome.running):
            typer.echo(line, err=True)
        typer.echo(
            "停止后它们会结束, 下次启动时记为 interrupted, 不会重新派发.\n"
            "确认停止: `orchestra service stop --yes`",
            err=True,
        )
        raise typer.Exit(code=1)
    typer.echo("个人服务已停止" + (" (已强制结束)" if outcome.forced else "") + ".")


@service_app.command("run", hidden=True)
def run_command(
    config_dir: ConfigDirOption = None,
    state_dir: StateDirOption = None,
    port: Annotated[
        int | None,
        typer.Option("--port", help="Port (0 picks a free one; default: console.port)."),
    ] = None,
) -> None:
    """Run the personal service in the foreground (what `start` and login autostart run)."""
    from orchestra.kernel import server as kernel_server  # noqa: PLC0415 - heavy import

    cfg, state = resolve_state(config_dir, state_dir)
    if sys.stdout is None or sys.stderr is None:  # pythonw: no console at all
        log_path = state / "logs" / SERVICE_OUTPUT_LOG
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stream = log_path.open("a", encoding="utf-8")
        sys.stdout = sys.stdout or stream
        sys.stderr = sys.stderr or stream
    try:
        ensure_default_configs(cfg)
        kernel_server.serve(None, config_dir=cfg, port=port, personal=True, state_dir=state)
    except StoreLockedError:
        raise _fail(
            f"个人状态目录 {state} 已有个人服务在运行", "用 `orchestra service status` 查看"
        ) from None
    except ConfigError as exc:
        for issue in exc.issues:
            typer.echo(f"  - {issue.format_line()}", err=True)
        raise _fail("配置校验失败, 个人服务无法启动", f"修复 {cfg} 下的配置后重试") from None


def registration_pid(state: Path) -> int | None:
    """The pid the registration names, if any (alive or not)."""
    found = read_personal_registration(state)
    return found.pid if found is not None else None
