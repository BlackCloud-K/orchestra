"""Shared helpers for CLI commands talking to the kernel HTTP API."""

import json
import sys
from collections.abc import Callable
from pathlib import Path

import typer
from pydantic import BaseModel

from orchestra.client import KernelApiError, KernelClient, KernelNotRunningError
from orchestra.schemas.api import Receipt


def open_client(config_dir: Path | None, *, project: Path | None = None) -> KernelClient:
    """Open a :class:`KernelClient` from ``config_dir`` (overrideable in tests)."""
    return KernelClient.from_config_dir(config_dir, project=project, entry="cli")


def open_hook_client(
    config_dir: Path | None,
    *,
    entry: str,
    timeout: float = 2.0,
) -> KernelClient:
    """Open a short-timeout :class:`KernelClient` for harness hooks."""
    return KernelClient.from_config_dir(config_dir, entry=entry, timeout=timeout)


def echo_utf8_piped(text: str) -> None:
    """Write ``text`` as UTF-8 when stdout is not a TTY, else fall back to ``typer.echo``."""
    try:
        is_tty = sys.stdout.isatty()
    except OSError:
        is_tty = False
    if not is_tty:
        buf = getattr(sys.stdout, "buffer", None)
        if buf is not None:
            buf.write((text + "\n").encode("utf-8"))
            buf.flush()
            return
    typer.echo(text)


def echo_json(payload: object) -> None:
    """Print ``payload`` (Pydantic model or JSON-serializable object) as formatted JSON."""
    if isinstance(payload, BaseModel):
        typer.echo(payload.model_dump_json(indent=2))
        return
    typer.echo(json.dumps(payload, indent=2, ensure_ascii=False))


def run_with_client[ResultT](
    config_dir: Path | None,
    *,
    as_json: bool,
    fn: Callable[[KernelClient], ResultT],
    english_errors: bool = False,
    project: Path | None = None,
) -> ResultT:
    """Execute ``fn(client)`` and translate client/API errors into clean CLI exits."""
    try:
        client = (
            open_client(config_dir, project=project)
            if project is not None
            else open_client(config_dir)
        )
        with client:
            return fn(client)
    except KernelNotRunningError as exc:
        if as_json:
            echo_json({"code": "kernel_not_running", "reason": exc.reason, "hint": exc.hint})
        elif english_errors:
            typer.echo(f"Error: {exc.reason}\nHint: {exc.hint}", err=True)
        else:
            typer.echo(f"错误: {exc.reason}\n建议: {exc.hint}", err=True)
        raise typer.Exit(code=1) from None
    except KernelApiError as exc:
        if as_json:
            echo_json(exc.error)
        elif english_errors:
            typer.echo(
                f"Error ({exc.error.code}): {exc.error.reason}\nHint: {exc.error.hint}", err=True
            )
        else:
            typer.echo(
                f"错误 ({exc.error.code}): {exc.error.reason}\n建议: {exc.error.hint}", err=True
            )
        raise typer.Exit(code=1) from None


def echo_receipt(receipt: Receipt, *, label: str, as_json: bool) -> None:
    """Print a command receipt as JSON or a concise Chinese summary."""
    if as_json:
        echo_json(receipt)
        return
    typer.echo(f"{label}成功 (seq={receipt.seq}, event={receipt.type.value}, id={receipt.id})")
