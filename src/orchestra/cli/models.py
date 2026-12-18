"""``orchestra models``: the model directory and each vendor's default (T-092, COOP-19/20).

``orchestra models`` shows what ``ask_models`` shows. With the personal service running it asks
the service (which knows the quota); otherwise it builds the same directory from the
configuration, with every quota pool ``unknown``. Neither way starts a model.

``set-default`` and ``reset-default`` change one vendor's default for personal requests in
``<state>/ask-defaults.json``. Other vendors, the group chat's choices and the project routing
are not touched. A cautious (costly) model needs ``--confirm-cautious`` (ACC-10).
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import typer

from orchestra.cli.common import echo_json
from orchestra.client import PersonalConnection, PersonalServiceNotRunningError, connect_personal
from orchestra.kernel.config import (
    AskDefaultsError,
    ConfigError,
    default_config_dir,
    ensure_default_configs,
    load_ask_defaults,
    load_configs,
    personal_state_dir,
    save_ask_defaults,
)
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig
from orchestra.schemas.personal import (
    DefaultModelChoice,
    DirectoryModel,
    ModelDirectoryView,
    parse_target,
)

models_app = typer.Typer(
    help="The models you can ask, and each vendor's default.", invoke_without_command=True
)


def _default_connect(state: Path) -> PersonalConnection:
    return connect_personal(state_dir=state, timeout=10.0)


@dataclass
class ModelsDeps:
    connect: Callable[[Path], PersonalConnection] = _default_connect
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))


ConfigDirOption = Annotated[
    Path | None, typer.Option("--config-dir", help="Orchestra configuration directory.")
]
StateDirOption = Annotated[
    Path | None, typer.Option("--state-dir", help="State folder of the personal service.")
]


def _deps(ctx: typer.Context) -> ModelsDeps:
    obj = ctx.obj
    return obj if isinstance(obj, ModelsDeps) else ModelsDeps()


def _fail(reason: str, hint: str) -> typer.Exit:
    typer.echo(f"错误: {reason}\n建议: {hint}", err=True)
    return typer.Exit(code=1)


def _paths(config_dir: Path | None, state_dir: Path | None) -> tuple[Path, Path]:
    cfg = config_dir if config_dir is not None else default_config_dir()
    return cfg, (state_dir if state_dir is not None else personal_state_dir(cfg))


def _global_config(cfg: Path) -> GlobalConfig:
    try:
        ensure_default_configs(cfg)
        return load_configs(cfg).global_config
    except ConfigError as exc:
        lines = "\n".join(f"  - {issue.format_line()}" for issue in exc.issues)
        raise _fail(f"配置校验失败:\n{lines}", f"修复 {cfg} 下的配置后重试") from None


def read_directory(
    cfg: Path, state: Path, deps: ModelsDeps, vendor: Vendor | None = None
) -> tuple[ModelDirectoryView, bool]:
    """The directory, and whether the running service answered (else: from configuration)."""
    try:
        conn = deps.connect(state)
    except PersonalServiceNotRunningError:
        conn = None
    if conn is not None:
        try:
            return conn.client.model_directory(vendor), True
        finally:
            conn.client.close()
    from orchestra.kernel.api import personal_model_directory  # noqa: PLC0415 - heavy import

    config = _global_config(cfg)
    try:
        defaults = load_ask_defaults(state)
    except AskDefaultsError as exc:
        raise _fail(exc.reason, exc.hint) from None
    view = personal_model_directory(
        ModelDirectory(config),
        KernelState(),
        config.quota,
        defaults,
        now=deps.now(),
        only=vendor,
    )
    return view, False


def _vendor(text: str) -> Vendor:
    try:
        return parse_target(text)
    except ValueError as exc:
        raise _fail(str(exc), "厂商用 claude, codex, agy 或 gemini") from None


def format_directory(view: ModelDirectoryView, *, from_service: bool) -> str:
    pools = {p.id: p for p in view.pools}
    lines: list[str] = []
    if not from_service:
        lines.append(
            "个人服务未运行: 以下按配置列出, 额度未知 (`orchestra service start` 后可看额度)"
        )
    for vendor in view.vendors:
        pool = pools.get(vendor.pool)
        effort = f" · {vendor.default_effort}" if vendor.default_effort else ""
        lines.append(f"{vendor.vendor.value}  默认: {vendor.default_model or '(未设置)'}{effort}")
        if vendor.default_problem:
            lines.append(f"  注意: {vendor.default_problem}")
        if pool is not None:
            windows = ", ".join(
                f"{w.name} 剩 {w.remaining_percent:.0f}%"
                + (f" ({w.resets_at:%m-%d %H:%M} 重置)" if w.resets_at else "")
                for w in pool.windows
            )
            sampled = f", 读取于 {pool.sampled_at:%m-%d %H:%M}" if pool.sampled_at else ""
            lines.append(
                f"  额度池 {pool.id}: {pool.state}{sampled}{'; ' + windows if windows else ''}"
            )
        lines.extend(_model_line(m) for m in vendor.models)
        if vendor.list_error:
            lines.append(f"  ({vendor.list_error})")
    return "\n".join(lines)


def _model_line(model: DirectoryModel) -> str:
    marks = [m for m, on in (("默认", model.is_default), ("谨慎", model.cautious)) if on]
    if model.usable_now == "no":
        marks.append("不可用")
    mark = f" [{', '.join(marks)}]" if marks else ""
    traits = f" - {model.traits}" if model.traits else ""
    why = f" ({model.usable_reason})" if model.usable_now == "no" and model.usable_reason else ""
    return f"  - {model.key} ({model.id}){mark}{traits}{why}"


@models_app.callback()
def models_command(
    ctx: typer.Context,
    vendor: Annotated[str | None, typer.Option("--vendor", help="Only this vendor.")] = None,
    config_dir: ConfigDirOption = None,
    state_dir: StateDirOption = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """List models, defaults and quota pools (starts no model)."""
    if ctx.invoked_subcommand is not None:
        return
    cfg, state = _paths(config_dir, state_dir)
    only = _vendor(vendor) if vendor is not None else None
    view, from_service = read_directory(cfg, state, _deps(ctx), only)
    if as_json:
        echo_json(view)
    else:
        typer.echo(format_directory(view, from_service=from_service))


@models_app.command("set-default")
def set_default_command(  # noqa: PLR0917 - one parameter per CLI argument
    ctx: typer.Context,
    vendor: Annotated[str, typer.Argument(help="claude, codex, agy or gemini.")],
    model: Annotated[str, typer.Argument(help="A model key or id from `orchestra models`.")],
    confirm_cautious: Annotated[
        bool,
        typer.Option("--confirm-cautious", help="Confirm a cautious (costly) model."),
    ] = False,
    effort: Annotated[
        str | None,
        typer.Option(
            "--effort",
            help="Default thinking effort, one the model lists; left out, the CLI's own.",
        ),
    ] = None,
    config_dir: ConfigDirOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Set one vendor's default model for personal requests; other vendors are unchanged."""
    cfg, state = _paths(config_dir, state_dir)
    deps = _deps(ctx)
    target = _vendor(vendor)
    view, _from_service = read_directory(cfg, state, deps, target)
    listed = next((v for v in view.vendors if v.vendor is target), None)
    found = next(
        (m for m in (listed.models if listed else ()) if model in {m.key, m.id}),
        None,
    )
    if found is None:
        known = ", ".join(m.key for m in (listed.models if listed else ())) or "无"
        raise _fail(
            f"{target.value} 没有型号 '{model}'",
            f"可选: {known}; 用 `orchestra models --vendor {target.value}` 查看",
        )
    if found.cautious and not confirm_cautious:
        raise _fail(
            f"'{found.key}' 是谨慎型号 (费用高), 不会自动设为默认",
            f"确认要用它作为 {target.value} 的默认, 请加 --confirm-cautious 重新运行",
        )
    if effort is not None and effort not in found.efforts:
        known = ", ".join(found.efforts) or "无"
        raise _fail(
            f"'{found.key}' 没有思考强度 '{effort}'",
            f"可选: {known}; 不写 --effort 则用 CLI 自带默认",
        )
    try:
        defaults = load_ask_defaults(state)
        chosen = dict(defaults.default_models)
        chosen[target] = DefaultModelChoice(
            model=found.key, cautious_confirmed=found.cautious, effort=effort, set_at=deps.now()
        )
        save_ask_defaults(state, defaults.model_copy(update={"default_models": chosen}))
    except AskDefaultsError as exc:
        raise _fail(exc.reason, exc.hint) from None
    shown = f", 思考强度 {effort}" if effort is not None else ""
    typer.echo(f"{target.value} 的默认型号已设为 {found.key} ({found.id}){shown}; 其他厂商不变.")


@models_app.command("reset-default")
def reset_default_command(
    ctx: typer.Context,
    vendor: Annotated[str, typer.Argument(help="claude, codex, agy or gemini.")],
    config_dir: ConfigDirOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Forget one vendor's default model; it then uses the vendor's own default."""
    _cfg, state = _paths(config_dir, state_dir)
    del ctx
    target = _vendor(vendor)
    try:
        defaults = load_ask_defaults(state)
        chosen = dict(defaults.default_models)
        removed = chosen.pop(target, None)
        if removed is not None:
            save_ask_defaults(state, defaults.model_copy(update={"default_models": chosen}))
    except AskDefaultsError as exc:
        raise _fail(exc.reason, exc.hint) from None
    if removed is None:
        typer.echo(f"{target.value} 没有设置默认型号; 无需改动.")
    else:
        typer.echo(f"已清除 {target.value} 的默认型号 ({removed.model}); 其他厂商不变.")
