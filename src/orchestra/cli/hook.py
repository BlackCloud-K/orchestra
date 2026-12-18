"""``orchestra hook`` CLI subcommands for harness integration (MCP-06)."""

import json
import logging
import sys
import threading
from pathlib import Path
from typing import Annotated, Any, cast

import typer

from orchestra.cli.common import echo_utf8_piped, open_hook_client
from orchestra.cli.hook_notice import (
    Notice,
    compose,
    cursor_path,
    load_cursor,
    save_cursor,
)
from orchestra.client import KernelApiError, KernelClient, KernelNotRunningError
from orchestra.kernel.config import default_config_dir
from orchestra.schemas.api import UtteranceBody, UtteranceIgnored
from orchestra.schemas.common import Vendor

log = logging.getLogger(__name__)
EVENT_LIMIT = 200
NEWS_BUDGET_SECONDS = 1.5
"""The most the news check may add to the hook, however slow the kernel is."""


def _fetch_news(client: KernelClient, path: Path) -> Notice:
    status = client.status()
    cursor = load_cursor(path)
    events = client.list_events(after=cursor.seq, limit=EVENT_LIMIT) if cursor is not None else []
    return compose(status, events, cursor)


def _say_news(client: KernelClient, config_dir: Path | None, session_key: str) -> None:
    """Print what is new for this session (T-084, B6): at most three lines, nothing when there
    is no news. It never fails and never waits longer than :data:`NEWS_BUDGET_SECONDS`."""
    path = cursor_path(config_dir or default_config_dir(), session_key)
    found: list[Notice] = []

    def work() -> None:
        try:
            found.append(_fetch_news(client, path))
        except Exception:
            log.debug("could not read the news for the hook", exc_info=True)

    worker = threading.Thread(target=work, daemon=True)
    worker.start()
    worker.join(NEWS_BUDGET_SECONDS)
    if worker.is_alive() or not found:
        return
    notice = found[0]
    if notice.lines:
        echo_utf8_piped("\n".join(notice.lines))
    save_cursor(path, notice.cursor)


hook_app = typer.Typer(no_args_is_help=True, help="Harness hook commands.")


@hook_app.command("user-prompt")
def hook_user_prompt(
    harness: Annotated[
        Vendor,
        typer.Option("--harness", help="Calling harness: claude or codex."),
    ],
    config_dir: Annotated[
        Path | None,
        typer.Option("--config-dir", help="Kernel configuration directory."),
    ] = None,
    mission: Annotated[
        str | None,
        typer.Option(
            "--mission",
            "-m",
            help="Optional mission id (default: the session's own, else the only active one).",
        ),
    ] = None,
) -> None:
    """Record a verbatim user prompt from a harness hook without ever blocking input (MCP-06)."""
    if harness is Vendor.AGY:
        typer.echo("orchestra hook: agy has no hook mechanism", err=True)
        return

    raw_bytes = (
        sys.stdin.buffer.read()
        if hasattr(sys.stdin, "buffer")
        else sys.stdin.read().encode("utf-8")
    )
    # utf-8-sig: a PowerShell pipe prefixes a byte order mark that JSON does not allow.
    raw_text = raw_bytes.decode("utf-8-sig", errors="replace").strip()
    if not raw_text:
        typer.echo("orchestra hook: empty stdin payload", err=True)
        return

    try:
        loaded = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        typer.echo(f"orchestra hook: invalid JSON payload ({exc})", err=True)
        return

    if not isinstance(loaded, dict):
        typer.echo("orchestra hook: expected JSON object payload", err=True)
        return

    payload = cast("dict[str, Any]", loaded)
    session_key = payload.get("session_id")
    prompt = payload.get("prompt")
    if not isinstance(session_key, str) or not session_key.strip():
        typer.echo("orchestra hook: missing or empty 'session_id'", err=True)
        return
    if not isinstance(prompt, str) or not prompt:
        typer.echo("orchestra hook: missing or empty 'prompt'", err=True)
        return

    body = UtteranceBody(
        harness=harness,
        session_key=session_key.strip(),
        text=prompt,
        mission=mission,
    )
    try:
        with open_hook_client(
            config_dir,
            entry="cli",  # the channel; the harness is in the body (6.1)
            timeout=2.0,
        ) as client:
            answer = client.record_utterance(body)
            if harness is Vendor.CLAUDE and not isinstance(answer, UtteranceIgnored):
                _say_news(client, config_dir, body.session_key)
    except (KernelNotRunningError, KernelApiError) as exc:
        typer.echo(f"orchestra hook: {exc.reason}", err=True)
    except OSError as exc:
        typer.echo(f"orchestra hook: {exc}", err=True)
