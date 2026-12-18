"""The approval requests of a Codex thread that the kernel decides (T-083).

A chat brain runs with ``approvalPolicy: untrusted`` and ``approvalsReviewer: user``, so Codex
sends ``item/commandExecution/requestApproval`` and ``item/fileChange/requestApproval`` for what
it does. The driver hands each one to a handler and answers ``accept`` or ``decline``, never
``acceptForSession``, ``cancel`` or a decision that changes Codex's own rules: what the kernel
allowed once stays a question the next time.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from pydantic import JsonValue

from orchestra.schemas.console import ApprovalKind, ApprovalOption, ApprovalPrompt

COMMAND_APPROVAL = "item/commandExecution/requestApproval"
FILE_CHANGE_APPROVAL = "item/fileChange/requestApproval"
ELICITATION_REQUEST = "mcpServer/elicitation/request"
APPROVAL_METHODS = frozenset({COMMAND_APPROVAL, FILE_CHANGE_APPROVAL})
MEMBER_REQUEST_METHODS = frozenset({COMMAND_APPROVAL, FILE_CHANGE_APPROVAL, ELICITATION_REQUEST})

ACCEPT = "accept"
DECLINE = "decline"


@dataclass(frozen=True, slots=True)
class ApprovalVerdict:
    """What the handler decided about one request."""

    allow: bool
    note: str = ""
    """A refusal's explanation, sent into the running turn with ``turn/steer`` right after the
    ``decline`` (the decision itself carries no text)."""
    steered: Callable[[bool], None] | None = None
    """Called with whether the note reached the turn (``False``: the caller must find another
    way to tell the brain)."""


ApprovalHandler = Callable[
    [str, str, Mapping[str, JsonValue], Mapping[str, JsonValue] | None],
    Awaitable[ApprovalVerdict],
]
"""``(thread_id, method, params, item)``: ``item`` is the thread item the request is about as
``item/started`` announced it (a file change's paths are only there), or ``None``."""


def _command_text(command: JsonValue) -> str:
    if isinstance(command, str):
        return command
    if isinstance(command, list):
        return " ".join(str(part) for part in command)
    return ""


def _change_paths(item: Mapping[str, JsonValue] | None) -> list[str]:
    changes = item.get("changes") if item is not None else None
    if not isinstance(changes, list):
        return []
    return [str(c["path"]) for c in changes if isinstance(c, dict) and c.get("path")]


def _member_options() -> tuple[ApprovalOption, ...]:
    return (
        ApprovalOption(id=ACCEPT, label="Allow", allow=True),
        ApprovalOption(id=DECLINE, label="Deny", allow=False),
    )


def _elicitation_prompt(params: Mapping[str, JsonValue]) -> ApprovalPrompt | None:
    """Convert ``mcpServer/elicitation/request`` to an ``ApprovalPrompt`` if it is a simple
    allow/decline confirmation; URL or form-input elicitations cannot be collected by an
    option-only prompt and return ``None`` (refused)."""
    mode = params.get("mode")
    if isinstance(mode, str) and mode == "url":
        return None
    schema = params.get("requestedSchema")
    if isinstance(schema, Mapping):
        props = schema.get("properties")
        if isinstance(props, Mapping) and len(props) > 0:
            return None
    server = params.get("serverName")
    meta = params.get("_meta")
    tool = meta.get("tool_name") if isinstance(meta, Mapping) else None
    target = "/".join(x for x in (server, tool) if isinstance(x, str) and x)
    message = params.get("message")
    msg_text = message.strip() if isinstance(message, str) and message.strip() else ""
    parts = [p for p in (target, msg_text) if p]
    detail = " — ".join(parts) if parts else "(MCP tool request)"
    return ApprovalPrompt(
        kind=ApprovalKind.MCP,
        title="Allow MCP tool call",
        detail=detail,
        options=_member_options(),
    )


def member_approval_prompt(
    method: str,
    params: Mapping[str, JsonValue],
    file_item: Mapping[str, JsonValue] | None = None,
) -> ApprovalPrompt | None:
    """Build an :class:`ApprovalPrompt` for a Codex member-mode server request, or ``None``
    when the request cannot be reliably surfaced to the user (caller must refuse)."""
    if method == COMMAND_APPROVAL:
        command = _command_text(params.get("command"))
        reason = params.get("reason")
        reason_text = reason.strip() if isinstance(reason, str) and reason.strip() else ""
        detail = command or reason_text or "(command not reported)"
        if command and reason_text:
            detail = f"{command} — {reason_text}"
        return ApprovalPrompt(
            kind=ApprovalKind.COMMAND,
            title="Allow command execution",
            detail=detail,
            options=_member_options(),
        )
    if method == FILE_CHANGE_APPROVAL:
        paths = _change_paths(file_item)
        reason = params.get("reason")
        reason_text = reason.strip() if isinstance(reason, str) and reason.strip() else ""
        detail = ", ".join(paths) if paths else (reason_text or "(paths not reported)")
        return ApprovalPrompt(
            kind=ApprovalKind.FILE,
            title="Allow file changes",
            detail=detail,
            options=_member_options(),
        )
    if method == ELICITATION_REQUEST:
        return _elicitation_prompt(params)
    return None
