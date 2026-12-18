"""Own the live effect and timer lifetimes for the local service."""

import asyncio
import logging
import os
import sys
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from orchestra.drivers.agy import AgyDriver
from orchestra.drivers.agy.launch import AgyCommand
from orchestra.drivers.base import Driver
from orchestra.drivers.claude import ClaudeDriver, LeanMode
from orchestra.drivers.claude.launch import ClaudeCommand
from orchestra.drivers.codex import CodexDriver
from orchestra.drivers.codex.errors import CodexNotFoundError
from orchestra.drivers.codex.launch import CodexCommand, locate_codex
from orchestra.drivers.fake import FakeDriver, demo_reply
from orchestra.kernel.brain_drivers import WORKTREE_DIR
from orchestra.kernel.clock import Clock
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.runner import EffectRunner
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.jobs import JobManager
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.quota import DriverQuotaReader
from orchestra.kernel.recovery import plan_recovery, record_recovery
from orchestra.kernel.timers import Timers
from orchestra.schemas.common import TaskId, Vendor

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class LiveServices:
    """What the running effects offer the HTTP API: reading a task's diff from git, and asking
    whether a task's running turn can take a steering note (INT-05, MCP-07)."""

    git: GitOps
    can_steer: Callable[[TaskId], bool]
    refresh_quota: Callable[[], Awaitable[None]] | None = None


def _codex_command(configured: str | None) -> CodexCommand | None:
    """The configured ``codex`` path as a launch command; a path that is not a file is kept
    as is, so the tasks routed to Codex fail with the spawn error instead of the kernel."""
    if configured is None:
        return None
    try:
        return locate_codex(explicit_path=configured)
    except CodexNotFoundError as exc:
        log.warning("%s", exc)
        return CodexCommand(argv=(configured,))


def build_real_drivers(
    state_root: Path, clock: Clock, commands: Mapping[Vendor, str | None] | None = None
) -> dict[Vendor, Driver]:
    """The vendor CLI drivers the service runs workers with (EXE-01..04).

    Constructing a driver starts nothing: each one finds its CLI when it opens the first session,
    so a vendor whose CLI is missing only fails the tasks routed to it, with the driver's own
    reason and next step. ``commands`` holds each vendor's ``vendors.<v>.command`` from
    config.yaml: a set path replaces the discovery on PATH. Executors run lean (EXE-08): Claude
    without user skills, plugins or MCP servers, Codex without the user's MCP servers.
    """
    configured = dict(commands or {})
    claude_path = configured.get(Vendor.CLAUDE)
    agy_path = configured.get(Vendor.AGY)
    return {
        Vendor.CODEX: CodexDriver(
            clock=clock,
            command=_codex_command(configured.get(Vendor.CODEX)),
            disable_user_mcp=True,
        ),
        Vendor.CLAUDE: ClaudeDriver(
            clock=clock,
            command=ClaudeCommand(argv=(claude_path,)) if claude_path else None,
            runtime_dir=state_root / "claude",
            lean=LeanMode(),
        ),
        Vendor.AGY: AgyDriver(
            gemini_root=state_root / "agy",
            clock=clock,
            command=AgyCommand(argv=(agy_path,)) if agy_path else None,
        ),
    }


async def _close_drivers(drivers: dict[Vendor, Driver]) -> None:
    for driver in drivers.values():
        close = getattr(driver, "aclose", None)
        if close is not None:
            await close()


@asynccontextmanager
async def live_effects(
    kernel: Kernel,
    project: Path,
    config_dir: Path,
    configs: LoadedConfigs,
    *,
    clock: Clock,
    fake_drivers: bool,
    real_drivers: bool = False,
    jobs: JobManager | None = None,
    models: ModelDirectory | None = None,
) -> AsyncGenerator[LiveServices]:
    plan = plan_recovery(kernel.state, kernel.events())
    recovered = await record_recovery(kernel, plan, max_auto=configs.global_config.retry.max_auto)
    # ADR-10: worktrees sit in a short path under %LOCALAPPDATA%, whatever the config dir.
    local_app = os.environ.get("LOCALAPPDATA") if sys.platform == "win32" else None
    root = Path(local_app) / "Orchestra" / WORKTREE_DIR if local_app else config_dir / WORKTREE_DIR
    drivers: dict[Vendor, Driver] = {}
    if fake_drivers:
        drivers = {vendor: FakeDriver((), vendor=vendor, default=demo_reply) for vendor in Vendor}
    elif real_drivers:
        commands = {v: c.command for v, c in configs.global_config.vendors.items()}
        drivers = build_real_drivers(root.parent, clock, commands)
    job_mgr = jobs if jobs is not None else JobManager(project)
    timers = Timers(kernel, clock=clock)
    git = GitOps(project, root)
    runner = EffectRunner(
        kernel,
        kernel,
        configs,
        git=git,
        drivers=drivers,
        clock=clock,
        timers=timers,
        resolved=plan.resolved,
        drivers_enabled=bool(drivers),
        quota_reader=DriverQuotaReader(drivers) if drivers else None,
        jobs=job_mgr,
        models=models,
    )
    async with asyncio.TaskGroup() as background:
        try:
            for name, deadline in plan.timers:
                timers.arm(name, deadline)
            if recovered is not None:
                await runner.on_event(recovered, kernel.state)
            await job_mgr.reattach_jobs(kernel)
            for trigger in plan.pending:
                await runner.on_event(trigger, kernel.state)
            runner.request_schedule()
            background.create_task(timers.run())
            yield LiveServices(
                git=git, can_steer=runner.can_steer, refresh_quota=runner.refresh_quota
            )
        finally:
            timers.stop()
            await job_mgr.close()
            await runner.close()
            if real_drivers and not fake_drivers:
                await _close_drivers(drivers)
