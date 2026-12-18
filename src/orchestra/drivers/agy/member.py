"""Console V2 direct member adapter for agy (W4c, T-134, architecture 13.5).

Exposes :func:`create_member` conforming to
:class:`~orchestra.kernel.console.ports.MemberDriverFactory`.
Each member gets its own recoverable ``--gemini_dir`` (``gemini_dir_for(root, launch.member)``),
keeps user login and native permissions (no ``--dangerously-skip-permissions``, no
``--app-data-dir``), runs with a cleaned environment without ``ORCHESTRA_DELEGATED``, exposes at
most one ``orchestra`` MCP server, forwards ``session/request_permission`` to ``launch.approval``,
declines ``steer`` (returns ``False``), and emits a terminal event only once ``interrupt`` has
credible termination evidence.
"""

import os
from collections.abc import Collection, Mapping, Sequence
from pathlib import Path

from orchestra.drivers.agy.driver import (
    DEFAULT_EVENT_QUEUE_SIZE,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_SHUTDOWN_GRACE,
    DEFAULT_STARTUP_TIMEOUT,
    AgyDriver,
)
from orchestra.drivers.agy.errors import AgyDriverError
from orchestra.drivers.agy.launch import AgyCommand, KernelMcpServer, default_gemini_root
from orchestra.drivers.base import SessionSpec
from orchestra.drivers.delegate_env import delegate_server_env
from orchestra.drivers.winjob import JobObject
from orchestra.kernel.clock import Clock
from orchestra.kernel.console.ports import MemberLaunch, MemberSession
from orchestra.schemas.common import Vendor

__all__ = ["create_member"]


def create_member(
    launch: MemberLaunch,
    *,
    gemini_root: Path | None = None,
    clock: Clock | None = None,
    command: AgyCommand | None = None,
    job: JobObject | None = None,
    kernel_mcp: KernelMcpServer | None = None,
    extra_mcp: Sequence[KernelMcpServer] = (),
    allow_mcp_servers: Collection[str] = (),
    blocked_mcp_servers: Sequence[str] = (),
    base_env: Mapping[str, str] | None = None,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
    shutdown_grace: float = DEFAULT_SHUTDOWN_GRACE,
    event_queue_size: int = DEFAULT_EVENT_QUEUE_SIZE,
    gemini_home: Path | None = None,
    user_settings_file: Path | None = None,
) -> MemberSession:
    """Create a direct agy member driver and session spec (``ports.MemberDriverFactory``).

    Extra named configuration parameters:
    - ``gemini_root``: root directory for per-member ``--gemini_dir`` folders
      (default ``default_gemini_root() / "members"``).
    - ``clock``: injected clock for error classification (default ``SystemClock``).
    - ``command``: explicit ``agy`` executable prefix (default ``locate_agy()`` on start).
    - ``job``: shared Windows job object for child processes.
    - ``kernel_mcp``: the single personal ``orchestra`` MCP server definition to inject. It goes
      into ``mcpServers`` of ``session/new`` and ``session/load`` (so a resumed member keeps
      it); the member's own ``--gemini_dir`` loads no user-registered servers.
    - ``extra_mcp``: additional MCP servers; any entry sharing ``kernel_mcp.name`` is dropped so
      the server is visible only once.
    - ``allow_mcp_servers``: MCP server names allowed without prompting (default empty).
    - ``blocked_mcp_servers``: server names excluded from ``extra_mcp``.
    - ``base_env``: base environment mapping before stripping parent-agent and ``ORCHESTRA_*``
      variables (default ``os.environ``).
    - ``gemini_home``, ``user_settings_file`` (T-158): where the user's own agy settings are read
      from (default ``~/.gemini/antigravity-cli/settings.json``) so their deny and ask rules
      join a member's grant (``launch.grant``).
    - ``request_timeout``, ``startup_timeout``, ``shutdown_grace``, ``event_queue_size``:
      driver timeouts and event queue capacity.
    """
    if launch.vendor is not Vendor.AGY:
        raise AgyDriverError(
            f"agy create_member received vendor {launch.vendor!r}; expected 'agy'. "
            "Use the matching vendor's MemberDriverFactory."
        )
    root = gemini_root if gemini_root is not None else default_gemini_root() / "members"
    blocked = (
        tuple(blocked_mcp_servers)
        if kernel_mcp is None
        else (*blocked_mcp_servers, kernel_mcp.name)
    )
    driver = AgyDriver(
        gemini_root=root,
        clock=clock,
        command=command,
        job=job,
        kernel_mcp=kernel_mcp,
        extra_mcp=extra_mcp,
        skip_permissions=False,
        allow_mcp_servers=allow_mcp_servers,
        request_timeout=request_timeout,
        startup_timeout=startup_timeout,
        shutdown_grace=shutdown_grace,
        event_queue_size=event_queue_size,
        blocked_mcp_servers=blocked,
        delegate=False,
        member_mode=True,
        member_approval=launch.approval,
        grant=launch.grant,
        gemini_home=gemini_home,
        user_settings_file=user_settings_file,
    )
    env = delegate_server_env(os.environ if base_env is None else base_env)
    spec = SessionSpec(
        task=launch.member,
        worktree=launch.cwd,
        model=launch.model or "",
        effort=launch.effort,
        env=env,
    )
    return MemberSession(driver=driver, spec=spec)
