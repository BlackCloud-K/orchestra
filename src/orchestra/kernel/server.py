"""Entry point of the kernel's local HTTP service (``orchestra serve``, architecture.md 6.1).

``serve`` checks the configuration, takes the project's log lock, writes the access token and
``kernel.json`` into the config directory and serves :func:`orchestra.kernel.api.create_app`
on 127.0.0.1 until interrupted. :func:`run_kernel` is the same thing as a coroutine with a
stop event, for tests and for embedding.

The token file is private to the current user: on POSIX the file is created with mode 0600;
on Windows inheritance is removed and only the current user is granted access with ``icacls``
(if that fails, a warning is logged and the file keeps the profile directory's default ACL,
which on a normal Windows install is already limited to the user, SYSTEM and administrators).
"""

import asyncio
import contextlib
import json
import logging
import logging.handlers
import os
import re
import secrets
import socket
import subprocess
import sys
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from orchestra.drivers.base import Driver
from orchestra.drivers.process import NO_WINDOW
from orchestra.kernel.api import create_app
from orchestra.kernel.brain_drivers import (
    brain_policy,
    build_brain_drivers,
    fake_brain_drivers,
    project_branch,
    state_root,
)
from orchestra.kernel.brains import BrainHost
from orchestra.kernel.chat import ChatCommands
from orchestra.kernel.clock import Clock, SystemClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.config import (
    LoadedConfigs,
    kernel_info_path,
    load_configs,
    personal_state_dir,
)
from orchestra.kernel.console.api import ConsoleStreams
from orchestra.kernel.core import Kernel
from orchestra.kernel.desktop_notify import DesktopNotifier, Sender
from orchestra.kernel.jobs import JobManager
from orchestra.kernel.model_directory import ModelDirectory, cli_runner
from orchestra.kernel.stream import EventBroadcaster
from orchestra.kernel.tool_permissions import PermissionBroker
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import ChatMember

log = logging.getLogger(__name__)

HOST = "127.0.0.1"
TOKEN_FILE = "token"  # noqa: S105 - a file name, not a secret
GRACEFUL_SHUTDOWN_SECONDS = 3
"""How long uvicorn waits for open connections (event streams) before it cuts them off."""
KERNEL_INFO_FILE = "kernel.json"
LOG_DIR_NAME = "logs"
LOG_FILE_NAME = "kernel.log"
LOG_MAX_BYTES = 5 * 1024 * 1024
LOG_BACKUP_COUNT = 5
_TASK_ID_RE = re.compile(r"\b(T-\d{4,}(?:-[A-Za-z0-9-]+)?)\b")


class JsonLogFormatter(logging.Formatter):
    """Format log records as single-line JSON objects for ``kernel.log`` (OBS-02)."""

    def format(self, record: logging.LogRecord) -> str:
        message = record.getMessage()
        payload: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "module": record.name,
            "message": message,
        }
        task_id = getattr(record, "task_id", None) or getattr(record, "task", None)
        if not isinstance(task_id, str) or not task_id:
            match = _TASK_ID_RE.search(message)
            task_id = match.group(1) if match is not None else None
        if isinstance(task_id, str) and task_id:
            payload["task_id"] = task_id
        if record.exc_info is not None:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_kernel_logging(
    config_dir: Path,
    *,
    max_bytes: int = LOG_MAX_BYTES,
    backup_count: int = LOG_BACKUP_COUNT,
) -> logging.Handler:
    """Attach a rotating JSON-lines file handler under ``config_dir/logs/kernel.log``."""
    log_dir = config_dir / LOG_DIR_NAME
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = logging.handlers.RotatingFileHandler(
        log_dir / LOG_FILE_NAME,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    handler.setLevel(logging.INFO)
    handler.setFormatter(JsonLogFormatter())
    root = logging.getLogger("orchestra")
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    root.addHandler(handler)
    return handler


def restrict_to_current_user(path: Path) -> None:
    """Make ``path`` readable and writable by the current user only (best effort).

    On Windows ``/inheritance:r`` drops inherited entries only, so ``/reset`` first removes the
    ones set on the file itself (T-199)."""
    if sys.platform != "win32":
        path.chmod(0o600)
        return
    user = os.environ.get("USERNAME", "")
    domain = os.environ.get("USERDOMAIN", "")
    account = domain + "\\" + user if domain and user else user
    icacls = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "icacls.exe"
    try:
        for change in (("/reset",), ("/inheritance:r", "/grant:r", f"{account}:(F)")):
            subprocess.run(  # noqa: S603 - fixed argument list, no shell
                [str(icacls), str(path), *change],
                check=True,
                capture_output=True,
                creationflags=NO_WINDOW,
            )
    except (OSError, subprocess.CalledProcessError):
        log.warning(
            "could not restrict %s to the current user with icacls; check its permissions", path
        )


def load_or_create_token(config_dir: Path) -> str:
    """The access token in ``config_dir/token``; generated on first use (32 random bytes, hex)."""
    path = config_dir / TOKEN_FILE
    if path.is_file():
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    config_dir.mkdir(parents=True, exist_ok=True)
    token = secrets.token_hex(32)
    path.write_text(token + "\n", encoding="utf-8", newline="\n")
    restrict_to_current_user(path)
    return token


def _bind_socket(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind((HOST, port))
    except OSError as exc:
        sock.close()
        raise OSError(
            f"cannot listen on {HOST}:{port} ({exc}). Pick a free port, or use --port 0 to let "
            f"the system choose one"
        ) from exc
    return sock


def _bind_preferred_socket(preferred: int) -> socket.socket:
    """Bind the configured port; if it is taken, say so and bind a free one (T-160)."""
    if preferred == 0:
        return _bind_socket(0)
    try:
        return _bind_socket(preferred)
    except OSError as exc:
        log.warning(
            "port %d of the personal service is taken (%s); using a free port, so an old "
            "bookmark of the Console page will not work this time. Free the port or set "
            "console.port in config.yaml, then restart with `orchestra service stop` and "
            "`orchestra service start`",
            preferred,
            exc,
        )
        return _bind_socket(0)


def _write_kernel_info(path: Path, info: KernelInfo) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(info.model_dump_json() + "\n", encoding="utf-8", newline="\n")
    tmp.replace(path)


async def run_kernel(  # noqa: PLR0915 - one assembly of every part of the kernel
    project: Path | None,
    *,
    config_dir: Path,
    port: int | None = 0,
    clock: Clock | None = None,
    stop: asyncio.Event | None = None,
    on_ready: Callable[[KernelInfo], None] | None = None,
    fake_drivers: bool = False,
    real_drivers: bool = False,
    notify_sender: Sender | None = None,
    personal: bool = False,
    state_dir: Path | None = None,
) -> None:
    """Serve ``project`` until ``stop`` is set (or the process is interrupted).

    ``personal=True`` runs the personal kernel instead (COOP-10): ``project`` must be ``None``,
    the token, ``kernel.json``, logs and event log live in ``state_dir`` (default
    ``personal_state_dir(config_dir)``) and none of the project machinery is built. See
    :func:`_run_personal`.

    ``notify_sender`` shows the desktop notifications (T-084, ``notifications.desktop``); without
    one the kernel sends none.

    Raises :class:`orchestra.kernel.config.ConfigError` for an invalid configuration and
    :class:`orchestra.kernel.store.StoreLockedError` if another kernel runs on the project.
    """
    if personal:
        if project is not None:
            raise ValueError(
                "a personal kernel serves no project, so a project path must not be given; "
                "pass project=None, or use personal=False to serve the project"
            )
        await _run_personal(
            state_dir if state_dir is not None else personal_state_dir(config_dir),
            config_dir=config_dir,
            port=port,
            clock=clock,
            stop=stop,
            on_ready=on_ready,
            fake_drivers=fake_drivers,
            real_drivers=real_drivers,
        )
        return
    port = 0 if port is None else port
    if project is None:
        raise ValueError("a project kernel needs a project path; pass one, or use personal=True")
    from orchestra.kernel.effects.runtime import live_effects  # noqa: PLC0415

    configs = load_configs(config_dir)
    clock = clock or SystemClock()
    project = project.resolve()  # noqa: ASYNC240 - one-off, before serving
    log_handler = configure_kernel_logging(config_dir)
    kernel = Kernel.open(project, clock=clock)
    info_path = kernel_info_path(config_dir, project)
    info_path.parent.mkdir(parents=True, exist_ok=True)
    sock: socket.socket | None = None
    try:
        token = load_or_create_token(config_dir)
        sock = _bind_socket(port)
        actual = int(sock.getsockname()[1])
        jobs, directory = (
            JobManager(project),
            _model_directory(configs, fake=fake_drivers, real=real_drivers),
        )
        async with live_effects(
            kernel,
            project,
            config_dir,
            configs,
            clock=clock,
            fake_drivers=fake_drivers,
            real_drivers=real_drivers,
            jobs=jobs,
            models=directory,
        ) as live:
            chat, host, brain_drivers, broker = _chat_and_brains(
                kernel,
                live.can_steer,
                configs,
                config_dir,
                clock,
                directory=directory,
                fake=fake_drivers,
                real=real_drivers,
            )
            notifier = _desktop_notifier(kernel, configs, notify_sender)
            app = create_app(
                kernel,
                token,
                actual,
                jobs=jobs,
                git=live.git,
                can_steer=live.can_steer,
                wake_window=timedelta(seconds=configs.global_config.wake_batch_seconds),
                quota_config=configs.global_config.quota,
                default_reserve=configs.global_config.reserve_pct,
                refresh_quota=live.refresh_quota,
                chat_config=configs.global_config.chat,
                chat_commands=chat,
                brains=host,
                configs=configs,
                models=directory,
                permissions=broker,
            )
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    log_level="warning",
                    access_log=False,
                    log_config=None,
                    # Open event streams never end by themselves; without a limit uvicorn waits
                    # for them forever and the kernel cannot stop.
                    timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
                )
            )
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            stopper = asyncio.create_task(_stop_on(stop, server, app)) if stop is not None else None
            try:
                while not server.started and not serving.done():  # noqa: ASYNC110 - uvicorn has no event
                    await asyncio.sleep(0.01)
                if server.started:
                    info = KernelInfo(
                        port=actual, pid=os.getpid(), project=str(project), started_at=clock.now()
                    )
                    _write_kernel_info(info_path, info)
                    if on_ready is not None:
                        on_ready(info)
                    log.info("kernel for %s listening on %s:%d", project, HOST, actual)
                await asyncio.shield(serving)
            finally:
                server.should_exit = True
                if stopper is not None:
                    stopper.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stopper
                if not serving.done():
                    await serving
                await _close_brain_drivers(brain_drivers)
                if notifier is not None:
                    await notifier.drain()
    finally:
        with contextlib.suppress(OSError):
            info_path.unlink()
        if sock is not None:
            sock.close()
        await kernel.close()
        logging.getLogger("orchestra").removeHandler(log_handler)
        log_handler.close()


async def _run_personal(
    state: Path,
    *,
    config_dir: Path,
    port: int | None,
    clock: Clock | None,
    stop: asyncio.Event | None,
    on_ready: Callable[[KernelInfo], None] | None,
    fake_drivers: bool,
    real_drivers: bool,
) -> None:
    """The personal kernel: events, lock, timers, drivers and quota; nothing of a project.

    ``port=None`` means the configured ``console.port`` (T-160); when another program holds it
    the kernel logs why and takes a free port. An explicit port is never replaced.

    Everything it writes lives under ``state`` (``.orchestra/`` events, ``token``,
    ``kernel.json``, ``logs/``); the configuration is still read from ``config_dir``. It builds
    no git operations, job manager, effect runner, recovery or commander files, and serves only
    :data:`orchestra.kernel.api.PERSONAL_ROUTES`.
    """
    from orchestra.kernel.effects.personal import personal_effects  # noqa: PLC0415

    configs = load_configs(config_dir)
    clock = clock or SystemClock()
    state = state.resolve()  # noqa: ASYNC240 - one-off, before serving
    log_handler = configure_kernel_logging(state)
    kernel = Kernel.open(state, clock=clock)
    info_path = state / KERNEL_INFO_FILE
    sock: socket.socket | None = None
    try:
        token = load_or_create_token(state)
        sock = (
            _bind_preferred_socket(configs.global_config.console.port)
            if port is None
            else _bind_socket(port)
        )
        actual = int(sock.getsockname()[1])
        directory = _model_directory(configs, fake=fake_drivers, real=real_drivers)
        async with personal_effects(
            kernel,
            config_dir,
            configs,
            clock=clock,
            fake_drivers=fake_drivers,
            real_drivers=real_drivers,
            directory=directory,
        ) as services:
            app = create_app(
                kernel,
                token,
                actual,
                quota_config=configs.global_config.quota,
                default_reserve=configs.global_config.reserve_pct,
                refresh_quota=services.quota.refresh_now,
                asks=services.asks,
                chat_config=configs.global_config.chat,
                configs=configs,
                models=directory,
                personal=True,
                console=services.console,
            )
            server = uvicorn.Server(
                uvicorn.Config(
                    app,
                    log_level="warning",
                    access_log=False,
                    log_config=None,
                    timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS,
                )
            )
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            stopper = asyncio.create_task(_stop_on(stop, server, app)) if stop is not None else None
            try:
                while not server.started and not serving.done():  # noqa: ASYNC110 - uvicorn has no event
                    await asyncio.sleep(0.01)
                if server.started:
                    info = KernelInfo(
                        port=actual, pid=os.getpid(), project=str(state), started_at=clock.now()
                    )
                    _write_kernel_info(info_path, info)
                    if on_ready is not None:
                        on_ready(info)
                    log.info("personal kernel listening on %s:%d (state %s)", HOST, actual, state)
                await asyncio.shield(serving)
            finally:
                server.should_exit = True
                if stopper is not None:
                    stopper.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stopper
                if not serving.done():
                    await serving
    finally:
        with contextlib.suppress(OSError):
            info_path.unlink()
        if sock is not None:
            sock.close()
        await kernel.close()
        logging.getLogger("orchestra").removeHandler(log_handler)
        log_handler.close()


def _desktop_notifier(
    kernel: Kernel, configs: LoadedConfigs, sender: Sender | None
) -> DesktopNotifier | None:
    """The kernel's desktop notifier (T-084), subscribed to its events from now on; ``None``
    without a sender or when ``notifications.desktop`` is off."""
    if sender is None or not configs.global_config.notifications.desktop:
        return None
    notifier = DesktopNotifier(sender, first_seq=kernel.state.seq)
    kernel.subscribe(notifier.on_event)
    return notifier


def _model_directory(configs: LoadedConfigs, *, fake: bool, real: bool) -> ModelDirectory:
    """The models the vendors offer. They are read from the CLIs only when real drivers run
    (T-076): a kernel with scripted drivers never starts a real CLI, not even to list models."""
    vendors = configs.global_config.vendors
    runner = cli_runner({v: c.command for v, c in vendors.items()}) if real and not fake else None
    return ModelDirectory(configs.global_config, runner)


def _chat_and_brains(
    kernel: Kernel,
    can_steer: Callable[[str], bool],
    configs: LoadedConfigs,
    config_dir: Path,
    clock: Clock,
    *,
    directory: ModelDirectory,
    fake: bool,
    real: bool,
) -> tuple[ChatCommands, BrainHost | None, dict[ChatMember, Driver], PermissionBroker]:
    """The group chat, the host of Claude and Gemini in it (WP4.4) and the host's drivers:
    scripted ones for ``--fake``, the real CLIs for a normal run, no host when the chat is
    switched off or the kernel runs without drivers."""
    config = configs.global_config
    commands = Commands(kernel, can_steer=can_steer, configs=configs, models=directory)
    chat = ChatCommands(commands, config.chat)
    project = kernel.paths.events.parent.parent
    broker = PermissionBroker(
        commands,
        config.chat.permissions,
        brain_policy(project, state_root(config_dir), config.chat.permissions),
        branch_of=lambda: project_branch(project),
    )
    kernel.subscribe(broker.on_event)
    drivers: dict[ChatMember, Driver] = {}
    if config.chat.enabled and fake:
        drivers = fake_brain_drivers()
    elif config.chat.enabled and real:
        drivers = build_brain_drivers(
            state_root(config_dir),
            config_dir,
            clock,
            project_root=kernel.paths.events.parent.parent,
            permissions=config.chat.permissions,
            gemini_mcp_servers=config.chat.gemini_mcp_servers,
            codex_command=(
                config.vendors[Vendor.CODEX].command if Vendor.CODEX in config.vendors else None
            ),
        )
    if not drivers:
        return chat, None, drivers, broker
    host = BrainHost(
        chat,
        config=config,
        project=kernel.paths.events.parent.parent,
        drivers=drivers,
        stall_seconds=config.timeouts.stall_minutes * 60.0,
        models=directory,
        permissions=broker,
    )
    return chat, host, drivers, broker


async def _close_brain_drivers(drivers: dict[ChatMember, Driver]) -> None:
    for driver in drivers.values():
        close = getattr(driver, "aclose", None)
        if close is not None:
            await close()


async def _stop_on(stop: asyncio.Event, server: uvicorn.Server, app: FastAPI) -> None:
    await stop.wait()
    # End console streams first: uvicorn waits for open connections before shutting down.
    broadcaster = getattr(app.state, "broadcaster", None)
    if isinstance(broadcaster, EventBroadcaster):
        broadcaster.close()
    # The Console V2 conversation streams too (T-136); only the personal service has them.
    console_streams = getattr(app.state, "console_streams", None)
    if isinstance(console_streams, ConsoleStreams):
        console_streams.close()
    server.should_exit = True


def serve(
    project: Path | None,
    *,
    config_dir: Path,
    port: int | None = 0,
    fake_drivers: bool = False,
    real_drivers: bool = True,
    notify_sender: Sender | None = None,
    personal: bool = False,
    state_dir: Path | None = None,
) -> None:
    """Run the kernel for ``project`` until interrupted, listening on 127.0.0.1.

    ``port=0`` picks a free port. While running, ``config_dir/kernel.json`` holds the port
    (:class:`orchestra.schemas.api.KernelInfo`) and ``config_dir/token`` the access token.
    """
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(
            run_kernel(
                project,
                config_dir=config_dir,
                port=port,
                fake_drivers=fake_drivers,
                real_drivers=real_drivers and not fake_drivers,
                notify_sender=notify_sender,
                personal=personal,
                state_dir=state_dir,
            )
        )
