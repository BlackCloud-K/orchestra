"""The personal kernel's effects (COOP-10, T-087): drivers, timers and the quota service.

A personal kernel serves no project, so it builds none of the project machinery: no git
operations, no job manager, no effect runner, no work-order recovery, no commander files.
It keeps the vendor drivers, the timers, the quota reads and (T-093) the personal request
queue, whose drivers are set up as delegates: each runs with the user's own permissions and
refuses what would need more. This is deliberately not a general assembly framework.
"""

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import sys
from collections.abc import AsyncGenerator, Callable, Collection, Coroutine, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from pathlib import Path

from orchestra.cli.plugin import resolve_orchestra_command, shell_free_path
from orchestra.drivers.agy import AgyDriver
from orchestra.drivers.agy.launch import AgyCommand
from orchestra.drivers.agy.member import create_member as create_agy_member
from orchestra.drivers.base import Driver, SessionSpec
from orchestra.drivers.claude import ClaudeDriver
from orchestra.drivers.claude.launch import ClaudeCommand, KernelMcpServer
from orchestra.drivers.claude.member import ClaudeMemberConfig
from orchestra.drivers.claude.member import create_member as create_claude_member
from orchestra.drivers.codex import CodexDriver
from orchestra.drivers.codex.errors import CodexNotFoundError
from orchestra.drivers.codex.launch import CodexCommand, locate_codex
from orchestra.drivers.codex.member import create_member as create_codex_member
from orchestra.drivers.codex.protocol import KernelMcpServer as CodexKernelMcpServer
from orchestra.drivers.delegate_env import delegate_env
from orchestra.drivers.fake import FakeDriver, Reply, demo_reply
from orchestra.drivers.preauth import delegate_grant, member_grant
from orchestra.drivers.winjob import JobObject, JobObjectError
from orchestra.kernel.clock import Clock
from orchestra.kernel.config import (
    LoadedConfigs,
    default_config_dir,
    load_ask_defaults,
    personal_state_dir,
)
from orchestra.kernel.console.api import ConsoleService, ConsoleStreams, close_quietly
from orchestra.kernel.console.approvals import ConsoleApprovalBroker
from orchestra.kernel.console.commands import ConsoleCommandService
from orchestra.kernel.console.history import HISTORY_DIR
from orchestra.kernel.console.ports import (
    ApprovalBroker,
    ConsoleParts,
    MemberDriverFactory,
    MemberLaunch,
    MemberSession,
)
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.kernel.console.store import CONSOLE_DIR, ConsoleStore, console_store
from orchestra.kernel.console.titles import (
    TITLE_VENDORS,
    DriverTitleRunner,
    TitleRunner,
    TitleService,
)
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.effects.quota import QuotaEffects
from orchestra.kernel.effects.runtime import build_real_drivers
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.quota import DriverQuotaReader
from orchestra.kernel.reducers.console import parent_for
from orchestra.kernel.reducers.state import KernelState
from orchestra.kernel.timers import Timers
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConsoleConfig, DelegatePermissionsConfig
from orchestra.schemas.console import AskParent, ConversationPatch
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.personal import AskSource

log = logging.getLogger(__name__)

ORCHESTRA_SERVER = "orchestra"
"""The MCP server every delegate is cut off from (with Claude's plugin alias), COOP-07."""


@dataclass(frozen=True, slots=True)
class PersonalServices:
    """What the personal effects offer the HTTP API: the quota refresh, the request queue and
    (T-136) Console V2 when ``console.enabled`` is on."""

    quota: QuotaEffects
    asks: AskService
    console: ConsoleService | None = None


# ---------------------------------------------------------------------------- Console V2 (W6)

BrokerFactory = Callable[[Kernel, ConsoleStore, Clock, asyncio.Lock, int], ApprovalBroker]
"""Builds the approval broker: ``(sink, bodies, clock, write_lock, approval_minutes)``."""

NO_DRIVERS_REASON = "这个服务没有启动任何驱动 (--no-drivers), 不能直接对话"


def default_broker(
    sink: Kernel, bodies: ConsoleStore, clock: Clock, lock: asyncio.Lock, minutes: int
) -> ApprovalBroker:
    """W7's broker, sharing the console's write lock (its ``shutdown`` runs at stop)."""
    return ConsoleApprovalBroker(sink, bodies, clock, write_lock=lock, approval_minutes=minutes)


def fake_member_reply(spec: SessionSpec) -> Reply:
    """What a fake member answers (``--fake-drivers``): a short text naming the member."""
    return Reply(f"fake answer from {spec.task}", model="fake-model")


def fake_member_factories() -> dict[Vendor, MemberDriverFactory]:
    """Scripted members for ``--fake-drivers``: one fake driver per vendor, so native session
    ids stay unique across members (a binding is refused when two members share one)."""
    shared = {vendor: FakeDriver((), vendor=vendor, default=fake_member_reply) for vendor in Vendor}

    def factory_for(vendor: Vendor) -> MemberDriverFactory:
        def create(launch: MemberLaunch) -> MemberSession:
            driver = shared[vendor]
            driver.attach_approval(launch.member, launch.approval)
            spec = SessionSpec(
                task=launch.member,
                worktree=launch.cwd,
                model=launch.model or "",
                effort=launch.effort,
            )
            return MemberSession(driver=driver, spec=spec)

        return create

    return {vendor: factory_for(vendor) for vendor in Vendor}


def fake_title_reply(spec: SessionSpec) -> Reply:
    """What a fake namer answers (``--fake-drivers``): a fixed short title."""
    return Reply("Fake title", model="fake-model")


def title_vendor_usable(
    state: Callable[[], KernelState], clock: Clock, vendors: Collection[Vendor]
) -> Callable[[Vendor], bool]:
    """Whether a vendor can name a conversation now: it is one of ``vendors`` (has a driver) and
    its pool is not paused (T-168)."""

    def usable(vendor: Vendor) -> bool:
        if vendor not in vendors:
            return False
        pool = state().vendors.get(vendor)
        return pool is None or pool.paused_until is None or pool.paused_until <= clock.now()

    return usable


def member_default_model(
    state_dir: Path, vendor: Vendor, directory: ModelDirectory | None = None
) -> str | None:
    """The model a console member runs when it names none (T-165): the vendor's default in
    ``ask-defaults.json``, the same one asks use; ``None`` leaves the CLI's own default.

    The file stores the directory's key (``luna``), which only Orchestra knows: with a
    ``directory`` it is resolved to the model id the CLI wants, as an ask does (T-174). A key
    the directory no longer knows is logged and leaves the CLI's own default, so the turn still
    runs. Without a ``directory`` the stored name is returned as it is."""
    choice = load_ask_defaults(state_dir).default_models.get(vendor)
    if choice is None:
        return None
    if directory is None:
        return choice.model
    option = directory.option(vendor, choice.model)
    if option is None:
        log.warning(
            "the default model '%s' of %s is not among its models now; the member runs on the "
            "CLI's own default. Set another on the models page or with "
            "`orchestra models set-default %s <model>`",
            choice.model,
            vendor.value,
            vendor.value,
        )
        return None
    return option.id


def member_default_effort(
    state_dir: Path, vendor: Vendor, model: str | None, directory: ModelDirectory | None
) -> str | None:
    """The default thinking effort of ``vendor`` (T-174) for a member that names none, when the
    ``model`` it runs supports it; otherwise ``None`` (the model's or the CLI's own)."""
    choice = load_ask_defaults(state_dir).default_models.get(vendor)
    if choice is None or choice.effort is None or directory is None:
        return None
    return directory.usable_effort(vendor, model, choice.effort)


def own_orchestra_command() -> str:
    """The ``orchestra`` program of the installation this service runs from: the console script
    next to the running interpreter, written for any shell (forward slashes, no quotes). A bare
    name on PATH could be another installation, so it is only the last resort."""
    name = "orchestra.exe" if os.name == "nt" else "orchestra"
    own = Path(sys.executable).with_name(name)
    return shell_free_path(own) if own.is_file() else resolve_orchestra_command()


def member_mcp_server(
    vendor: Vendor, command: str, config_dir: Path, state_dir: Path
) -> KernelMcpServer:
    """The one ``orchestra`` MCP entry a console member of ``vendor`` gets (13.5): the personal
    proxy of THIS service (its configuration and state directories written out), so the
    member's ``ask`` lands here and ``parent_for`` can bind it to the member. Never the
    engineering entry, never the user's global registration."""
    return KernelMcpServer(
        name=ORCHESTRA_SERVER,
        command=command,
        args=(
            "mcp",
            "--personal",
            "--harness",
            vendor.value,
            "--config-dir",
            str(config_dir),
            "--state-dir",
            str(state_dir),
        ),
        # Claude Code defers MCP tools behind ToolSearch unless the server says otherwise.
        always_load=vendor is Vendor.CLAUDE,
    )


ORCHESTRA_FILES: tuple[str, ...] = (
    "config.yaml",
    "routing.yaml",
    "setup.json",
    "token",
    "kernel.json",
)
"""Orchestra's own files, kept write-protected even before they exist."""


def protected_around(folders: Sequence[Path], cwd: Path) -> tuple[Path, ...]:
    """``folders`` to write-protect for a member working in ``cwd`` (T-158).

    A member's chat folder lies inside Orchestra's own folder (``<config>/chats/<c>``), and a
    folder rule cannot carve out an exception. So a folder that holds ``cwd`` is replaced by
    every entry beside the path down to ``cwd`` (read now), plus Orchestra's own file names:
    ``config.yaml``, the token, the state folder and other chats stay protected, the member's
    own folder does not. Folders that do not hold ``cwd`` are kept whole."""
    out: list[Path] = []
    for folder in folders:
        if not cwd.is_relative_to(folder) or cwd == folder:
            out.append(folder)
            continue
        out += [folder / name for name in ORCHESTRA_FILES]
        level = folder
        for part in cwd.relative_to(folder).parts:
            try:
                out += [e for e in level.iterdir() if e.name.lower() != part.lower()]
            except OSError as exc:
                log.warning("could not list %s for a member's grant: %s", level, exc)
            level = level / part
    return tuple(dict.fromkeys(out))


def real_member_factories(
    clock: Clock,
    commands: Mapping[Vendor, str | None],
    *,
    job: JobObject | None,
    runtime_dir: Path,
    config_dir: Path,
    state_dir: Path,
    orchestra_command: str | None = None,
    permissions: DelegatePermissionsConfig | None = None,
    home: Path | None = None,
) -> dict[Vendor, MemberDriverFactory]:
    """The W4 adapters on the real CLIs. Codex and agy members share ``job`` (closed at
    shutdown, ending every member process); each Claude member has its own driver, closed at
    shutdown, with its session files under ``runtime_dir``. Every member gets this service's own
    ``orchestra`` entry (:func:`member_mcp_server`, session or thread level, no user file is
    written), whatever the user registered globally (13.5).

    T-158: each launch carries its approval ``mode``; the factory turns it into the member's
    grant (:func:`~orchestra.drivers.preauth.member_grant`) from ``permissions`` (the delegates'
    pre-authorization, default ``extended``) and ``home``: ``manual`` only reads the upload
    folder (``<state_dir>/console/uploads``) and the history folder (``.../history``) without
    asking, ``auto`` adds the delegate grant and the four personal tools.
    Orchestra's configuration and state folders stay write-protected."""
    config = permissions if permissions is not None else DelegatePermissionsConfig()
    user_home = home if home is not None else Path.home()
    uploads_dir = state_dir / CONSOLE_DIR / "uploads"
    history_dir = state_dir / CONSOLE_DIR / HISTORY_DIR

    def granted(launch: MemberLaunch) -> MemberLaunch:
        grant = member_grant(
            launch.mode,
            config,
            home=user_home,
            cwd=launch.cwd,
            uploads_dir=uploads_dir,
            history_dir=history_dir,
            orchestra_dirs=protected_around((config_dir, state_dir), launch.cwd),
        )
        return replace(launch, grant=grant)

    def entry(vendor: Vendor) -> KernelMcpServer:
        return member_mcp_server(
            vendor, orchestra_command or own_orchestra_command(), config_dir, state_dir
        )

    codex = _codex_command(commands.get(Vendor.CODEX))
    agy_path = commands.get(Vendor.AGY)
    agy = AgyCommand(argv=(agy_path,)) if agy_path else None
    claude_path = commands.get(Vendor.CLAUDE)
    claude = ClaudeMemberConfig(
        command=ClaudeCommand(argv=(claude_path,)) if claude_path else None,
        runtime_dir=runtime_dir,
        clock=clock,
        personal_mcp=entry(Vendor.CLAUDE),
    )

    def codex_member(launch: MemberLaunch) -> MemberSession:
        mcp = entry(Vendor.CODEX)
        server = CodexKernelMcpServer(name=mcp.name, command=mcp.command, args=mcp.args)
        return create_codex_member(
            granted(launch), clock=clock, command=codex, job=job, kernel_mcp=server
        )

    def agy_member(launch: MemberLaunch) -> MemberSession:
        return create_agy_member(
            granted(launch), clock=clock, command=agy, job=job, kernel_mcp=entry(Vendor.AGY)
        )

    def claude_member(launch: MemberLaunch) -> MemberSession:
        return create_claude_member(granted(launch), claude)

    return {Vendor.CODEX: codex_member, Vendor.AGY: agy_member, Vendor.CLAUDE: claude_member}


@dataclass(slots=True)
class MemberDrivers:
    """The member factory W3 calls: picks the vendor's adapter, refuses a vendor without one
    (W3 then ends the turn as ``open_failed`` with this reason), and keeps every driver it
    handed out so shutdown can end them (W3 closes sessions, never drivers)."""

    factories: Mapping[Vendor, MemberDriverFactory]
    unavailable: Mapping[Vendor, str]
    created: list[Driver] = field(default_factory=list[Driver])

    def __call__(self, launch: MemberLaunch) -> MemberSession:
        factory = self.factories.get(launch.vendor)
        if factory is None:
            reason = self.unavailable.get(
                launch.vendor, f"no direct member adapter for {launch.vendor.value}"
            )
            raise RuntimeError(f"{reason}. Use another vendor for this member")
        session = factory(launch)
        if all(session.driver is not d for d in self.created):
            self.created.append(session.driver)
        return session

    async def aclose(self) -> None:
        for driver in self.created:
            close = getattr(driver, "aclose", None)
            if close is None:
                continue
            try:
                await close()
            except Exception:
                log.warning("closing a console member driver failed", exc_info=True)
        self.created.clear()


def console_chats_root(config_dir: Path, state_dir: Path) -> Path:
    """Where a conversation without a project works (13.6): next to, never inside, the state
    directory so a member's folder never holds the token.

    The daily service (the default state directory) keeps ``%LOCALAPPDATA%\\Orchestra\\chats``,
    so the folders of its existing conversations stay where they are. Any other state directory
    (a preview, a test run, a second install) gets its own ``chats-<name>-<hash>`` folder beside
    it (T-184): conversation numbers start at ``C-0001`` in every instance, and two instances
    must not share a working folder."""
    local_app = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    root = Path(local_app) / "Orchestra" if local_app else config_dir
    if (
        state_dir.resolve() == personal_state_dir(config_dir).resolve()
        and config_dir.resolve() == default_config_dir().resolve()
    ):
        return root / "chats"
    resolved = state_dir.resolve()
    digest = hashlib.sha256(str(resolved).casefold().encode("utf-8")).hexdigest()[:8]
    label = re.sub(r"[^A-Za-z0-9_-]+", "-", resolved.parent.name or resolved.name).strip("-")
    return root / f"chats-{label[:24] or 'state'}-{digest}"


@asynccontextmanager
async def console_assembly(
    kernel: Kernel,
    config: ConsoleConfig,
    *,
    clock: Clock,
    state_dir: Path,
    chats_root: Path,
    drivers: MemberDrivers,
    broker_factory: BrokerFactory | None = None,
    streams: ConsoleStreams | None = None,
    directory: ModelDirectory | None = None,
    title_runner: TitleRunner | None = None,
    title_vendors: Collection[Vendor] = TITLE_VENDORS,
) -> AsyncGenerator[ConsoleService]:
    """Assemble Console V2 from W2 (store, commands, views), W3 (session host), the member
    adapters and W7 (approvals) as ``ports.ConsoleParts`` (W6, 13.5).

    Start: the restart record (``SessionHost.recover``: approvals cancelled, turns
    interrupted, no driver called) is written before anything is served. Stop, each step
    even if an earlier one failed: streams end, hand-offs are cancelled (``commands.aclose``),
    open approvals are cancelled and waiting questions refused (the broker's ``shutdown``),
    sessions close and are recorded (``host.close``), then every member driver is closed."""
    lock = asyncio.Lock()
    store = console_store(state_dir)
    hub = streams if streams is not None else ConsoleStreams()
    build_broker = broker_factory if broker_factory is not None else default_broker
    broker = build_broker(kernel, store, clock, lock, config.approval_minutes)
    views = ConsoleViews(kernel, store, clock, unavailable=drivers.unavailable)
    host = ConsoleSessionHost(
        kernel,
        store,
        clock,
        driver_factory=drivers,
        chats_root=chats_root,
        approvals=broker,
        config=config,
        write_lock=lock,
        on_stream=hub.publish,
        history_dir=state_dir / CONSOLE_DIR / HISTORY_DIR,
        default_model=lambda vendor: member_default_model(state_dir, vendor, directory),
        default_effort=lambda vendor, model: member_default_effort(
            state_dir, vendor, model, directory
        ),
    )

    async def rename(conversation: str, title: str, expect: str | None) -> None:
        await commands.patch_conversation(
            conversation, ConversationPatch(title=title), expect_title=expect
        )

    titles = (
        TitleService(
            kernel,
            store,
            directory,
            runner=title_runner,
            rename=rename,
            usable=title_vendor_usable(lambda: kernel.state, clock, title_vendors),
        )
        if directory is not None and title_runner is not None
        else None
    )
    commands = ConsoleCommandService(
        kernel,
        store,
        clock,
        views=views,
        chats_root=chats_root,
        host=host,
        write_lock=lock,
        on_first_message=titles.auto if titles is not None else None,
    )

    def resolve_parent(source: AskSource) -> AskParent | None:
        return parent_for(kernel.state, source)

    parts = ConsoleParts(
        commands=commands,
        queries=views,
        bodies=store,
        host=host,
        broker=broker,
        resolve_parent=resolve_parent,
        titles=titles,
    )
    async with contextlib.AsyncExitStack() as stop:
        # Run last-in first-out: streams, hand-offs, approvals, sessions, drivers.
        stop.push_async_callback(drivers.aclose)
        stop.push_async_callback(host.close)
        stop.push_async_callback(close_quietly, broker)
        stop.push_async_callback(commands.aclose)
        stop.callback(hub.close)
        await host.recover()
        yield ConsoleService(parts=parts, streams=hub, state=lambda: kernel.state)


def fake_delegate_reply(spec: SessionSpec) -> Reply:
    """What a fake delegate answers (``--fake-drivers``): a short text naming the request."""
    return Reply(f"fake answer for {spec.task}", model="fake-model")


def _codex_command(configured: str | None) -> CodexCommand | None:
    if configured is None:
        return None
    try:
        return locate_codex(explicit_path=configured)
    except CodexNotFoundError as exc:
        log.warning("%s", exc)
        return CodexCommand(argv=(configured,))


def build_delegate_drivers(
    state_root: Path,
    clock: Clock,
    commands: Mapping[Vendor, str | None],
    *,
    permissions: DelegatePermissionsConfig | None = None,
    home: Path | None = None,
    orchestra_dirs: Sequence[Path] = (),
) -> dict[Vendor, Driver]:
    """The three drivers personal requests run on (T-093, architecture 3.10): the user's own
    configuration, permission mode and tools, minus Orchestra's own MCP server; whatever needs
    a further grant is refused and recorded, never asked for. Constructing them starts
    nothing.

    ``permissions`` (T-105, COOP-16): the user's pre-authorization, applied by every driver on
    every start and resume through its own session-level settings; ``None`` adds none.
    ``home`` (default: the user's home) locates the vendor folders a delegate must not write
    and agy's home; ``orchestra_dirs`` are Orchestra's configuration and state folders, also
    closed to writes. The agy settings live in ``<state_root>/delegates/agy/app``."""
    claude_path = commands.get(Vendor.CLAUDE)
    agy_path = commands.get(Vendor.AGY)
    grant = None
    user_home = home
    if permissions is not None and permissions.level != "off":
        user_home = home if home is not None else Path.home()
        grant = delegate_grant(permissions, home=user_home, orchestra_dirs=orchestra_dirs)
    return {
        Vendor.CODEX: CodexDriver(
            clock=clock,
            command=_codex_command(commands.get(Vendor.CODEX)),
            delegate=True,
            block_orchestra_mcp=True,
            grant=grant,
        ),
        Vendor.CLAUDE: ClaudeDriver(
            clock=clock,
            command=ClaudeCommand(argv=(claude_path,)) if claude_path else None,
            runtime_dir=state_root / "delegates" / "claude",
            skip_permissions=False,
            permission_prompts="none",
            blocked_mcp_servers=(ORCHESTRA_SERVER,),
            session_jobs=True,
            grant=grant,
        ),
        Vendor.AGY: AgyDriver(
            gemini_root=state_root / "delegates" / "agy",
            clock=clock,
            command=AgyCommand(argv=(agy_path,)) if agy_path else None,
            skip_permissions=False,
            delegate=True,
            grant=grant,
            app_data_dir=state_root / "delegates" / "agy" / "app",
            gemini_home=user_home / ".gemini" if user_home is not None else None,
        ),
    }


async def _finish_on_cancel[T](operation: Coroutine[object, object, T]) -> T:
    """Let a started commit finish even if the caller is cancelled."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


@asynccontextmanager
async def personal_effects(
    kernel: Kernel,
    config_dir: Path,
    configs: LoadedConfigs,
    *,
    clock: Clock,
    fake_drivers: bool,
    real_drivers: bool = False,
    directory: ModelDirectory | None = None,
    member_drivers: MemberDrivers | None = None,
    broker_factory: BrokerFactory | None = None,
    chats_root: Path | None = None,
    title_runner: TitleRunner | None = None,
) -> AsyncGenerator[PersonalServices]:
    """Run the quota service and the request queue of a personal kernel and yield them.

    The quota is read through the usual drivers; requests run on separate delegate drivers
    (:func:`build_delegate_drivers`), whose processes end when the service stops (COOP-22).

    With ``console.enabled`` (T-136) it also assembles Console V2 (:func:`console_assembly`)
    and lets the request queue attribute a member's ``ask`` to its turn (13.6). Off, nothing of
    the console is built and the queue is unchanged. ``member_drivers``, ``broker_factory`` and
    ``chats_root`` replace the defaults (tests: the scripted parts and a temporary folder);
    ``title_runner`` replaces the one-shot call that names conversations (T-168).
    """
    console_config = configs.global_config.console
    async with contextlib.AsyncExitStack() as stack:
        console: ConsoleService | None = None
        if console_config.enabled:
            # Entered first, left last: the members stop after the request queue.
            console = await stack.enter_async_context(
                _console_for(
                    kernel,
                    config_dir,
                    configs,
                    console_config,
                    clock=clock,
                    fake_drivers=fake_drivers,
                    real_drivers=real_drivers,
                    member_drivers=member_drivers,
                    broker_factory=broker_factory,
                    chats_root=chats_root,
                    directory=directory,
                    title_runner=title_runner,
                )
            )
        yield await stack.enter_async_context(
            _personal_services(
                kernel,
                config_dir,
                configs,
                clock=clock,
                fake_drivers=fake_drivers,
                real_drivers=real_drivers,
                directory=directory,
                console=console,
            )
        )


def _title_drivers(
    state_dir: Path,
    clock: Clock,
    commands: Mapping[Vendor, str | None],
    *,
    fake_drivers: bool,
    real_drivers: bool,
) -> dict[Vendor, Driver]:
    """The drivers that name conversations (T-168): scripted for ``--fake-drivers``, the real
    CLIs under ``<state>/titles`` for a normal run, none without drivers."""
    if fake_drivers:
        return {v: FakeDriver((), vendor=v, default=fake_title_reply) for v in TITLE_VENDORS}
    if real_drivers:
        return build_real_drivers(state_dir / "titles", clock, commands)
    return {}


@asynccontextmanager
async def _console_for(
    kernel: Kernel,
    config_dir: Path,
    configs: LoadedConfigs,
    config: ConsoleConfig,
    *,
    clock: Clock,
    fake_drivers: bool,
    real_drivers: bool,
    member_drivers: MemberDrivers | None,
    broker_factory: BrokerFactory | None,
    chats_root: Path | None,
    directory: ModelDirectory | None,
    title_runner: TitleRunner | None,
) -> AsyncGenerator[ConsoleService]:
    """Console V2 with the member adapters this run allows: scripted ones for
    ``--fake-drivers``, the real CLIs (one shared Job Object) for a normal run, none without
    drivers (every member reads as unavailable)."""
    job: JobObject | None = None
    state_dir = kernel.paths.events.parent.parent
    commands = {v: c.command for v, c in configs.global_config.vendors.items()}
    drivers = member_drivers
    if drivers is None:
        if fake_drivers:
            drivers = MemberDrivers(fake_member_factories(), {})
        elif real_drivers:
            try:
                job = JobObject()
            except JobObjectError as exc:
                log.warning("console members run without a shared job object: %s", exc)
            factories = real_member_factories(
                clock,
                commands,
                job=job,
                runtime_dir=state_dir / "members" / "claude",
                config_dir=config_dir,
                state_dir=state_dir,
                permissions=configs.global_config.delegates.permissions,
            )
            drivers = MemberDrivers(factories, {})
        else:
            drivers = MemberDrivers({}, dict.fromkeys(Vendor, NO_DRIVERS_REASON))
    # The one-shot namer (T-168): its own drivers under <state>/titles, closed at the end.
    title_drivers: dict[Vendor, Driver] = {}
    title_vendors: Collection[Vendor] = TITLE_VENDORS
    if title_runner is None:
        title_drivers = _title_drivers(
            state_dir, clock, commands, fake_drivers=fake_drivers, real_drivers=real_drivers
        )
        if title_drivers:
            title_runner = DriverTitleRunner(title_drivers)
            title_vendors = frozenset(title_drivers)
    try:
        async with console_assembly(
            kernel,
            config,
            clock=clock,
            state_dir=state_dir,
            chats_root=chats_root
            if chats_root is not None
            else console_chats_root(config_dir, state_dir),
            drivers=drivers,
            broker_factory=broker_factory,
            directory=directory if directory is not None else ModelDirectory(configs.global_config),
            title_runner=title_runner,
            title_vendors=title_vendors,
        ) as console:
            yield console
    finally:
        for title_driver in title_drivers.values():
            close = getattr(title_driver, "aclose", None)
            if close is not None:
                await close()
        if job is not None:
            job.close()


@asynccontextmanager
async def _personal_services(
    kernel: Kernel,
    config_dir: Path,
    configs: LoadedConfigs,
    *,
    clock: Clock,
    fake_drivers: bool,
    real_drivers: bool,
    directory: ModelDirectory | None,
    console: ConsoleService | None,
) -> AsyncGenerator[PersonalServices]:
    """The quota service and the request queue (unchanged by T-136 but for ``console``)."""
    drivers: dict[Vendor, Driver] = {}
    delegates: dict[Vendor, Driver] = {}
    state_dir = kernel.paths.events.parent.parent
    if fake_drivers:
        drivers = {vendor: FakeDriver((), vendor=vendor, default=demo_reply) for vendor in Vendor}
        delegates = {
            vendor: FakeDriver((), vendor=vendor, default=fake_delegate_reply) for vendor in Vendor
        }
    elif real_drivers:
        local_app = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
        state_root = Path(local_app) / "Orchestra" if local_app else config_dir
        commands = {v: c.command for v, c in configs.global_config.vendors.items()}
        drivers = build_real_drivers(state_root, clock, commands)
        delegates = build_delegate_drivers(
            state_dir,
            clock,
            commands,
            permissions=configs.global_config.delegates.permissions,
            home=Path.home(),
            orchestra_dirs=(config_dir, state_dir, state_root),
        )
    timers = Timers(kernel, clock=clock)

    async def commit(draft: EventDraft) -> Event:
        return await _finish_on_cancel(kernel.emit(draft))

    quota = QuotaEffects(
        kernel,
        configs,
        reader=DriverQuotaReader(drivers) if drivers else None,
        timers=timers,
        clock=clock,
        commit=commit,
        resolved=set(),
    )
    if console is not None and isinstance(console.parts.host, ConsoleSessionHost):
        console.parts.host.set_ensure_quota(quota.ensure_fresh)

    asks = AskService(
        kernel,
        delegates,
        state_dir=state_dir,
        clock=clock,
        concurrency=configs.global_config.concurrency,
        # The user's own environment minus the parent agent's marks, plus the delegate mark;
        # read once here and handed to every session, never written back (COOP-07).
        env=delegate_env(os.environ),
        default_cwd=Path.home(),
        # Folders the user allowed besides the caller's own (COOP-16): an MCP caller may name them.
        extra_dirs=configs.global_config.delegates.permissions.extra_dirs,
        directory=directory,
        max_runtime=timedelta(minutes=configs.global_config.timeouts.task_max_minutes),
        # Console V2 (13.6): an MCP ask from a member's session names its turn; off: none.
        resolve_parent=console.parts.resolve_parent if console is not None else None,
        ensure_quota=quota.ensure_fresh,
    )

    if console is not None and isinstance(console.parts.commands, ConsoleCommandService):
        # T-181: a result a caller is inside ask / ask_get for is left to that call.
        console.parts.commands.set_awaited_probe(asks.is_awaited)

    async def on_event(event: Event, state: KernelState) -> None:
        quota.on_event(event)
        await asks.on_event(event, state)

    kernel.subscribe(on_event)
    await asks.recover()
    async with asyncio.TaskGroup() as background:
        queue = background.create_task(asks.run())
        try:
            background.create_task(timers.run())
            yield PersonalServices(quota=quota, asks=asks, console=console)
        finally:
            queue.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await queue
            timers.stop()
            await quota.close()
            if real_drivers and not fake_drivers:
                for driver in (*drivers.values(), *delegates.values()):
                    close = getattr(driver, "aclose", None)
                    if close is not None:
                        await close()
