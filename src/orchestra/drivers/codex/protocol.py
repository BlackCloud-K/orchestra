"""Codex app-server wire models and request builders (WP2.2).

The shapes follow the official schema exported by ``codex app-server generate-json-schema``
(Codex CLI 0.174.0) and the M0 recordings. Only the requests, responses and notifications the
driver uses are modelled.

These models deliberately do NOT inherit :class:`orchestra.schemas.common.FrozenModel`: that
base rejects unknown fields, but Codex adds fields in every release and a new field must never
break a running kernel. They ignore unknown fields instead. They are immutable.
"""

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import cast

from pydantic import BaseModel, ConfigDict, JsonValue
from pydantic.alias_generators import to_camel

from orchestra.drivers.base import SessionSpec, TurnInput
from orchestra.drivers.preauth import CodexGrant
from orchestra.schemas.common import FrozenModel

APPROVAL_POLICY = "never"
SANDBOX_MODE = "workspace-write"
MCP_APPROVAL_MODE = "approve"
BRAIN_APPROVAL_POLICY = "untrusted"
DELEGATE_APPROVAL_POLICY = "on-request"
"""A personal delegate (T-093): Codex asks before what its sandbox does not allow, and every
such request is declined, so the delegate keeps to what the user already granted."""
BRAIN_APPROVALS_REVIEWER = "user"
BRAIN_SANDBOX_MODE = "danger-full-access"

JsonObject = dict[str, JsonValue]


class ProtocolModel(BaseModel):
    """Base for wire models: camelCase aliases, unknown fields ignored, immutable."""

    model_config = ConfigDict(
        frozen=True, extra="ignore", alias_generator=to_camel, populate_by_name=True
    )


class RateLimitWindow(ProtocolModel):
    used_percent: int
    window_duration_mins: int | None = None
    resets_at: int | None = None


class RateLimitSnapshot(ProtocolModel):
    primary: RateLimitWindow | None = None
    secondary: RateLimitWindow | None = None
    rate_limit_reached_type: str | None = None


class RateLimitsResult(ProtocolModel):
    rate_limits: RateLimitSnapshot


class TokenBreakdown(ProtocolModel):
    input_tokens: int = 0
    cached_input_tokens: int = 0
    output_tokens: int = 0


class ThreadTokenUsage(ProtocolModel):
    last: TokenBreakdown
    total: TokenBreakdown


class TurnError(ProtocolModel):
    message: str = ""
    codex_error_info: JsonValue = None
    additional_details: str | None = None


class ThreadItem(ProtocolModel):
    """A thread item; every field except ``type`` exists only for some item types."""

    type: str
    id: str = ""
    text: str | None = None
    phase: str | None = None
    command: str | None = None
    status: str | None = None
    exit_code: int | None = None
    server: str | None = None
    tool: str | None = None
    query: str | None = None
    error: JsonValue = None
    changes: list[JsonValue] | None = None


class Turn(ProtocolModel):
    id: str
    status: str = "inProgress"
    error: TurnError | None = None
    items: list[ThreadItem] = []


class Thread(ProtocolModel):
    id: str


class ThreadReadThread(ProtocolModel):
    id: str
    model: str | None = None


class ThreadReadResult(ProtocolModel):
    """Response of ``thread/read``: the model the thread ran its last turn with (COOP-23)."""

    thread: ThreadReadThread


class ThreadResult(ProtocolModel):
    """Response of ``thread/start`` and ``thread/resume``."""

    thread: Thread
    instruction_sources: list[str] = []


class TurnResult(ProtocolModel):
    """Response of ``turn/start``."""

    turn: Turn


class TurnNotice(ProtocolModel):
    """Params of ``turn/started`` and ``turn/completed``."""

    thread_id: str
    turn: Turn


class ItemNotice(ProtocolModel):
    """Params of ``item/started`` and ``item/completed``."""

    thread_id: str
    turn_id: str
    item: ThreadItem


class DeltaNotice(ProtocolModel):
    """Params of ``item/agentMessage/delta``."""

    thread_id: str
    turn_id: str
    item_id: str = ""
    delta: str = ""


class TokenUsageNotice(ProtocolModel):
    """Params of ``thread/tokenUsage/updated``."""

    thread_id: str
    turn_id: str
    token_usage: ThreadTokenUsage


class LimitsNotice(ProtocolModel):
    """Params of ``account/rateLimits/updated``."""

    rate_limits: RateLimitSnapshot


class ErrorNotice(ProtocolModel):
    """Params of the ``error`` notification; ``will_retry`` means Codex retries by itself."""

    thread_id: str
    turn_id: str
    error: TurnError
    will_retry: bool = False


class McpStartupNotice(ProtocolModel):
    """Params of ``mcpServer/startupStatus/updated``."""

    thread_id: str | None = None
    name: str
    status: str = ""


class KernelMcpServer(FrozenModel):
    """The kernel's MCP server, enabled for every executor thread (EXE-08, EXE-10)."""

    name: str = "orchestra"
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = {}


def _json_strings(values: Sequence[str]) -> list[JsonValue]:
    return list(values)


def mcp_config(
    kernel: KernelMcpServer | None,
    disabled: Sequence[str],
    approved: Sequence[str] = (),
    env: Mapping[str, str] | None = None,
    *,
    approve_kernel: bool = True,
) -> dict[str, JsonValue] | None:
    """Per-thread ``config`` override: kernel MCP pre-approved, other servers switched off.
    ``approved`` names servers of the user's Codex config whose tools need no approval (T-084;
    only the approval mode is set, the rest of the entry stays as the user wrote it).
    ``env`` (the session's own variables, T-088) is added to the kernel server's ``env``: a
    thread-level ``env`` reaches the MCP child whatever the app-server's environment (T-086 X3).
    ``approve_kernel=False`` (member mode, T-133) keeps Codex's native MCP approval behaviour.

    Not verified against a real app-server: M0 passed the same keys as ``-c`` command line
    overrides (``mcp_servers.<name>.command`` / ``.args`` / ``.default_tools_approval_mode``),
    which is the same dotted config; the ``thread/start`` ``config`` object is the nested form
    and ``enabled = false`` is the documented per-server switch. To be confirmed by the live
    contract test.
    """
    servers: JsonObject = {name: {"enabled": False} for name in disabled}
    for name in approved:
        servers[name] = {"default_tools_approval_mode": MCP_APPROVAL_MODE}
    if kernel is not None:
        entry: JsonObject = {
            "command": kernel.command,
            "args": _json_strings(kernel.args),
            "enabled": True,
        }
        if approve_kernel:
            entry["default_tools_approval_mode"] = MCP_APPROVAL_MODE
        server_env = {**kernel.env, **(env or {})}
        if server_env:
            entry["env"] = dict(server_env)
        servers[kernel.name] = entry
    if not servers:
        return None
    return {"mcp_servers": servers}


def thread_params(
    spec: SessionSpec,
    *,
    kernel: KernelMcpServer | None,
    disabled: Sequence[str],
    brain: bool = False,
    approved: Sequence[str] = (),
    delegate: bool = False,
    grant: CodexGrant | None = None,
    member: bool = False,
) -> JsonObject:
    """Params shared by ``thread/start`` and ``thread/resume`` (EXE-02, EXE-08, EXE-10).

    ``brain``: the thread of a chat brain (T-083). Codex asks the kernel (``untrusted`` with the
    user as reviewer: every command and patch is a request) instead of its own reviewer, and
    nothing is sandboxed, so what the brain may do is the kernel's call alone.

    ``spec.env`` (T-088) goes into this thread's ``config.shell_environment_policy.set``, and
    into the kernel MCP server's ``env``: never into the shared app-server's environment, which
    every thread's shell would see (T-086 X3b, X4). ``thread/resume`` keeps no thread-level
    override (X3 resume), so the caller sends these params again on every resume.

    ``delegate``: a personal delegate (T-093): ``on-request`` in ``workspace-write``; the driver
    declines every request. An empty ``spec.model`` names no model (the user's Codex default).

    ``grant`` (T-105, COOP-16): a delegate's pre-authorization under the user's limits
    (:func:`orchestra.drivers.preauth.codex_thread_grant`): its ``config`` joins the thread's
    (a server switched off stays off), the user's ``read-only`` sandbox or strict approval
    policy is kept, and approval requests go to the driver (``approvalsReviewer``).

    ``member`` (T-133, Console V2 W4b): a direct member session. Preserves the user's native
    ``approvalPolicy``, ``sandbox`` and ``approvalsReviewer`` (omits them from params), unless
    its grant opens work (an ``auto`` member, T-161): then as a delegate's, under the grant."""
    params: JsonObject = {"cwd": str(spec.worktree)}
    if not member:
        if brain:
            policy = BRAIN_APPROVAL_POLICY
        elif delegate:
            policy = DELEGATE_APPROVAL_POLICY
        else:
            policy = APPROVAL_POLICY
        params["approvalPolicy"] = policy
        params["sandbox"] = BRAIN_SANDBOX_MODE if brain else SANDBOX_MODE
        if brain:
            params["approvalsReviewer"] = BRAIN_APPROVALS_REVIEWER
    elif grant is not None and grant.workspace:
        # T-161: an ``auto`` member works like a delegate; ``_apply_grant`` below still keeps
        # the user's read-only sandbox and strict approval policy.
        params["approvalPolicy"] = DELEGATE_APPROVAL_POLICY
        params["sandbox"] = SANDBOX_MODE
    if spec.model:
        params["model"] = spec.model
    if spec.instructions:
        params["developerInstructions"] = spec.instructions
    config: JsonObject = dict(
        mcp_config(kernel, disabled, approved, spec.env, approve_kernel=not member) or {}
    )
    if spec.env:
        config["shell_environment_policy"] = {"set": dict(spec.env)}
    if grant is not None:
        _apply_grant(params, config, grant)
    if config:
        params["config"] = config
    return params


def _apply_grant(params: JsonObject, config: JsonObject, grant: CodexGrant) -> None:
    if grant.sandbox is not None:
        params["sandbox"] = grant.sandbox
    if grant.keep_user_approval:
        params.pop("approvalPolicy", None)
    params["approvalsReviewer"] = grant.approvals_reviewer
    for key, value in grant.config.items():
        if key != "mcp_servers":
            config[key] = value
            continue
        servers: JsonObject = dict(cast("JsonObject", config.get("mcp_servers") or {}))
        for name, entry in cast("JsonObject", value).items():
            current = cast("JsonObject", servers.get(name) or {})
            if current.get("enabled") is False:
                continue  # Orchestra's own server, switched off for delegates (COOP-07)
            servers[name] = {**current, **cast("JsonObject", entry)}
        if servers:
            config["mcp_servers"] = servers


def sandbox_policy(spec: SessionSpec) -> JsonObject | None:
    """Turn-level sandbox override for ``network`` / ``extra_writable`` (NFR-13).

    ``thread/start`` only accepts the sandbox *mode*; network access and writable roots exist
    only in the ``sandboxPolicy`` object of ``turn/start`` (schema ``SandboxPolicy``). Returns
    None when the thread's default ``workspace-write`` mode already matches the spec, so the
    common case sends no override. Not verified against a real app-server.
    """
    if not spec.network and not spec.extra_writable:
        return None
    roots: list[JsonValue] = [str(spec.worktree), *(str(p) for p in spec.extra_writable)]
    return {"type": "workspaceWrite", "networkAccess": spec.network, "writableRoots": roots}


def user_input(inp: TurnInput) -> list[JsonValue]:
    items: list[JsonValue] = [{"type": "text", "text": inp.text}]
    items.extend({"type": "localImage", "path": str(_abs(p))} for p in inp.images)
    return items


def _abs(path: Path) -> Path:
    return path if path.is_absolute() else path.resolve()


def turn_start_params(
    thread_id: str, spec: SessionSpec, inp: TurnInput, *, sandbox_override: bool = True
) -> JsonObject:
    """``sandbox_override=False`` (a pre-authorized delegate, T-105): no ``sandboxPolicy``,
    whatever the spec says, so a turn cannot widen the thread's writable roots (A0: they
    follow the turn)."""
    params: JsonObject = {"threadId": thread_id, "input": user_input(inp)}
    if spec.model:
        params["model"] = spec.model
    if spec.effort is not None:
        params["effort"] = spec.effort
    policy = sandbox_policy(spec) if sandbox_override else None
    if policy is not None:
        params["sandboxPolicy"] = policy
    return params
