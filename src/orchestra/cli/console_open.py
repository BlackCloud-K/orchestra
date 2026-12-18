"""``orchestra chat``: open Console V2 in the default browser without pasting the token
(T-160).

The service is started first when it does not run (the same logic as ``service start``). The
page address carries the token only after ``#``: a browser never sends that part to a server, the
page trades it for a login cookie and erases it from the address bar. The token is never printed
or logged here.
"""

import webbrowser
from collections.abc import Callable
from pathlib import Path

import typer

from orchestra.cli.service import (
    ConfigDirOption,
    ServiceCommandError,
    ServiceDeps,
    StateDirOption,
    resolve_state,
    start_service,
)
from orchestra.kernel.config import ensure_default_configs

CONSOLE_PAGE = "/v2/app.html"
TOKEN_FILE = "token"  # noqa: S105 - a file name, not a secret

BrowserOpener = Callable[[str], None]


def open_in_browser(url: str) -> None:
    """Open ``url`` in the default browser. On Windows ``webbrowser`` hands it to the shell
    (``os.startfile``): no command-line parsing and no console window."""
    webbrowser.open(url)


def console_url(port: int, token: str) -> str:
    """The address that opens Console V2 and hands over ``token`` in the fragment."""
    return f"http://127.0.0.1:{port}{CONSOLE_PAGE}#token={token}"


def read_token(state: Path) -> str:
    path = state / TOKEN_FILE
    token = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
    if not token:
        raise ServiceCommandError(
            f"个人服务的访问令牌 {path} 不存在或为空",
            "重启个人服务 (`orchestra service stop`, 再 start)",
        )
    return token


def open_console(config_dir: Path, state: Path, deps: ServiceDeps, opener: BrowserOpener) -> int:
    """Start the service when needed, open the page, and return the port it listens on."""
    status = start_service(config_dir, state, deps)
    if status.port is None:
        raise ServiceCommandError("个人服务没有报告端口", "运行 `orchestra service status` 查看")
    if "console" not in status.capabilities:
        raise ServiceCommandError(
            "正在运行的个人服务没有启用 Console (它的功能列表里没有 console)",
            "检查 config.yaml 里 console.enabled 没有写成 false (删掉这一行即默认开启); "
            "再运行 `orchestra service stop` 和 `orchestra chat` 重启服务 "
            "(旧版本启动的服务也需要这样重启一次)",
        )
    opener(console_url(status.port, read_token(state)))
    return status.port


def chat_command(
    ctx: typer.Context,
    config_dir: ConfigDirOption = None,
    state_dir: StateDirOption = None,
) -> None:
    """Open the personal Console in the browser, starting the service first if needed."""
    cfg, state = resolve_state(config_dir, state_dir)
    obj = ctx.obj
    deps = obj if isinstance(obj, ServiceDeps) else ServiceDeps()
    try:
        ensure_default_configs(cfg)
        port = open_console(cfg, state, deps, open_in_browser)
    except ServiceCommandError as exc:
        typer.echo(f"错误: {exc.reason}\n建议: {exc.hint}", err=True)
        raise typer.Exit(code=1) from None
    except OSError as exc:
        typer.echo(
            f"错误: 无法启动个人服务或打开浏览器: {exc}\n"
            "建议: 在终端运行 `orchestra service start`, 再手动打开 "
            "http://127.0.0.1:<端口>/v2/app.html 并粘贴令牌",
            err=True,
        )
        raise typer.Exit(code=1) from None
    typer.echo(f"已在浏览器打开 Console: http://127.0.0.1:{port}{CONSOLE_PAGE} (令牌不显示)")
