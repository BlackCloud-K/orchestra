"""agy ACP wire models and pure conversion helpers (WP2.4, EXE-04)."""

import json
import re
from collections.abc import Collection, Mapping
from datetime import datetime

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, JsonValue

from orchestra.drivers.agy.errors import AgyCommandError
from orchestra.drivers.base import QuotaReading, QuotaWindow, RateLimitError, TokenUsage, TurnInput
from orchestra.drivers.ratelimit import classify_error
from orchestra.schemas.console import ApprovalKind, ApprovalOption, ApprovalPrompt

SUMMARY_LIMIT = 200

# agy ``/usage`` window names -> the config's ``reserve_pct`` keys (same names as Codex).
_WINDOW_NAMES = {"5h": "five_hour", "weekly": "weekly"}
_PARAMETER_KEYS = (
    "CommandLine",
    "command",
    "TargetFile",
    "AbsolutePath",
    "file_path",
    "path",
    "Path",
    "Query",
    "query",
    "Url",
    "url",
    "pattern",
    "Pattern",
)


class WireModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore", populate_by_name=True)


class AcpUsage(WireModel):
    """Per-turn token counts returned by ACP ``session/prompt`` and ``usage_update``."""

    input_tokens: int = Field(default=0, alias="inputTokens")
    output_tokens: int = Field(default=0, alias="outputTokens")
    cached_read_tokens: int = Field(default=0, alias="cachedReadTokens")
    cached_write_tokens: int = Field(default=0, alias="cachedWriteTokens")
    thought_tokens: int = Field(default=0, alias="thoughtTokens")
    total_tokens: int = Field(default=0, alias="totalTokens")


class SessionModels(WireModel):
    current_model_id: str | None = Field(default=None, alias="currentModelId")


class SessionNewResult(WireModel):
    """Result of ``session/new``; ``models.currentModelId`` is the session's model (T-093)."""

    session_id: str = Field(alias="sessionId")
    models: SessionModels | None = None


class PromptResult(WireModel):
    """Result of ``session/prompt``."""

    stop_reason: str = Field(default="", alias="stopReason")
    usage: AcpUsage = AcpUsage()


def input_text(inp: TurnInput) -> str:
    """Message text; image files are named so the model can open them with a tool."""
    if not inp.images:
        return inp.text
    listing = "\n".join(f"- {path}" for path in inp.images)
    return f"{inp.text}\n\nAttached image files (open them with a file tool):\n{listing}"


def short(text: str, limit: int = SUMMARY_LIMIT) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 3] + "..."


def tool_summary(name: str, parameters: dict[str, JsonValue] | None) -> str:
    """One-line description of a tool call: its most telling parameter."""
    if not parameters:
        return ""
    if name == "call_mcp_tool":
        server, tool = parameters.get("ServerName"), parameters.get("ToolName")
        if isinstance(server, str) and isinstance(tool, str):
            return short(f"{server}.{tool}")
    for key in _PARAMETER_KEYS:
        value = parameters.get(key)
        if isinstance(value, str) and value:
            return short(value)
    return short(json.dumps(parameters, ensure_ascii=False))


def is_allowed_mcp_call(params: JsonValue, servers: Collection[str]) -> bool:
    """Whether a ``session/request_permission`` asks to call a tool of one of ``servers``.

    agy runs MCP tools through its ``call_mcp_tool`` tool and names the server in the call's
    ``ServerName`` argument. Anything else (shell, file edits, other servers) is not matched.
    """
    call = params.get("toolCall") if isinstance(params, dict) else None
    raw_input = call.get("rawInput") if isinstance(call, dict) else None
    if not isinstance(raw_input, dict) or not isinstance(call, dict):
        return False
    server = raw_input.get("ServerName")
    return call.get("name") == "call_mcp_tool" and isinstance(server, str) and server in servers


def permission_outcome(params: JsonValue, allow: bool) -> dict[str, JsonValue]:  # noqa: FBT001
    """The ``outcome`` that answers a ``session/request_permission`` request (T-079).

    An allow picks the first option that allows once (``allow_once``), else the first that allows,
    else the first option at all (the old behaviour). A refusal picks a reject option
    (``reject_once``, else any ``reject*``, else one whose id says reject or deny); when there
    is none, the request is answered ``cancelled``, which ACP defines for a prompt that was
    not answered with one of the options."""
    options = params.get("options") if isinstance(params, dict) else None
    found: list[tuple[str, str]] = []
    if isinstance(options, list):
        for item in options:
            option_id = item.get("optionId") if isinstance(item, dict) else None
            if isinstance(item, dict) and isinstance(option_id, str):
                kind = item.get("kind")
                found.append((option_id, kind if isinstance(kind, str) else ""))
    if allow:
        order = (
            [i for i, k in found if k == "allow_once"]
            + [i for i, k in found if k.startswith("allow")]
            + [i for i, _ in found]
        )
        return {"outcome": "selected", "optionId": order[0] if order else "allow"}
    rejecting = (
        [i for i, k in found if k == "reject_once"]
        + [i for i, k in found if k.startswith("reject")]
        + [i for i, k in found if not k and re.search(r"reject|deny|cancel", i, re.IGNORECASE)]
    )
    if rejecting:
        return {"outcome": "selected", "optionId": rejecting[0]}
    return {"outcome": "cancelled"}


_REJECT_ID_RE = re.compile(r"reject|deny|cancel", re.IGNORECASE)
_COMMAND_TOOL_NAMES = frozenset({"run_command", "command", "shell", "bash"})
_FILE_TOOL_KINDS = frozenset({"edit", "read", "write", "delete", "move"})


def _approval_kind(call: dict[str, JsonValue] | None) -> ApprovalKind:
    if call is None:
        return ApprovalKind.OTHER
    name = call.get("name")
    kind = call.get("kind")
    raw_input = call.get("rawInput")
    if name == "call_mcp_tool":
        return ApprovalKind.MCP
    if (
        kind == "execute"
        or (isinstance(name, str) and name in _COMMAND_TOOL_NAMES)
        or (isinstance(raw_input, dict) and any(k in raw_input for k in ("CommandLine", "command")))
    ):
        return ApprovalKind.COMMAND
    if (isinstance(kind, str) and kind in _FILE_TOOL_KINDS) or (
        isinstance(raw_input, dict)
        and any(k in raw_input for k in ("TargetFile", "AbsolutePath", "file_path", "path", "Path"))
    ):
        return ApprovalKind.FILE
    return ApprovalKind.OTHER


def approval_prompt_from_params(
    params: dict[str, JsonValue],
) -> tuple[ApprovalPrompt, frozenset[str]]:
    """Convert ACP ``session/request_permission`` params into :class:`ApprovalPrompt` and the
    set of real ACP ``optionId`` values (guaranteed to offer at least one refusal)."""
    raw_call = params.get("toolCall")
    call = raw_call if isinstance(raw_call, dict) else None
    name = call.get("name") if call is not None else None
    name_str = name if isinstance(name, str) and name else ""
    raw_title = call.get("title") if call is not None else None
    title = (
        raw_title
        if isinstance(raw_title, str) and raw_title
        else (name_str if name_str else "Permission request")
    )
    raw_input = call.get("rawInput") if call is not None else None
    detail = tool_summary(name_str, raw_input if isinstance(raw_input, dict) else None) or title

    options: list[ApprovalOption] = []
    seen_ids: set[str] = set()
    raw_options = params.get("options")
    if isinstance(raw_options, list):
        for item in raw_options:
            if not isinstance(item, dict):
                continue
            option_id = item.get("optionId")
            if not isinstance(option_id, str) or not option_id or option_id in seen_ids:
                continue
            seen_ids.add(option_id)
            opt_kind = item.get("kind")
            kind_str = opt_kind if isinstance(opt_kind, str) else ""
            raw_label = item.get("name") or item.get("label")
            label = raw_label if isinstance(raw_label, str) and raw_label else option_id
            if kind_str.startswith("allow"):
                allow = True
            elif kind_str.startswith("reject") or kind_str == "cancel":
                allow = False
            else:
                allow = not bool(_REJECT_ID_RE.search(option_id))
            options.append(ApprovalOption(id=option_id, label=label, allow=allow))

    real_ids = frozenset(seen_ids)
    if not any(not opt.allow for opt in options):
        fallback_id = "cancel"
        while fallback_id in seen_ids:
            fallback_id = f"_{fallback_id}"
        options.append(ApprovalOption(id=fallback_id, label="Cancel", allow=False))

    return (
        ApprovalPrompt(
            kind=_approval_kind(call),
            title=title,
            detail=detail,
            options=tuple(options),
        ),
        real_ids,
    )


def token_usage(usage: AcpUsage) -> TokenUsage:
    """Convert ACP per-turn usage into :class:`TokenUsage`."""
    return TokenUsage(
        input_tokens=max(usage.input_tokens + usage.cached_read_tokens, 0),
        cached_input_tokens=max(usage.cached_read_tokens, 0),
        output_tokens=max(usage.output_tokens, 0),
    )


def parse_line(raw: bytes) -> dict[str, JsonValue] | None:
    """Decode one stdout line to a JSON object; None (not an error) for blank or odd lines."""
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    try:
        value: JsonValue = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def _percent(value: float) -> float:
    return round(min(max(value, 0.0), 100.0), 1)


def _parse_time(value: JsonValue) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def reading_from_usage(output: str) -> QuotaReading:
    """Convert the stdout of ``agy -p /usage --output-format json`` into a quota reading.

    Takes ``command.data.groups[0].buckets[]``; ``used_percent = (1 - remaining_fraction) * 100``.
    Buckets of unknown windows are skipped. Raises :class:`AgyCommandError` when the shape is
    not the expected one.
    """
    text = output.strip()
    try:
        data: JsonValue = json.loads(text)
    except ValueError:
        start, end = text.find("{"), text.rfind("}")
        try:
            data = json.loads(text[start : end + 1]) if 0 <= start < end else None
        except ValueError:
            data = None
    buckets = _buckets(data)
    if buckets is None:
        raise AgyCommandError(
            "`agy -p /usage` did not return the expected JSON (command.data.groups[0].buckets). "
            "agy may have been upgraded; run `agy -p /usage --output-format json` in a terminal "
            "to see the output, and update the parser if the format changed."
        )
    windows: list[QuotaWindow] = []
    for bucket in buckets:
        name = _WINDOW_NAMES.get(str(bucket.get("window")))
        remaining = bucket.get("remaining_fraction")
        if name is None or not isinstance(remaining, int | float) or isinstance(remaining, bool):
            continue
        windows.append(
            QuotaWindow(
                name=name,
                used_percent=_percent((1 - remaining) * 100),
                resets_at=_parse_time(bucket.get("reset_time")),
            )
        )
    return QuotaReading(windows=tuple(windows))


def _buckets(data: JsonValue) -> list[dict[str, JsonValue]] | None:
    if not isinstance(data, dict):
        return None
    command = data.get("command")
    body = command.get("data") if isinstance(command, dict) else None
    groups = body.get("groups") if isinstance(body, dict) else None
    group = groups[0] if isinstance(groups, list) and groups else None
    buckets = group.get("buckets") if isinstance(group, dict) else None
    if not isinstance(buckets, list):
        return None
    return [b for b in buckets if isinstance(b, dict)]


_RATE_LIMIT_STOP_REASONS = frozenset(
    {
        "rate_limit",
        "rate_limited",
        "quota_exceeded",
        "usage_limit",
        "usage_limit_exceeded",
        "resource_exhausted",
        "insufficient_quota",
    }
)
_QUOTA_TAIL_LINE_RE = re.compile(
    r"^⚠\ufe0f?\s+Individual quota reached\."
    r"(?:\s+(?:Please upgrade your subscription to increase your limits\.|Resets in [^\n.]+\.))*"
    r"\s*$"
)


def is_quota_tail_line(line: str) -> bool:
    """Whether a single line (without trailing newline) is agy's standalone quota notice."""
    return bool(_QUOTA_TAIL_LINE_RE.match(line.rstrip("\r")))


def extract_quota_tail_line(text: str) -> str | None:
    """Return the standalone agy quota notice if it is the final non-empty line of ``text``."""
    trimmed = text.rstrip("\r\n ")
    if not trimmed:
        return None
    last_line = trimmed.rsplit("\n", 1)[-1].rstrip("\r")
    if _QUOTA_TAIL_LINE_RE.match(last_line):
        return last_line.strip()
    return None


def prompt_rate_limit(
    raw: JsonValue, result: PromptResult, full_text: str, *, now: AwareDatetime
) -> RateLimitError | None:
    """Detect rate-limit errors from ``session/prompt`` structured fields or agy's tail notice."""
    if isinstance(raw, Mapping):
        stop_reason = result.stop_reason.strip().lower()
        if stop_reason in _RATE_LIMIT_STOP_REASONS:
            classified = classify_error({"type": result.stop_reason, **raw}, now=now)
            if isinstance(classified.error, RateLimitError):
                return classified.error
        elif raw.get("error") is not None:
            classified = classify_error(dict(raw), now=now)
            if isinstance(classified.error, RateLimitError):
                return classified.error
    tail = extract_quota_tail_line(full_text)
    if tail is not None:
        classified = classify_error(tail, now=now)
        if isinstance(classified.error, RateLimitError):
            return classified.error
    return None
