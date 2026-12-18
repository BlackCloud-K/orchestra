"""``orchestra console`` CLI command (WP4.1)."""

from pathlib import Path
from typing import Annotated

import typer

from orchestra.desktop.launcher import ConsoleError, run_console


def console_command(
    project: Annotated[
        Path | None,
        typer.Argument(help="Project root directory (defaults to current working directory)."),
    ] = None,
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
) -> None:
    """Open the Orchestra desktop console window for a project."""
    try:
        code = run_console(project=project, config_dir=config_dir)
    except ConsoleError as exc:
        typer.echo(f"错误: {exc.reason}", err=True)
        typer.echo(f"建议: {exc.hint}", err=True)
        raise typer.Exit(code=1) from None
    if code != 0:
        raise typer.Exit(code=code)
