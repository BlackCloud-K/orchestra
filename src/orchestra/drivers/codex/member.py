"""Codex direct-member adapter for Console V2 (W4b, T-133, architecture 13.5).

Provides :func:`create_member`, which satisfies
:class:`orchestra.kernel.console.ports.MemberDriverFactory`.
Each member gets its own ``codex app-server`` process rooted at ``launch.cwd``, without delegate or
engineering permissions, preserving the user's native approval and sandbox settings.
"""

from orchestra.drivers.base import SessionSpec
from orchestra.drivers.codex.driver import (
    DEFAULT_EVENT_QUEUE_SIZE,
    DEFAULT_REQUEST_TIMEOUT,
    DEFAULT_STARTUP_TIMEOUT,
    CodexDriver,
)
from orchestra.drivers.codex.launch import CodexCommand
from orchestra.drivers.codex.protocol import KernelMcpServer
from orchestra.drivers.winjob import JobObject
from orchestra.kernel.clock import Clock
from orchestra.kernel.console.ports import MemberDriverFactory, MemberLaunch, MemberSession
from orchestra.schemas.common import Vendor

__all__ = ["create_member"]


def create_member(
    launch: MemberLaunch,
    *,
    clock: Clock | None = None,
    command: CodexCommand | None = None,
    job: JobObject | None = None,
    request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    startup_timeout: float = DEFAULT_STARTUP_TIMEOUT,
    kernel_mcp: KernelMcpServer | None = None,
    mcp_grace: float = 0.0,
    event_queue_size: int = DEFAULT_EVENT_QUEUE_SIZE,
) -> MemberSession:
    """Build an isolated :class:`MemberSession` backed by its own ``codex app-server``.

    Extra explicit named configuration parameters (all optional with defaults):
    ``clock``, ``command``, ``job``, ``request_timeout``, ``startup_timeout``,
    ``kernel_mcp``, ``mcp_grace``, ``event_queue_size``.
    """
    if launch.vendor is not Vendor.CODEX:
        raise ValueError(
            f"Codex create_member cannot launch vendor {launch.vendor.value!r}. "
            "Use the matching vendor's MemberDriverFactory instead."
        )
    spec = SessionSpec(
        task=launch.member,
        worktree=launch.cwd,
        model=launch.model or "",
        effort=launch.effort,
    )
    driver = CodexDriver(
        clock=clock,
        command=command,
        job=job,
        request_timeout=request_timeout,
        startup_timeout=startup_timeout,
        kernel_mcp=kernel_mcp,
        server_cwd=launch.cwd,
        event_queue_size=event_queue_size,
        mcp_grace=mcp_grace,
        member_approval=launch.approval,
        grant=launch.grant if _needs_grant(launch) else None,
    )
    return MemberSession(driver=driver, spec=spec)


def _needs_grant(launch: MemberLaunch) -> bool:
    """Only a grant that changes the thread is passed (T-158): a ``manual`` member keeps the
    user's own Codex settings and reads the upload folder anyway, so it costs no
    ``config/read``."""
    grant = launch.grant
    return grant is not None and (grant.works or bool(grant.mcp_tools))


_FACTORY_CHECK: MemberDriverFactory = create_member
