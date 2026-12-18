"""``orchestra ask``: personal requests from a terminal (T-093, COOP-08, architecture 6.2).

``orchestra ask --to codex "message"`` (or the message on stdin) submits a request to the running
personal service and waits for the result like the ``ask`` tool; ``--wait 0`` returns the id at
once; ``--continue Q-021`` continues that request's session (COOP-24). ``ask get``, ``ask
cancel`` and ``ask list`` read and stop requests. The terminal is an authenticated entry of the
user, so it sees every request, whichever entry submitted it, and its ``--cwd`` is not bounded
(the user typed it).

A delegate (``ORCHESTRA_DELEGATED=1``) is refused the submission only; reading and cancelling
stay possible.
"""

import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

import typer
from typer.core import TyperGroup

from orchestra.cli.common import echo_json
from orchestra.cli.guard import refuse_if_delegated
from orchestra.client import ClientError, PersonalConnection, connect_personal
from orchestra.kernel.config import default_config_dir, personal_state_dir
from orchestra.schemas.personal import (
    DEFAULT_WAIT_SECONDS,
    AskCancelRequest,
    AskGetRequest,
    AskItem,
    AskRequest,
    AskSummary,
    parse_target,
)

SUBMIT = "submit"


class _AskGroup(TyperGroup):
    """``orchestra ask ...`` without a known subcommand is ``orchestra ask submit ...``."""

    def parse_args(
        self, ctx: Any, args: list[str]
    ) -> list[str]:  # Any: typer vendors click privately
        if not args or (args[0] not in self.commands and args[0] not in ("--help", "-h")):
            args = [SUBMIT, *args]
        return super().parse_args(ctx, args)


ask_app = typer.Typer(
    cls=_AskGroup,
    help=(
        "Ask Claude, Codex or agy through the personal service: "
        '`orchestra ask --to codex "message"` (or the message on stdin; --wait 0 returns the '
        "id at once, --json prints JSON). Then get, cancel or list requests."
    ),
)


def _default_connect(state: Path) -> PersonalConnection:
    return connect_personal(state_dir=state, entry="cli", timeout=10.0)


def _read_stdin() -> str:
    return sys.stdin.read()


def _stdin_is_tty() -> bool:
    return sys.stdin.isatty()


@dataclass
class AskDeps:
    connect: Callable[[Path], PersonalConnection] = _default_connect
    read_stdin: Callable[[], str] = _read_stdin
    stdin_is_tty: Callable[[], bool] = _stdin_is_tty
    cwd: Callable[[], Path] = Path.cwd


def _deps(ctx: typer.Context) -> AskDeps:
    obj = ctx.find_root().obj
    return obj if isinstance(obj, AskDeps) else AskDeps()


StateDirOption = Annotated[
    Path | None, typer.Option("--state-dir", help="State folder of the personal service.")
]
JsonOption = Annotated[bool, typer.Option("--json", help="Print JSON.")]
WaitOption = Annotated[
    float,
    typer.Option(
        "--wait",
        min=0,
        help="Seconds to wait for the result (at most 55; 0 returns the id at once).",
    ),
]


@ask_app.callback()
def ask_group(ctx: typer.Context) -> None:
    # A delegate may not submit (T-093); get, cancel and list stay (no docstring: own help).
    refuse_if_delegated((ctx.info_name, ctx.invoked_subcommand))


def _fail(reason: str, hint: str) -> typer.Exit:
    typer.echo(f"错误: {reason}\n建议: {hint}", err=True)
    return typer.Exit(code=1)


def _state(state_dir: Path | None) -> Path:
    return state_dir if state_dir is not None else personal_state_dir(default_config_dir())


def _call[T](
    ctx: typer.Context, state_dir: Path | None, call: Callable[[PersonalConnection], T]
) -> T:
    deps = _deps(ctx)
    try:
        conn = deps.connect(_state(state_dir))
    except ClientError as exc:
        raise _fail(exc.reason, exc.hint) from None
    try:
        if "ask" not in conn.info.capabilities:
            raise _fail(
                "运行中的个人服务还不能处理请求 (版本较旧)",
                "更新 Orchestra 后重启个人服务: `orchestra service stop`, "
                "再 `orchestra service start`",
            )
        return call(conn)
    except ClientError as exc:
        raise _fail(exc.reason, exc.hint) from None
    finally:
        conn.client.close()


_KIND_NOTE: dict[str | None, str] = {
    "no_approval": " (后台无人可批准)",
    "policy": " (被规则拒绝或原因未报告)",
}


def _format_item(item: AskItem) -> list[str]:
    model = item.model.observed or item.model.resolved or item.model.requested or "默认"
    lines = [f"{item.id}  {item.target.value}  {item.status.value}  (型号: {model})"]
    if item.answer:
        lines.append(item.answer)
    lines.extend(f"  被拒: {d.action}{_KIND_NOTE.get(d.kind, '')}" for d in item.denied_actions)
    if item.reason:
        lines.append(f"  原因: {item.reason}")
    if item.hint:
        lines.append(f"  建议: {item.hint}")
    return lines


def _format_items(items: Sequence[AskItem]) -> str:
    return "\n\n".join("\n".join(_format_item(item)) for item in items)


def _format_summary(item: AskSummary) -> str:
    model = item.model.observed or item.model.resolved or item.model.requested or "默认"
    when = f"{item.accepted_at:%m-%d %H:%M}"
    extra = f"  {item.answer_chars} 字" if item.answer_chars else ""
    denied = f"  被拒 {item.denied_count} 项" if item.denied_count else ""
    return (
        f"{item.id}  {item.target.value:<6}  {item.status.value:<11}  {when}  {model}  "
        f"[{item.entry}]{extra}{denied}"
    )


@ask_app.command(SUBMIT, hidden=True)
def submit_command(  # noqa: PLR0917 - one parameter per CLI option
    ctx: typer.Context,
    prompt: Annotated[
        str | None, typer.Argument(help="The message; '-' or none reads it from stdin.")
    ] = None,
    to: Annotated[
        list[str] | None,
        typer.Option("--to", help="claude, codex, agy or gemini; give it twice for two targets."),
    ] = None,
    model: Annotated[str | None, typer.Option("--model", help="Model for one target.")] = None,
    effort: Annotated[str | None, typer.Option("--effort", help="Thinking effort.")] = None,
    cwd: Annotated[
        Path | None, typer.Option("--cwd", help="Working directory (default: this one).")
    ] = None,
    wait: WaitOption = DEFAULT_WAIT_SECONDS,
    key: Annotated[
        str | None, typer.Option("--key", help="Request key; reuse it to retry safely.")
    ] = None,
    continue_from: Annotated[
        str | None,
        typer.Option(
            "--continue",
            metavar="ID",
            help="Continue the session of this earlier request (same target, model, folder).",
        ),
    ] = None,
    state_dir: StateDirOption = None,
    as_json: JsonOption = False,
) -> None:
    """Submit a personal request and wait for its result."""
    deps = _deps(ctx)
    text = prompt
    if text is None or text == "-":
        if text is None and deps.stdin_is_tty():
            raise _fail(
                "没有给出消息",
                '把消息写在命令后面 (orchestra ask --to codex "...") 或从标准输入传入',
            )
        text = deps.read_stdin()
    if not text.strip():
        raise _fail("消息是空的", "写下要交给对方的消息")
    if not to and continue_from is None:
        raise _fail("没有指定对象", "用 --to claude, --to codex 或 --to agy 指定 (最多两个)")
    # A continuation keeps the earlier folder unless --cwd names one (it must be the same).
    folder = cwd if continue_from is not None else cwd or deps.cwd()
    try:
        targets = tuple(parse_target(t) for t in to or ())
        body: dict[str, Any] = {
            "prompt": text,
            "model": model,
            "effort": effort,
            "cwd": str(folder.resolve()) if folder is not None else None,
            "request_key": key,
            "wait_seconds": wait,
            "continue_from": continue_from,
        }
        if len(targets) == 1:
            body["target"] = targets[0]
        elif targets:
            body["targets"] = targets
        request = AskRequest.model_validate(body)
    except ValueError as exc:
        raise _fail(str(exc), "检查 --to、--model、--effort 与 --continue 的组合") from None
    result = _call(ctx, state_dir, lambda conn: conn.client.ask(request))
    if as_json:
        echo_json(result)
        return
    typer.echo(_format_items(result.items))
    if result.hint:
        typer.echo(f"\n{result.hint}")


@ask_app.command("get")
def get_command(  # noqa: PLR0917 - one parameter per CLI argument
    ctx: typer.Context,
    ids: Annotated[list[str], typer.Argument(help="One or more request ids (Q-...).")],
    wait: WaitOption = 0,
    until_all: Annotated[
        bool, typer.Option("--all", help="With several ids: wait until all are finished.")
    ] = False,
    state_dir: StateDirOption = None,
    as_json: JsonOption = False,
) -> None:
    """Show requests, waiting for them if asked."""
    try:
        request = AskGetRequest.model_validate(
            {"ids": ids, "until": "all" if until_all else "any", "wait_seconds": wait}
        )
    except ValueError as exc:
        raise _fail(str(exc), "请求号形如 Q-001") from None
    result = _call(ctx, state_dir, lambda conn: conn.client.ask_get(request))
    if as_json:
        echo_json(result)
        return
    typer.echo(_format_items(result.items))


@ask_app.command("cancel")
def cancel_command(
    ctx: typer.Context,
    ask_id: Annotated[str, typer.Argument(metavar="ID", help="The request id (Q-...).")],
    state_dir: StateDirOption = None,
    as_json: JsonOption = False,
) -> None:
    """Stop a request; files it wrote are kept."""
    try:
        request = AskCancelRequest(id=ask_id)
    except ValueError as exc:
        raise _fail(str(exc), "请求号形如 Q-001") from None
    result = _call(ctx, state_dir, lambda conn: conn.client.ask_cancel(request))
    if as_json:
        echo_json(result)
        return
    typer.echo("\n".join(_format_item(result.item)))
    if result.note:
        typer.echo(result.note)


@ask_app.command("list")
def list_command(
    ctx: typer.Context, state_dir: StateDirOption = None, as_json: JsonOption = False
) -> None:
    """List personal requests, newest first (no messages or answers)."""
    result = _call(ctx, state_dir, lambda conn: conn.client.ask_list())
    if as_json:
        echo_json(result)
        return
    if not result.items:
        typer.echo("还没有个人请求")
        return
    typer.echo("\n".join(_format_summary(item) for item in result.items))
