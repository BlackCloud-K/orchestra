"""Desktop console launcher: kernel discovery/startup, pywebview window, and pystray tray."""

from __future__ import annotations

import importlib
import logging
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, cast

import httpx
from pydantic import ValidationError

from orchestra.client import HealthResponse
from orchestra.desktop.bridge import (
    ConsoleBridge,
    attach_accent_handler,
    attach_notifier,
    attach_page_url,
    normalize_accent,
)
from orchestra.desktop.instance import (
    acquire_single_instance,
    bring_window_to_front,
    is_pid_alive,
    set_window_icon,
    window_title_for,
)
from orchestra.drivers.process import NO_WINDOW
from orchestra.kernel.config import default_config_dir, kernel_info_path
from orchestra.kernel.prefs import PrefsStore
from orchestra.schemas.api import API_PREFIX, KernelInfo

if TYPE_CHECKING:
    from PIL import Image

logger = logging.getLogger(__name__)

_DEFAULT_STARTUP_TIMEOUT_S = 30.0
_DEFAULT_POLL_INTERVAL_S = 0.25


class ConsoleError(Exception):
    """User-facing error with reason and next-step suggestion (NFR-20)."""

    def __init__(self, reason: str, hint: str) -> None:
        self.reason = reason
        self.hint = hint
        super().__init__(f"{reason}. 建议: {hint}")


class ProcessHandle(Protocol):
    """Minimal subprocess protocol for kernel lifecycle management and testing."""

    @property
    def pid(self) -> int: ...

    @property
    def returncode(self) -> int | None: ...

    def poll(self) -> int | None: ...
    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    def wait(self, timeout: float | None = None) -> int: ...


@dataclass(frozen=True, slots=True)
class KernelEndpoint:
    """Resolved local kernel endpoint and optional child process handle."""

    port: int
    token: str
    started_proc: ProcessHandle | None


def check_kernel_health(port: int, *, timeout: float = 1.5) -> bool:
    """Return True when ``GET /api/v1/health`` on ``127.0.0.1:<port>`` reports ``ok=True``."""
    url = f"http://127.0.0.1:{port}{API_PREFIX}/health"
    try:
        resp = httpx.get(url, timeout=timeout)
        if resp.status_code != 200:
            return False
        return HealthResponse.model_validate_json(resp.content).ok
    except (httpx.HTTPError, ValidationError, ValueError):
        return False


def read_running_kernel(
    project: Path,
    config_dir: Path,
    *,
    health_check: Callable[[int], bool] = check_kernel_health,
    pid_alive: Callable[[int], bool] = is_pid_alive,
) -> tuple[int, str] | None:
    """Return ``(port, token)`` if a healthy kernel for ``project`` is already running."""
    resolved_project = project.resolve()
    candidates = [kernel_info_path(config_dir, resolved_project), config_dir / "kernel.json"]
    info: KernelInfo | None = None
    for kernel_file in candidates:
        if not kernel_file.is_file():
            continue
        try:
            parsed = KernelInfo.model_validate_json(kernel_file.read_text(encoding="utf-8"))
        except (OSError, ValidationError, ValueError):
            continue
        if Path(parsed.project).resolve() == resolved_project:
            info = parsed
            break

    if info is None:
        return None

    if not pid_alive(info.pid) or not health_check(info.port):
        return None

    token_file = config_dir / "token"
    token = token_file.read_text(encoding="utf-8").strip() if token_file.is_file() else ""
    return (info.port, token) if token else None


def spawn_kernel_serve(project: Path, config_dir: Path) -> subprocess.Popen[bytes]:
    """Start ``orchestra serve`` in the background without opening a console window."""
    creationflags = NO_WINDOW
    if sys.platform == "win32":
        creationflags |= subprocess.CREATE_NEW_PROCESS_GROUP
    cmd = [
        sys.executable,
        "-c",
        "from orchestra.cli.main import app; app()",
        "serve",
        str(project),
        "--config-dir",
        str(config_dir),
    ]
    return subprocess.Popen(  # noqa: S603 - fixed argument list, no shell
        cmd,
        cwd=str(project),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creationflags,
    )


def stop_started_kernel(proc: ProcessHandle | None, *, timeout_s: float = 5.0) -> None:
    """Terminate a kernel subprocess started by this console; no-op when ``proc`` is ``None``."""
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            logger.warning("Timed out waiting for killed kernel process %s", proc.pid)
    except OSError:
        logger.debug("Failed to stop kernel process", exc_info=True)


def resolve_or_start_kernel(
    project: Path,
    config_dir: Path,
    *,
    timeout_s: float = _DEFAULT_STARTUP_TIMEOUT_S,
    poll_interval_s: float = _DEFAULT_POLL_INTERVAL_S,
    health_check: Callable[[int], bool] = check_kernel_health,
    pid_alive: Callable[[int], bool] = is_pid_alive,
    spawn_fn: Callable[[Path, Path], ProcessHandle] = spawn_kernel_serve,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> KernelEndpoint:
    """Attach to a running kernel for ``project``, or start one and wait until healthy."""
    existing = read_running_kernel(
        project,
        config_dir,
        health_check=health_check,
        pid_alive=pid_alive,
    )
    if existing is not None:
        port, token = existing
        return KernelEndpoint(port=port, token=token, started_proc=None)

    proc = spawn_fn(project, config_dir)
    deadline = monotonic_fn() + timeout_s
    while monotonic_fn() < deadline:
        if proc.poll() is not None:
            raise ConsoleError(
                f"后台启动内核失败 (退出码 {proc.returncode})",
                f"请查看日志 {config_dir / 'logs' / 'kernel.log'} 或手动运行 "
                f"`orchestra serve {project}` 排查.",
            )
        ready = read_running_kernel(
            project,
            config_dir,
            health_check=health_check,
            pid_alive=pid_alive,
        )
        if ready is not None:
            port, token = ready
            return KernelEndpoint(port=port, token=token, started_proc=proc)
        sleep_fn(poll_interval_s)

    stop_started_kernel(proc)
    raise ConsoleError(
        f"等待内核启动超时 ({timeout_s:.0f}s)",
        f"请检查端口或配置, 查看日志 {config_dir / 'logs' / 'kernel.log'}, "
        "或先手动运行 `orchestra serve` 再启动控制台.",
    )


ASSETS_DIR = Path(__file__).parent / "assets"


def tray_icon_path(accent: str) -> Path:
    """The tray PNG for ``accent`` (unknown names give ultramarine)."""
    return ASSETS_DIR / f"tray-{normalize_accent(accent)}.png"


def app_icon_path(accent: str) -> Path:
    """The window and taskbar ``.ico`` for ``accent`` (unknown names give ultramarine)."""
    return ASSETS_DIR / f"app-icon-{normalize_accent(accent)}.ico"


def read_accent(project: Path) -> str:
    """The accent saved in the project's console preferences; ultramarine when absent or unknown."""
    values = PrefsStore(project).read()  # unreadable files read as None
    return normalize_accent(values.get("accent") if values else None)


def load_tray_image(accent: str) -> Image.Image:
    """The tray icon image for ``accent``, read from the packaged PNG."""
    from PIL import Image  # noqa: PLC0415 - lazy import

    with Image.open(tray_icon_path(accent)) as source:
        return source.convert("RGBA")


def apply_window_icon_when_ready(
    title: str,
    accent: str,
    *,
    attempts: int = 40,
    delay_s: float = 0.25,
    set_icon: Callable[[str, Path], bool] = set_window_icon,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> bool:
    """Set the window icon once the window exists (it is created after the GUI loop starts)."""
    for _ in range(attempts):
        if set_icon(title, app_icon_path(accent)):
            return True
        sleep_fn(delay_s)
    logger.info("The window icon was not set: no window titled %r appeared", title)
    return False


class _Event(Protocol):
    """A pywebview event: handlers are added with ``+=``."""

    def __iadd__(self, handler: Callable[[], bool]) -> _Event: ...


class _WindowEvents(Protocol):
    closing: _Event


class _Window(Protocol):
    """The part of a pywebview window the launcher uses."""

    events: _WindowEvents

    def hide(self) -> None: ...
    def show(self) -> None: ...
    def destroy(self) -> None: ...
    def get_current_url(self) -> str | None: ...


class _WebviewModule(Protocol):
    settings: dict[str, object]

    def create_window(
        self,
        title: str,
        url: str,
        *,
        js_api: object,
        width: int,
        height: int,
        text_select: bool,
    ) -> _Window | None: ...

    def start(
        self, *, func: Callable[[], None] | None = None, debug: bool, private_mode: bool
    ) -> None: ...


class TrayIcon(Protocol):
    """The part of a pystray icon the launcher uses."""

    icon: object

    def run(self) -> None: ...
    def stop(self) -> None: ...
    def notify(self, message: str, title: str | None = None) -> None: ...


class _PystrayModule(Protocol):
    # pystray and pywebview ship no usable type stubs: they are loaded through importlib and
    # seen only through the Protocols above, so no suppression is needed at the call sites.
    Menu: Callable[..., object]
    MenuItem: Callable[..., object]
    Icon: Callable[..., TrayIcon]


def _run_window_and_tray(title: str, endpoint: KernelEndpoint, project: Path) -> TrayIcon:
    """Create the pywebview window and pystray icon, then run the UI event loop."""
    pystray = cast(_PystrayModule, importlib.import_module("pystray"))
    webview = cast(_WebviewModule, importlib.import_module("webview"))

    # Attachments are downloaded through the page; pywebview blocks downloads by default.
    webview.settings["ALLOW_DOWNLOADS"] = True
    bridge = ConsoleBridge(token=endpoint.token, port=endpoint.port)
    # ?desktop=1 tells the page to wait for the js_api bridge, which arrives after it loads.
    url = f"http://127.0.0.1:{endpoint.port}/?desktop=1"
    window = webview.create_window(
        title, url, js_api=bridge, width=1280, height=840, text_select=True
    )
    if window is None:
        raise ConsoleError(
            "无法创建桌面控制台窗口",
            "请检查 WebView2 运行时是否已安装, 或改用浏览器直接访问控制台地址.",
        )

    attach_page_url(bridge, window.get_current_url)

    exiting = threading.Event()

    def on_closing() -> bool:
        if exiting.is_set():
            return True
        window.hide()
        return False

    def on_show(_icon: object = None, _item: object = None) -> None:
        try:
            window.show()
            bring_window_to_front(title)
        except Exception:
            logger.debug("Failed to show console window", exc_info=True)

    def on_exit(tray_icon: TrayIcon, _item: object = None) -> None:
        exiting.set()
        try:
            tray_icon.stop()
        except Exception:
            logger.debug("Failed to stop tray icon", exc_info=True)
        try:
            window.destroy()
        except Exception:
            logger.debug("Failed to destroy window", exc_info=True)
        stop_started_kernel(endpoint.started_proc)

    accent = read_accent(project)

    def on_accent(name: str) -> None:
        """Swap the tray, window and taskbar icons when the page switches its accent."""
        try:
            icon.icon = load_tray_image(name)
        except Exception:
            logger.warning("Failed to update the tray icon for accent %s", name, exc_info=True)
        set_window_icon(title, app_icon_path(name))

    window.events.closing += on_closing
    menu = pystray.Menu(
        pystray.MenuItem("打开", on_show, default=True),
        pystray.MenuItem("退出", on_exit),
    )
    icon = pystray.Icon("Orchestra", load_tray_image(accent), title, menu=menu)
    attach_accent_handler(bridge, on_accent)
    attach_notifier(
        bridge,
        lambda n_title, n_body: icon.notify(n_body, n_title),
    )

    tray_thread = threading.Thread(
        target=icon.run,
        name="orchestra-tray",
        daemon=True,
    )
    tray_thread.start()

    def set_startup_icon() -> None:
        apply_window_icon_when_ready(title, accent)

    webview.start(func=set_startup_icon, debug=False, private_mode=False)
    exiting.set()
    return icon


def run_console(project: Path | None = None, config_dir: Path | None = None) -> int:
    """Launch the desktop console window and system tray for ``project``."""
    target = (project if project is not None else Path.cwd()).resolve()
    cfg = (config_dir if config_dir is not None else default_config_dir()).resolve()
    title = window_title_for(target)

    guard = acquire_single_instance(target)
    if guard is None:
        bring_window_to_front(title)
        return 0

    endpoint: KernelEndpoint | None = None
    icon: TrayIcon | None = None
    try:
        endpoint = resolve_or_start_kernel(target, cfg)
        icon = _run_window_and_tray(title, endpoint, target)
        return 0
    finally:
        if icon is not None:
            try:
                icon.stop()
            except Exception:
                logger.debug("Failed to stop tray icon on cleanup", exc_info=True)
        if endpoint is not None:
            stop_started_kernel(endpoint.started_proc)
        guard.release()
