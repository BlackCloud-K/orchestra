"""``orchestra doctor --personal``: is the personal entry usable, stage by stage (T-092, MCP-04).

For each vendor it says separately whether the CLI is found, whether the user-level
``orchestra`` entry is Orchestra's personal entry (or a conflict), whether that command answers
an MCP handshake and lists the personal tools, and whether a request could run now. It also
shows the personal service, login autostart, Orchestra's version and install source and how to
start the service by hand. Nothing here starts a model: the handshake runs Orchestra's own
proxy (``initialize`` and ``tools/list`` only). Other MCP servers are counted, never shown.
"""

import json
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import typer

from orchestra import __version__
from orchestra.cli.service import HOST_NOTES, ServiceDeps, service_status
from orchestra.cli.setup import (
    SERVER_NAME,
    SetupDeps,
    SetupError,
    SetupOptions,
    UnreadableConfigError,
    entry_matches,
    load_record,
    locate_vendor_cli,
    personal_entry_args,
    read_servers,
    vendor_target,
)
from orchestra.cli.setup_hooks import hooks_file_for, hooks_state
from orchestra.drivers.process import NO_WINDOW
from orchestra.mcp.personal import ASK_CAPABILITY, PERSONAL_TOOLS_BY_NAME
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    EntryState,
    HandshakeState,
    HookState,
    PersonalDiagnosis,
    ServiceStatus,
    VendorDiagnosis,
)

HANDSHAKE_TIMEOUT_SECONDS = 20.0

Handshake = Callable[[Sequence[str]], tuple[HandshakeState, str | None]]
"""Starts a registered MCP command, sends ``initialize`` and ``tools/list``, and says whether
the personal tools came back."""


def stdio_handshake(argv: Sequence[str]) -> tuple[HandshakeState, str | None]:
    """Run ``argv`` as an MCP stdio server for one ``initialize`` and one ``tools/list``."""
    messages: list[dict[str, object]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": dict[str, object]()},
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
    ]
    payload = "".join(json.dumps(m) + "\n" for m in messages)
    try:
        done = subprocess.run(  # noqa: S603 - the command Orchestra itself registered
            list(argv),
            input=payload,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=HANDSHAKE_TIMEOUT_SECONDS,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "failed", f"无法运行 {argv[0]}: {exc}"
    return check_handshake_output(done.stdout)


def check_handshake_output(stdout: str) -> tuple[HandshakeState, str | None]:
    """Whether ``stdout`` holds a ``tools/list`` answer with the personal tools."""
    for line in stdout.splitlines():
        try:
            msg: object = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(msg, dict):
            continue
        body = cast("dict[str, Any]", msg)
        if body.get("id") != 2:  # the tools/list request above
            continue
        result = body.get("result")
        raw_tools: object = (
            cast("dict[str, Any]", result).get("tools") if isinstance(result, dict) else None
        )
        tools = cast("list[object]", raw_tools) if isinstance(raw_tools, list) else []
        names = {cast("dict[str, Any]", t).get("name") for t in tools if isinstance(t, dict)}
        missing = sorted(set(PERSONAL_TOOLS_BY_NAME) - names)
        if missing:
            return "failed", f"握手成功, 但缺少个人工具: {', '.join(missing)}"
        return "ok", None
    return "failed", "没有收到 tools/list 的回答"


@dataclass
class DoctorDeps:
    setup: SetupDeps = field(default_factory=SetupDeps)
    service: ServiceDeps = field(default_factory=ServiceDeps)
    handshake: Handshake = stdio_handshake
    prefix: str = sys.prefix
    command: str | None = None
    """The Orchestra command the entries should name; ``None``: this installation's."""


def install_source(command: str, prefix: str) -> str:
    """Where this Orchestra runs from, in words."""
    where = Path(prefix)
    if "uv" in where.parts and "tools" in where.parts:
        kind = "uv tool"
    elif (where / "pyvenv.cfg").is_file():
        kind = "虚拟环境"
    else:
        kind = "Python 安装"
    return f"{kind} ({where}); 入口命令 {command}"


def diagnose_vendor(
    vendor: Vendor,
    options: SetupOptions,
    deps: DoctorDeps,
    service: ServiceStatus,
) -> VendorDiagnosis:
    target = vendor_target(vendor, options, deps.setup)
    cli = locate_vendor_cli(vendor, deps.setup)
    args = personal_entry_args(vendor)
    registered: EntryState
    others = 0
    try:
        servers = read_servers(target)
    except UnreadableConfigError:
        servers = None
    if servers is None:
        registered = "unreadable"
    else:
        others = sum(1 for name in servers if name != SERVER_NAME)
        value = servers.get(SERVER_NAME)
        if value is None:
            registered = "absent"
        elif entry_matches(value, options.command, args):
            registered = "ours"
        else:
            registered = "conflict"
    handshake: HandshakeState = "skipped"
    detail: str | None = "没有 Orchestra 个人入口, 未握手"
    if registered == "ours":
        handshake, detail = deps.handshake([options.command, *args])
    reason = _not_dispatchable(cli is not None, registered, handshake, service)
    hooks, hooks_file, hooks_detail = _diagnose_hooks(vendor, target.config_file, options)
    return VendorDiagnosis(
        vendor=vendor,
        discovered=cli is not None,
        cli=" ".join(cli) if cli else None,
        registered=registered,
        config_file=str(target.config_file),
        other_servers=others,
        handshake=handshake,
        handshake_detail=detail,
        dispatchable=reason is None,
        reason=reason,
        notify_hooks=hooks,
        notify_hooks_file=hooks_file,
        notify_hooks_detail=hooks_detail,
    )


def _diagnose_hooks(
    vendor: Vendor, config_file: Path, options: SetupOptions
) -> tuple[HookState, str | None, str | None]:
    """The notify hooks of ``vendor``: state, hooks file, why (reads the hooks file only)."""
    file = hooks_file_for(config_file)
    try:
        recorded = load_record(options.config_dir).hooks.get(vendor)
    except SetupError as exc:
        _state, detail = hooks_state(vendor, file, None)
        return "mismatch", str(file), f"setup 记录无法读取 ({exc.reason}); {detail or ''}".strip()
    state, detail = hooks_state(vendor, file, recorded)
    return state, (None if state == "not_applicable" else str(file)), detail


def _not_dispatchable(
    discovered: bool, registered: EntryState, handshake: HandshakeState, service: ServiceStatus
) -> str | None:
    """Why a request to this vendor could not run now; ``None`` when it could."""
    checks: tuple[tuple[bool, str], ...] = (
        (not discovered, "没有找到该厂商的 CLI"),
        (registered == "absent", "未注册个人入口: 运行 `orchestra setup --apply`"),
        (
            registered == "conflict",
            "已有不同的 orchestra 条目: 运行 `orchestra setup` 查看, 用 --replace 替换",
        ),
        (registered == "unreadable", "该厂商的配置文件无法读取"),
        (handshake != "ok", "个人入口握手失败"),
        (not service.running, "个人服务未运行: 运行 `orchestra service start`"),
        (
            ASK_CAPABILITY not in service.capabilities,
            "个人服务还不能执行请求 (该能力尚未提供); 现在只能查看型号目录",
        ),
    )
    return next((reason for failed, reason in checks if failed), None)


def run_personal_doctor(options: SetupOptions, deps: DoctorDeps, state: Path) -> PersonalDiagnosis:
    service = service_status(state, deps.service)
    vendors = tuple(diagnose_vendor(v, options, deps, service) for v in options.vendors)
    return PersonalDiagnosis(
        version=__version__,
        install_source=install_source(options.command, deps.prefix),
        command=options.command,
        service=service,
        vendors=vendors,
        start_commands=(
            "orchestra service start   (后台, 无窗口)",
            "orchestra serve --personal   (前台, 关闭终端即停止)",
        ),
        notes=(
            *HOST_NOTES,
            "在带有项目级 orchestra 条目 (.mcp.json / .codex/config.toml) 的项目里, "
            "项目级条目优先, 那里看到的是项目工具",
            "Claude Code 可能缓存与 MCP 服务器的协议协商最多 7 天: 升级 Orchestra 后若长任务"
            "没有进入 /tasks, 以 MCP_PROTOCOL_NEGOTIATION=auto 启动一次 claude 即可重新协商"
            " (Orchestra 不修改该设置)",
        ),
    )


_REGISTERED_TEXT = {
    "ours": "已注册 (Orchestra 个人入口)",
    "absent": "未注册",
    "conflict": "冲突 (不同的 orchestra 条目)",
    "unreadable": "配置无法读取",
}


_HOOKS_TEXT: dict[HookState, str] = {
    "not_installed": "未安装 (可选: orchestra setup --notify-hooks)",
    "installed": "已安装",
    "mismatch": "记录与文件不一致",
    "unreadable": "钩子文件无法读取",
    "not_applicable": "不适用 (Claude 走 MCP Tasks)",
}


def _hooks_where(v: VendorDiagnosis) -> str:
    where = f" [{v.notify_hooks_file}]" if v.notify_hooks_file else ""
    why = f": {v.notify_hooks_detail}" if v.notify_hooks_detail else ""
    return where + (why if v.notify_hooks != "not_applicable" else "")


def format_personal_doctor(report: PersonalDiagnosis) -> list[str]:
    s = report.service
    lines = [
        "== 个人入口 ==",
        f"Orchestra {report.version}; 安装来源: {report.install_source}",
    ]
    if s.running:
        lines.append(
            f"个人服务: 运行中 (进程 {s.pid}, 端口 {s.port}); 能力: {', '.join(s.capabilities)}"
        )
    else:
        stale = " (残留登记已忽略)" if s.stale_registration else ""
        lines.append(f"个人服务: 未运行{stale}: {s.reason}")
    auto = "无法读取" if s.autostart is None else ("已安装" if s.autostart else "未安装")
    lines.append(f"登录自启: {auto} [{s.autostart_location}]")
    for v in report.vendors:
        lines.append(f"- {v.vendor.value}:")
        lines.append(f"    发现 CLI: {'是 (' + v.cli + ')' if v.cli else '否'}")
        lines.append(
            f"    注册: {_REGISTERED_TEXT[v.registered]} [{v.config_file}]; "
            f"其他 MCP 服务器 {v.other_servers} 个"
        )
        hand = {"ok": "成功", "failed": "失败", "skipped": "未进行"}[v.handshake]
        extra = f" ({v.handshake_detail})" if v.handshake_detail else ""
        lines.append(f"    握手: {hand}{extra}")
        lines.append(f"    可派发: {'是' if v.dispatchable else '否 - ' + (v.reason or '')}")
        lines.append(f"    结果通知钩子: {_HOOKS_TEXT[v.notify_hooks]}{_hooks_where(v)}")
    lines.append("独立启动方式:")
    lines.extend(f"  {c}" for c in report.start_commands)
    lines.append("说明:")
    lines.extend(f"  - {n}" for n in report.notes)
    return lines


def personal_doctor_command(config_dir: Path | None, *, as_json: bool, deps: object = None) -> None:
    """``orchestra doctor --personal``."""
    from orchestra.cli.common import echo_json  # noqa: PLC0415
    from orchestra.cli.plugin import resolve_orchestra_command  # noqa: PLC0415
    from orchestra.kernel.config import default_config_dir, personal_state_dir  # noqa: PLC0415

    used = deps if isinstance(deps, DoctorDeps) else DoctorDeps()
    cfg = config_dir if config_dir is not None else default_config_dir()
    options = SetupOptions(
        config_dir=cfg,
        command=used.command or resolve_orchestra_command(which=used.setup.which),
        vendors=tuple(Vendor),
    )
    report = run_personal_doctor(options, used, personal_state_dir(cfg).resolve())
    if as_json:
        echo_json(report)
        return
    for line in format_personal_doctor(report):
        typer.echo(line)
