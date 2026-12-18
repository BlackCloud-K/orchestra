"""A delegate must not dispatch through Orchestra again (COOP-07, architecture 1.4, T-088).

The kernel starts every personal delegate with ``ORCHESTRA_DELEGATED=1``. In such a process the
``orchestra`` CLI and MCP server refuse every command and tool that would create a mission,
task, work order, background job or personal request; reading stays possible. The mark is a
guard against accidental recursion, not a security boundary.
"""

import os
from collections.abc import Mapping, Sequence

import typer

from orchestra.drivers.delegate_env import DELEGATED_ENV

DISPATCH_COMMANDS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("mission", "create"),
        ("mission", "activate"),
        ("mission", "reopen"),
        ("mission", "approve-proposal"),
        ("task", "dispatch"),
        ("task", "dispatch-batch"),
        ("task", "retry"),
        ("task", "review"),
        ("job", "start"),
        ("ask",),
    }
)
"""CLI command paths that start new work: a mission becoming active dispatches its ready
tasks, a retry or review is a new attempt or a new work order. ``ask`` submits a personal
request (T-093); its reading and stopping subcommands are in :data:`NON_DISPATCH_COMMANDS`."""

NON_DISPATCH_COMMANDS: frozenset[tuple[str, ...]] = frozenset(
    {("ask", "get"), ("ask", "cancel"), ("ask", "list")}
)
"""Paths under a dispatch command that start nothing: a delegate may still use them."""

DISPATCH_TOOLS: frozenset[str] = frozenset(
    {
        "task_dispatch",
        "task_dispatch_batch",
        "task_retry",
        "review_request",
        "mission_activate",
        "mission_reopen",
        "mission_propose",
        "ask",
    }
)
"""MCP tools that start new work (``mission_propose`` may create an active mission at once)."""


def is_delegated(env: Mapping[str, str]) -> bool:
    """Whether ``env`` marks a delegate: ``ORCHESTRA_DELEGATED`` set to anything but empty,
    ``0`` or ``false``."""
    value = env.get(DELEGATED_ENV, "").strip().lower()
    return value not in {"", "0", "false", "no"}


def dispatch_command(path: Sequence[str | None]) -> str | None:
    """``orchestra <path>`` as text if that command starts new work, else ``None``."""
    words = tuple(part for part in path if part)
    if words[:2] in NON_DISPATCH_COMMANDS:
        return None
    for size in range(len(words), 0, -1):
        if words[:size] in DISPATCH_COMMANDS:
            return " ".join(words[:size])
    return None


def cli_refusal(command: str) -> str:
    """The message a delegate gets for ``orchestra <command>``: the reason and the next step."""
    return (
        f"错误: 当前进程是被委托的接手方 ({DELEGATED_ENV}=1), 不能再通过 Orchestra 派发新工作 "
        f"(`orchestra {command}`), 以免递归委托.\n"
        "建议: 把这项工作交回发起方继续; 确需新派发时, 在未设置 "
        f"{DELEGATED_ENV} 的普通终端里运行该命令. 只读命令照常可用."
    )


def mcp_refusal(tool: str, env: Mapping[str, str]) -> str | None:
    """The error text for a dispatch tool called by a delegate, else ``None``."""
    if tool not in DISPATCH_TOOLS or not is_delegated(env):
        return None
    return (
        f"Refused '{tool}': this process is a delegate ({DELEGATED_ENV}=1), and a delegate must "
        "not dispatch new work through Orchestra (that would delegate recursively).\n"
        "Hint: finish the work yourself and report back, so the agent that delegated it can "
        "decide; or start the dispatch from an ordinary session without "
        f"{DELEGATED_ENV}. Read-only tools still work."
    )


def refuse_if_delegated(path: Sequence[str | None], env: Mapping[str, str] | None = None) -> None:
    """Exit with code 1 and :func:`cli_refusal` if ``path`` starts new work in a delegate.

    ``env`` defaults to this process's environment (read only)."""
    command = dispatch_command(path)
    if command is None or not is_delegated(os.environ if env is None else env):
        return
    typer.echo(cli_refusal(command), err=True)
    raise typer.Exit(code=1)
