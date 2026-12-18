"""The user's own controls and read-only views, as commands (T-082).

``presence`` and ``unattended`` change the project on the user's behalf. They go through the
CLI entry, which the kernel treats as the user, so a model cannot use them: none of them is an
MCP tool. ``usage`` only reads.
"""

from pathlib import Path
from typing import Annotated

import typer
from pydantic import ValidationError

from orchestra.cli.common import echo_json, echo_receipt, run_with_client
from orchestra.schemas.api import UnattendedBody
from orchestra.schemas.usage import UsageRange, UsageView, VendorUsage

presence_app = typer.Typer(
    no_args_is_help=True, help="Tell Orchestra whether you are here (T-079, T-082)."
)
unattended_app = typer.Typer(
    no_args_is_help=True, help="End or re-budget the unattended run (T-082)."
)

_CONFIG_DIR = typer.Option("--config-dir", help="Kernel configuration directory.")
_PROJECT = typer.Option("--project", help="Project root directory.")
_JSON = typer.Option("--json", help="Output raw JSON.")


@presence_app.command("away")
def presence_away(
    config_dir: Annotated[Path | None, _CONFIG_DIR] = None,
    project: Annotated[Path | None, _PROJECT] = None,
    as_json: Annotated[bool, _JSON] = False,
) -> None:
    """Say you are away: the brains skip what needs your answer and report it later."""
    receipt = run_with_client(
        config_dir, project=project, as_json=as_json, fn=lambda c: c.set_presence(away=True)
    )
    echo_receipt(receipt, label="标记为我先离开 ", as_json=as_json)


@presence_app.command("back")
def presence_back(
    config_dir: Annotated[Path | None, _CONFIG_DIR] = None,
    project: Annotated[Path | None, _PROJECT] = None,
    as_json: Annotated[bool, _JSON] = False,
) -> None:
    """Say you are back."""
    receipt = run_with_client(
        config_dir, project=project, as_json=as_json, fn=lambda c: c.set_presence(away=False)
    )
    echo_receipt(receipt, label="标记为我回来了 ", as_json=as_json)


@unattended_app.command("end")
def unattended_end(
    config_dir: Annotated[Path | None, _CONFIG_DIR] = None,
    project: Annotated[Path | None, _PROJECT] = None,
    as_json: Annotated[bool, _JSON] = False,
) -> None:
    """End the unattended run now, or withdraw a plan that has not started."""
    receipt = run_with_client(
        config_dir,
        project=project,
        as_json=as_json,
        fn=lambda c: c.change_unattended(UnattendedBody(op="end")),
    )
    echo_receipt(receipt, label="结束无人值守运行 ", as_json=as_json)


@unattended_app.command("budget")
def unattended_budget(
    pct: Annotated[
        float, typer.Argument(help="Share of each pool's weekly quota the run may spend (0-50).")
    ],
    reason: Annotated[
        str, typer.Option("--reason", help="Why; it goes in the morning report.")
    ] = "用户在命令行里改了预算",
    config_dir: Annotated[Path | None, _CONFIG_DIR] = None,
    project: Annotated[Path | None, _PROJECT] = None,
    as_json: Annotated[bool, _JSON] = False,
) -> None:
    """Change the budget of the unattended run; it takes effect at once."""
    try:
        body = UnattendedBody(op="budget", budget_pct=pct, reason=reason)
    except ValidationError:
        typer.echo(
            f"错误: 预算 {pct:g} 不合法, 要在 0 到 50 之间, 理由不能为空。\n"
            "建议: 例如 orchestra unattended budget 20",
            err=True,
        )
        raise typer.Exit(code=1) from None
    receipt = run_with_client(
        config_dir, project=project, as_json=as_json, fn=lambda c: c.change_unattended(body)
    )
    echo_receipt(receipt, label=f"把无人值守预算改为 {pct:g}% ", as_json=as_json)


def _print_vendor_usage(item: VendorUsage) -> None:
    quota = f", 约占周额度 {item.total_quota_pct:.1f}%" if item.total_quota_pct is not None else ""
    since = item.since.isoformat(timespec="minutes") if item.since is not None else "开始"
    typer.echo(f"{item.vendor.value}: {item.total_tokens} tokens{quota} (自 {since})")
    for seg in item.segments:
        pct = f", {seg.quota_pct:.1f}%" if seg.quota_pct is not None else ""
        typer.echo(f"  {seg.key:<10} {seg.tokens} tokens{pct} ({seg.label})")
    for top in item.top_tasks:
        pct = f", {top.quota_pct:.1f}%" if top.quota_pct is not None else ""
        typer.echo(f"  最多: {top.task} {top.tokens} tokens{pct} {top.title}")


def print_usage(view: UsageView) -> None:
    """Print a usage view in Chinese, one block per vendor."""
    scope = view.mission or "全部任务"
    typer.echo(f"用量 ({scope}, 范围 {view.range.value})")
    if not view.vendors:
        typer.echo("  暂无用量记录")
    for item in view.vendors:
        _print_vendor_usage(item)
    if view.chat_gap:
        typer.echo("注意: 群聊里有早于记录开始的回答, 它们的 token 没有计入")


def usage_command(
    mission: Annotated[
        str | None, typer.Option("--mission", "-m", help="Only this mission (M-xxxx).")
    ] = None,
    range_: Annotated[
        UsageRange, typer.Option("--range", help="1d, 3d, week (default) or all.")
    ] = UsageRange.WEEK,
    config_dir: Annotated[Path | None, _CONFIG_DIR] = None,
    project: Annotated[Path | None, _PROJECT] = None,
    as_json: Annotated[bool, _JSON] = False,
) -> None:
    """Show what the project's work used of each vendor (QTA-09), all missions or one."""
    view = run_with_client(
        config_dir,
        project=project,
        as_json=as_json,
        fn=lambda c: c.get_usage(mission=mission, range_=range_),
    )
    if as_json:
        echo_json(view)
        return
    print_usage(view)
