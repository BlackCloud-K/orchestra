"""The ``orchestra`` command line (architecture.md 6.3)."""

import json
import os
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer

from orchestra import __version__
from orchestra.cli.ask import ask_app
from orchestra.cli.commander import (
    approval_app,
    branch_app,
    decision_app,
    knowledge_app,
    plan_app,
    propose_command,
    relay_command,
    seat_app,
)
from orchestra.cli.common import echo_json, echo_receipt, echo_utf8_piped, run_with_client
from orchestra.cli.console import console_command
from orchestra.cli.console_open import chat_command
from orchestra.cli.doctor import format_doctor_report, run_doctor
from orchestra.cli.guard import refuse_if_delegated
from orchestra.cli.hook import hook_app
from orchestra.cli.job import job_app
from orchestra.cli.mission import mission_app
from orchestra.cli.models import models_app
from orchestra.cli.personal_doctor import personal_doctor_command
from orchestra.cli.plugin import plugin_app, refresh_installed_skills
from orchestra.cli.service import service_app
from orchestra.cli.setup import setup_command
from orchestra.cli.task import task_app
from orchestra.cli.user_controls import presence_app, unattended_app, usage_command
from orchestra.client import KernelClient
from orchestra.kernel import server as kernel_server
from orchestra.kernel.config import (
    ConfigError,
    default_config_dir,
    ensure_default_configs,
    load_configs,
    personal_state_dir,
)
from orchestra.kernel.desktop_notify import NO_DESKTOP_NOTIFY_ENV, windows_toast_sender
from orchestra.kernel.store import StoreLockedError
from orchestra.kernel.wait_summary import timeout_summary, wait_summary
from orchestra.mcp.personal import serve_personal_stdio
from orchestra.mcp.server import serve_stdio
from orchestra.project.init import init_project
from orchestra.schemas.api import (
    CHAT_BRAIN_ENTRY,
    PendingSummary,
    QuotaView,
    Receipt,
    StatusView,
    TaskSummary,
    UnattendedView,
    WaitEstimate,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.export import export_schemas
from orchestra.schemas.payloads import AutonomyLevel


class StatsFormat(StrEnum):
    JSON = "json"
    CSV = "csv"


def refuse_delegated_dispatch(ctx: typer.Context) -> None:
    # T-088: a delegate may not start new work (no docstring: the group keeps its own help).
    refuse_if_delegated((ctx.info_name, ctx.invoked_subcommand))


app = typer.Typer(no_args_is_help=True, add_completion=False, help="Orchestra kernel CLI.")
stats_app = typer.Typer(no_args_is_help=True, help="Read-only statistics.")
config_app = typer.Typer(no_args_is_help=True, help="Configuration commands.")
schema_app = typer.Typer(no_args_is_help=True, help="JSON Schema commands.")
app.add_typer(config_app, name="config")
app.add_typer(schema_app, name="schema")
app.add_typer(mission_app, name="mission", callback=refuse_delegated_dispatch)
app.add_typer(task_app, name="task", callback=refuse_delegated_dispatch)
app.add_typer(stats_app, name="stats")
app.add_typer(job_app, name="job", callback=refuse_delegated_dispatch)
app.add_typer(seat_app, name="seat")
app.add_typer(decision_app, name="decision")
app.add_typer(approval_app, name="approval")
app.add_typer(presence_app, name="presence")
app.add_typer(unattended_app, name="unattended")
app.command("usage")(usage_command)
app.add_typer(branch_app, name="branch")
app.add_typer(knowledge_app, name="knowledge")
app.add_typer(plan_app, name="plan")
app.add_typer(plugin_app, name="plugin")
app.add_typer(hook_app, name="hook")
app.add_typer(service_app, name="service")
app.add_typer(models_app, name="models")
app.add_typer(ask_app, name="ask")
app.command("setup")(setup_command)
app.command("relay")(relay_command)
app.command("propose")(propose_command)
app.command("console")(console_command)
app.command("chat")(chat_command)


def _show_version(value: bool) -> None:
    if value:
        typer.echo(f"orchestra {__version__}")
        raise typer.Exit


@app.callback()
def main(
    ctx: typer.Context,
    version: Annotated[
        bool,
        typer.Option(
            "--version", callback=_show_version, is_eager=True, help="Show version and exit."
        ),
    ] = False,
) -> None:
    """Orchestra kernel CLI."""
    if ctx.invoked_subcommand != "ask":  # the ask group refuses its submission only (T-093)
        refuse_if_delegated((ctx.invoked_subcommand,))


@app.command()
def doctor(
    ctx: typer.Context,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    project: Annotated[
        Path | None,
        typer.Option("--project", help="Project root directory (defaults to current directory)."),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Output machine-readable JSON."),
    ] = False,
    personal: Annotated[
        bool,
        typer.Option("--personal", help="Check the personal entry and service instead (T-092)."),
    ] = False,
) -> None:
    """Check CLI tools, git, Python, configuration, kernel health, and project init (OBS-01)."""
    if personal:
        personal_doctor_command(config_dir, as_json=as_json, deps=ctx.obj)
        return
    report = run_doctor(config_dir=config_dir, project_dir=project)
    if as_json:
        echo_json(report)
        return
    for line in format_doctor_report(report):
        typer.echo(line)


@app.command()
def serve(  # noqa: PLR0917 - one option per CLI flag
    project: Annotated[
        Path | None,
        typer.Argument(help="Project root directory (defaults to current working directory)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    port: Annotated[
        int,
        typer.Option("--port", help="Port to listen on (0 picks a free port)."),
    ] = 0,
    fake_drivers: Annotated[
        bool,
        typer.Option(
            "--fake-drivers",
            help="Use fake drivers instead of real CLIs (仅用于演示和测试).",
            hidden=True,
        ),
    ] = False,
    personal: Annotated[
        bool,
        typer.Option(
            "--personal",
            help="Start the personal kernel: no project, no Git, state in a personal folder.",
        ),
    ] = False,
    state_dir: Annotated[
        Path | None,
        typer.Option("--state-dir", help="State folder of the personal kernel (with --personal)."),
    ] = None,
) -> None:
    """Start the local Orchestra kernel HTTP server."""
    cfg = (config_dir if config_dir is not None else default_config_dir()).resolve()
    if personal:
        _serve_personal(project, cfg, port, fake_drivers, state_dir)
        return
    if state_dir is not None:
        typer.echo("错误: --state-dir 只能和 --personal 一起使用.", err=True)
        raise typer.Exit(code=1)
    target = (project if project is not None else Path.cwd()).resolve()
    try:
        for created in ensure_default_configs(cfg):
            typer.echo(f"已写入默认配置: {created}")
        refreshed = refresh_installed_skills(target)
        if refreshed:
            names = ", ".join(str(path.relative_to(target)) for path in refreshed)
            typer.echo(f"已更新项目里的 Orchestra 说明文件 (skill): {names}")
        kernel_server.serve(
            target,
            config_dir=cfg,
            port=port,
            fake_drivers=fake_drivers,
            notify_sender=None
            if fake_drivers or NO_DESKTOP_NOTIFY_ENV in os.environ
            else windows_toast_sender,
        )
    except StoreLockedError:
        typer.echo(
            f"错误: 项目 {target} 已有另一个 Orchestra 内核正在运行.\n"
            "建议: 请先停止已有内核, 或使用 `orchestra status` 查看当前状态.",
            err=True,
        )
        raise typer.Exit(code=1) from None
    except ConfigError as exc:
        typer.echo("错误: 配置校验失败, 内核无法启动:", err=True)
        for issue in exc.issues:
            typer.echo(f"  - {issue.format_line()}", err=True)
        typer.echo(
            f"建议: 请修复配置文件后重试, 或运行 `orchestra config check --dir {cfg}` 检查.",
            err=True,
        )
        raise typer.Exit(code=1) from None


def _serve_personal(
    project: Path | None, cfg: Path, port: int, fake_drivers: bool, state_dir: Path | None
) -> None:
    """``orchestra serve --personal``: never reads the cwd, never touches a project."""
    if project is not None:
        typer.echo("错误: --personal 不服务任何项目, 不能再指定项目目录.", err=True)
        typer.echo("建议: 去掉项目参数, 或去掉 --personal 以启动项目内核.", err=True)
        raise typer.Exit(code=1)
    state = (state_dir if state_dir is not None else personal_state_dir(cfg)).resolve()
    try:
        for created in ensure_default_configs(cfg):
            typer.echo(f"已写入默认配置: {created}")
        kernel_server.serve(
            None,
            config_dir=cfg,
            port=port,
            fake_drivers=fake_drivers,
            personal=True,
            state_dir=state,
        )
    except StoreLockedError:
        typer.echo(
            f"错误: 个人状态目录 {state} 已有另一个个人内核正在运行.\n"
            "建议: 请先停止已有的个人内核, 同一个人目录只能运行一个.",
            err=True,
        )
        raise typer.Exit(code=1) from None
    except ConfigError as exc:
        typer.echo("错误: 配置校验失败, 内核无法启动:", err=True)
        for issue in exc.issues:
            typer.echo(f"  - {issue.format_line()}", err=True)
        typer.echo(
            f"建议: 请修复配置文件后重试, 或运行 `orchestra config check --dir {cfg}` 检查.",
            err=True,
        )
        raise typer.Exit(code=1) from None


@app.command()
def integrate(
    task_id: Annotated[str, typer.Argument(help="A verified task id, e.g. T-0001.")],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Merge a verified task's branch into the mission's integration branch."""
    receipt = run_with_client(config_dir, as_json=as_json, fn=lambda c: c.integrate_task(task_id))
    echo_receipt(receipt, label=f"请求合并工单 {task_id} ", as_json=as_json)
    if not as_json:
        typer.echo(f"合并在后台进行; 用 `orchestra task get {task_id}` 查看结果.")


@app.command()
def status(
    mission: Annotated[
        str | None,
        typer.Option("--mission", "-m", help="Mission id (default: the only active mission)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    project: Annotated[
        Path | None,
        typer.Option("--project", help="Project root directory."),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Output raw JSON."),
    ] = False,
) -> None:
    """Show mission overview, task list, and pending approvals (OBS-03)."""
    view = run_with_client(
        config_dir, project=project, as_json=as_json, fn=lambda c: c.status(mission=mission)
    )
    if as_json:
        echo_json(view)
        return
    _print_status_view(view)


@stats_app.command("tasks")
def stats_tasks(
    format_: Annotated[
        StatsFormat,
        typer.Option("--format", help="Output format: json (default) or csv."),
    ] = StatsFormat.JSON,
    mission: Annotated[
        str | None,
        typer.Option("--mission", "-m", help="Only the work orders of this mission (M-xxxx)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    project: Annotated[
        Path | None,
        typer.Option("--project", help="Project root directory."),
    ] = None,
) -> None:
    """Print one statistics row per work order (RTE-06): kind, model, first check, reviews."""
    if format_ is StatsFormat.CSV:
        text = run_with_client(
            config_dir,
            project=project,
            as_json=False,
            fn=lambda c: c.get_task_stats_csv(mission=mission),
        )
        echo_utf8_piped(text.rstrip("\n"))
        return
    rows = run_with_client(
        config_dir, project=project, as_json=True, fn=lambda c: c.get_task_stats(mission=mission)
    )
    echo_utf8_piped(
        json.dumps([r.model_dump(mode="json") for r in rows], ensure_ascii=False, indent=2)
    )


@app.command()
def mcp(
    harness: Annotated[
        Vendor,
        typer.Option("--harness", help="Calling harness: claude, codex, or agy."),
    ],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    entry: Annotated[
        str,
        typer.Option(
            "--entry",
            help="'native' for a session the user started, 'chat' for a brain the kernel hosts.",
        ),
    ] = "native",
    personal: Annotated[
        bool,
        typer.Option("--personal", help="Serve the personal tools (ask, ask_models, ...)."),
    ] = False,
    state_dir: Annotated[
        Path | None,
        typer.Option(
            "--state-dir",
            help="With --personal: the personal service's state directory "
            "(default: <config-dir>/personal).",
        ),
    ] = None,
) -> None:
    """Run the stdio MCP proxy for a harness session (MCP-01, CHT-05)."""
    if state_dir is not None and not personal:
        raise typer.BadParameter("--state-dir only applies together with --personal")
    if personal:
        serve_personal_stdio(harness, config_dir=config_dir, state_dir=state_dir)
        return
    if entry not in ("native", CHAT_BRAIN_ENTRY):
        raise typer.BadParameter(f"'{entry}' is not an entry; use 'native' or 'chat'")
    if entry == CHAT_BRAIN_ENTRY:
        serve_stdio(harness, config_dir=config_dir, brain_entry=CHAT_BRAIN_ENTRY)
    else:
        serve_stdio(harness, config_dir=config_dir)


@app.command()
def quota(
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    project: Annotated[
        Path | None,
        typer.Option("--project", help="Project root directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
    refresh: Annotated[
        bool,
        typer.Option("--refresh", help="Read the vendors' quota windows now, then show them."),
    ] = False,
) -> None:
    """Show vendor quota usage, pause status, and deferring state (QTA-01)."""
    view = run_with_client(
        config_dir,
        project=project,
        as_json=as_json,
        fn=lambda c: c.refresh_quota() if refresh else c.get_quota(),
    )
    if as_json:
        echo_json(view)
        return
    _print_quota_view(view)


@app.command()
def wait(
    *,
    after: Annotated[
        int | None,
        typer.Option("--after", min=0, help="Wait for events after this seq (default: latest)."),
    ] = None,
    mission: Annotated[
        str | None,
        typer.Option("--mission", "-m", help="Optional mission id filter."),
    ] = None,
    timeout: Annotated[
        str,
        typer.Option(
            "--timeout",
            help="Long-poll timeout in seconds, or 'auto': the kernel estimates it from the "
            "work orders now running (5 to 60 minutes).",
        ),
    ] = "3600",
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    project: Annotated[
        Path | None,
        typer.Option("--project", help="Project root directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Long-poll for events that would wake a commander and wake up a native session (MCP-05).

    Returns only on what also wakes a hosted commander (a work order ended, failed, was put off,
    an approval is wanted, a mission's work is finished, the unattended run ended), never on
    quota snapshots or heartbeats. Prints a short summary with the ``--after`` for the next wait.
    Exit codes: 0 = events arrived, 2 = timed out, 1 = error.
    """
    seconds = _wait_seconds(timeout)

    def poll(c: KernelClient) -> tuple[PendingSummary, WaitEstimate | None]:
        start = after if after is not None else c.status(mission=mission).seq
        estimate = c.get_wait_estimate(mission=mission) if seconds is None else None
        found = c.wait_events(
            after=start,
            mission=mission,
            timeout=estimate.seconds if estimate is not None else seconds,
        )
        if found.count > 0 or found.lines:
            return found, None
        return found, c.get_wait_estimate(mission=mission)

    pending, estimate = run_with_client(
        config_dir, project=project, as_json=as_json, english_errors=True, fn=poll
    )
    if as_json:
        echo_utf8_piped(pending.model_dump_json(indent=2))
        if estimate is not None:
            raise typer.Exit(code=2)
        return
    if estimate is None:
        echo_utf8_piped(wait_summary(pending))
        return
    echo_utf8_piped(timeout_summary(estimate, pending.latest_seq))
    raise typer.Exit(code=2)


def _wait_seconds(text: str) -> int | None:
    """The ``--timeout`` in seconds; ``None`` for ``auto``."""
    if text.strip().lower() == "auto":
        return None
    try:
        value = int(text)
    except ValueError:
        value = 0
    if value < 1:
        raise typer.BadParameter(
            "use a number of seconds (1 or more) or 'auto'", param_hint="--timeout"
        )
    return value


@app.command()
def init(
    path: Annotated[
        Path | None,
        typer.Argument(help="Project root directory (defaults to current working directory)."),
    ] = None,
) -> None:
    """Initialize ``.orchestra/`` and project rule templates (PRJ-01)."""
    target = path if path is not None else Path.cwd()
    report = init_project(target)
    if report.already_initialized:
        typer.echo(f"已初始化: {report.root}")
        if report.created:
            missing = ", ".join(str(p.relative_to(report.root)) for p in report.created)
            typer.echo(f"补齐缺失项: {missing}")
    else:
        typer.echo(f"初始化完成: {report.root}")
    for changed in report.updated:
        typer.echo(f"已补充缺少的忽略条目 (原有内容不变): {changed.relative_to(report.root)}")
    for warning in report.warnings:
        typer.echo(f"提示: {warning}")


@config_app.command("check")
def config_check(
    config_dir: Annotated[
        Path | None,
        typer.Option("--dir", help="Configuration directory to validate."),
    ] = None,
) -> None:
    """Validate ``config.yaml`` and ``routing.yaml`` (QTA-07, NFR-20)."""
    try:
        load_configs(config_dir)
    except ConfigError as exc:
        for issue in exc.issues:
            typer.echo(issue.format_line())
        raise typer.Exit(code=1) from None
    typer.echo("通过")


@schema_app.command("export")
def schema_export(
    output_dir: Annotated[
        Path,
        typer.Argument(help="Directory to write ``<name>.schema.json`` files."),
    ],
) -> None:
    """Export registered contract models as deterministic JSON Schema files (NFR-19)."""
    written = export_schemas(output_dir)
    typer.echo(f"已导出 {len(written)} 个 schema 到 {output_dir}")


def _print_presence(view: StatusView) -> None:
    if view.presence.present:
        typer.echo("用户: 在场")
    else:
        typer.echo(f"用户: 不在 ({view.presence.away_reason or '原因未记录'})")


def _print_status_view(view: StatusView) -> None:
    typer.echo(f"事件序号: {view.seq}  进行中的任务: {', '.join(view.active_missions) or '无'}")
    _print_presence(view)
    if view.missions:
        typer.echo("\n任务概况:")
        for m in view.missions:
            counts = ", ".join(f"{k}={v}" for k, v in sorted(m.task_counts.items())) or "无工单"
            seat = m.seat_holder or "空缺"
            typer.echo(f"  {m.id:<8} [{m.status}/{m.mode}] {m.title} (席位: {seat}; {counts})")
    else:
        typer.echo("\n任务概况: 暂无任务")

    if view.tasks:
        typer.echo("\n工单列表:")
        for t in view.tasks:
            typer.echo(f"  {_format_task_row(t)}")
    else:
        typer.echo("\n工单列表: 暂无工单")

    if view.pending_approvals:
        typer.echo("\n待审批:")
        for a in view.pending_approvals:
            task_part = f" ({a.task})" if a.task else ""
            typer.echo(f"  {a.id} [{a.mission}{task_part}] {a.kind}: {a.question}")
    else:
        typer.echo("\n待审批: 无")

    _print_jobs(view)
    if view.unattended is not None:
        _print_unattended(view.unattended)


def _print_jobs(view: StatusView) -> None:
    if view.jobs:
        typer.echo("\n后台作业:")
        for j in view.jobs:
            exit_part = f" exit={j.exit_code}" if j.exit_code is not None else ""
            hook_part = (
                f" -> {j.on_job_done_action}"
                + (f"({j.follow_up_task})" if j.follow_up_task else "")
                if j.on_job_done_action
                else ""
            )
            typer.echo(f"  {j.id:<8} {j.status:<10} {j.task} {j.name}{exit_part}{hook_part}")
    else:
        typer.echo("\n后台作业: 无")


def _print_unattended(run: UnattendedView) -> None:
    """The unattended run: its state, what it put off, and once over, the whole morning report."""
    approval = "已批准" if run.approved else "未批准"
    typer.echo(
        f"\n无人值守: {run.status.value} (审批 {run.approval}, {approval}), "
        f"{run.ticket_count} 张工单, 预算 {run.budget_pct:g}%, "
        f"到 {run.ends_at.isoformat(timespec='minutes')}"
    )
    if run.end_reason is not None:
        typer.echo(f"  结束原因: {run.end_reason}")
    if run.deferred:
        typer.echo("  搁置到早上的事项:")
        for d in run.deferred:
            when = d.at.isoformat(timespec="minutes") if d.at is not None else "时间未记录"
            typer.echo(f"    {when} {d.kind} {d.task or d.subject}: {' '.join(d.reason.split())}")
    if run.morning_report:
        typer.echo("\n" + run.morning_report)


@app.command()
def autonomy(
    level: Annotated[
        AutonomyLevel | None,
        typer.Argument(help="New autonomy level ('auto' or 'ask'); omit to read."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    project: Annotated[
        Path | None,
        typer.Option("--project", help="Project root directory."),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Output raw JSON."),
    ] = False,
) -> None:
    """Get or set the project autonomy level ('auto' or 'ask')."""
    if level is None:
        view = run_with_client(
            config_dir,
            project=project,
            as_json=as_json,
            fn=lambda client: client.get_autonomy(),
        )
        if as_json:
            echo_json(view)
        else:
            typer.echo(f"自主档位: {view.autonomy.value}")
        return
    receipt = run_with_client(
        config_dir,
        project=project,
        as_json=as_json,
        fn=lambda client: client.set_autonomy(level),
    )
    echo_receipt(receipt, label=f"自主档位已设为 {level.value}", as_json=as_json)


@app.command()
def reserve(
    five_hour: Annotated[
        float | None,
        typer.Option("--five-hour", min=0, max=50, help="Five-hour window reserve, 0-50 (%)."),
    ] = None,
    weekly: Annotated[
        float | None,
        typer.Option("--weekly", min=0, max=50, help="Weekly window reserve, 0-50 (%)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    project: Annotated[
        Path | None,
        typer.Option("--project", help="Project root directory."),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Output raw JSON."),
    ] = False,
) -> None:
    """Get or set the quota reserve kept back for each window; omit both options to read.

    A new value applies to work orders submitted afterwards; existing ones keep theirs.
    """
    if five_hour is None and weekly is None:
        view = run_with_client(
            config_dir,
            project=project,
            as_json=as_json,
            fn=lambda client: client.get_reserve(),
        )
        if as_json:
            echo_json(view)
        else:
            source = "配置文件默认值" if view.is_default else "用户设置"
            typer.echo(f"额度余量: 五小时 {view.five_hour:g}%, 周 {view.weekly:g}% ({source})")
        return

    def change(client: KernelClient) -> Receipt:
        current = client.get_reserve()
        return client.set_reserve(
            current.five_hour if five_hour is None else five_hour,
            current.weekly if weekly is None else weekly,
        )

    receipt = run_with_client(config_dir, project=project, as_json=as_json, fn=change)
    echo_receipt(receipt, label="额度余量已更新", as_json=as_json)


def _format_task_row(task: TaskSummary) -> str:
    model_str = f"{task.vendor.value}/{task.model or '-'}" if task.vendor else "-"
    flags: list[str] = []
    if task.superseded:
        flags.append("作废")
    if task.rework:
        flags.append("返工")
    if task.deferred_reason:
        flags.append(f"延后:{task.deferred_reason}")
    if task.end_reason:
        flags.append(f"结束:{task.end_reason}")
    if task.integration:
        flags.append(f"合并:{task.integration}")
    flag_str = f" [{', '.join(flags)}]" if flags else ""
    return f"{task.id:<8} {task.status:<12} {model_str:<18} {task.title}{flag_str}"


def _print_quota_view(view: QuotaView) -> None:
    if not view.vendors:
        typer.echo("暂无额度数据")
        return
    for v in view.vendors:
        win_str = (
            ", ".join(
                f"{w.name}={w.used_percent:.1f}% "
                f"(重置: {w.resets_at.isoformat() if w.resets_at else '-'})"
                for w in v.windows
            )
            or "无窗口"
        )
        read_at = v.read_at.isoformat() if v.read_at else "-"
        flags: list[str] = []
        if v.paused_until is not None:
            flags.append(f"暂停至 {v.paused_until.isoformat()}")
        if v.deferring:
            flags.append("延后新派发")
        flag_str = f" [{', '.join(flags)}]" if flags else ""
        typer.echo(f"  {v.vendor.value:<8} {win_str} (读取: {read_at}){flag_str}")
