"""Background job CLI commands (``orchestra job start``, architecture.md 6.3)."""

import os
from pathlib import Path
from typing import Annotated

import typer

from orchestra.cli.common import echo_json, run_with_client

job_app = typer.Typer(no_args_is_help=True, help="Background job commands.")


@job_app.command("start")
def start_job(
    name: Annotated[str, typer.Option("--name", help="Short job name (letters, digits, _.-).")],
    cmd: Annotated[list[str], typer.Argument(help="Command and arguments to run after --.")],
    cwd: Annotated[
        Path | None,
        typer.Option("--cwd", help="Working directory (defaults to current working directory)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Output raw JSON.")] = False,
) -> None:
    """Hand a long-running command to the kernel as a background job (TSK-11)."""
    token = os.environ.get("ORCHESTRA_TASK_TOKEN", "").strip()
    if not token:
        typer.echo(
            "错误: 缺少环境变量 ORCHESTRA_TASK_TOKEN, 无法识别所属工单.\n"
            "建议: 请在由内核派发的工单工作区环境中运行 `orchestra job start`.",
            err=True,
        )
        raise typer.Exit(code=1)
    work_dir = (cwd if cwd is not None else Path.cwd()).resolve()
    receipt = run_with_client(
        config_dir,
        as_json=as_json,
        fn=lambda c: c.start_job(name, cmd, cwd=work_dir, task_token=token),
    )
    if as_json:
        echo_json(receipt)
        return
    typer.echo(f"已提交后台作业 (事件序号 {receipt.seq}, {receipt.id})")
