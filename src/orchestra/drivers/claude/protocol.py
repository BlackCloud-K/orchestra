"""Claude Code stream-json wire models and pure conversion helpers (WP2.3).

Shapes come from the M0 recordings (Claude Code 2.1.339). Only the fields the driver uses are
modelled. Like the Codex models these ignore unknown fields (the CLI adds fields in every
release) and are immutable.
"""

import json
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, JsonValue
from pydantic.alias_generators import to_camel

from orchestra.drivers.base import QuotaReading, QuotaWindow, TokenUsage, TurnInput

SUMMARY_LIMIT = 200
_DETAIL_KEYS = ("command", "file_path", "path", "pattern", "query", "url", "description")

# Window names match the ``reserve_pct`` keys of the config (``five_hour``, ``weekly``).
_WINDOW_NAMES = (("five_hour", "five_hour"), ("seven_day", "weekly"))


class WireModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class Usage(WireModel):
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0


class PermissionDenial(WireModel):
    """One entry of ``result.permission_denials`` (probe C1)."""

    tool_name: str = ""
    tool_use_id: str = ""
    tool_input: dict[str, JsonValue] | None = None


class PermissionDeniedMessage(WireModel):
    """A ``system/permission_denied`` message: a tool call refused without a prompt (C1)."""

    tool_name: str = ""
    tool_use_id: str = ""
    decision_reason_type: str | None = None


class ResultMessage(WireModel):
    subtype: str = ""
    is_error: bool = False
    result: str | None = None
    num_turns: int | None = None
    api_error_status: int | str | None = None
    usage: Usage = Usage()
    permission_denials: list[PermissionDenial] = []


class ContentBlock(WireModel):
    type: str
    id: str | None = None
    text: str | None = None
    name: str | None = None
    input: dict[str, JsonValue] | None = None


class AssistantBody(WireModel):
    content: list[ContentBlock] = []


class AssistantMessage(WireModel):
    message: AssistantBody
    parent_tool_use_id: str | None = None


class StreamDelta(WireModel):
    type: str | None = None
    """Absent in ``message_delta`` (it carries ``stop_reason`` instead)."""
    text: str = ""


class StreamBody(WireModel):
    type: str
    delta: StreamDelta | None = None


class StreamEvent(WireModel):
    """A partial message added by ``--include-partial-messages``."""

    event: StreamBody
    parent_tool_use_id: str | None = None


class CommandLifecycle(WireModel):
    """The CLI's receipt for one stdin user message: ``queued``, ``started``, ``completed``."""

    command_uuid: str = ""
    state: str = ""


class InitMessage(WireModel):
    session_id: str = ""
    model: str | None = None
    mcp_servers: list[dict[str, JsonValue]] = []
    skills: list[JsonValue] = []
    plugins: list[JsonValue] = []


class InitInfo(WireModel):
    """What ``system/init`` says the session loaded (used to compare lean and full mode)."""

    model: str | None = None
    mcp_servers: tuple[str, ...] = ()
    skill_count: int = 0
    plugin_count: int = 0


class RateLimitInfo(WireModel):
    model_config = ConfigDict(
        frozen=True, extra="ignore", alias_generator=to_camel, populate_by_name=True
    )

    status: str = ""
    resets_at: int | None = None
    unified_windows: dict[str, dict[str, JsonValue]] = {}


class RateLimitEvent(WireModel):
    rate_limit_info: RateLimitInfo


class ControlBody(WireModel):
    subtype: str = ""
    request_id: str = ""
    response: dict[str, JsonValue] | None = None
    error: str | None = None


class ControlResponse(WireModel):
    response: ControlBody


def user_message(text: str, *, uuid: str | None = None) -> dict[str, JsonValue]:
    """A stream-json user message. With ``uuid`` the CLI reports its ``command_lifecycle``."""
    message: dict[str, JsonValue] = {
        "type": "user",
        "message": {"role": "user", "content": text},
    }
    if uuid is not None:
        message["uuid"] = uuid
    return message


def control_request(request_id: str, request: dict[str, JsonValue]) -> dict[str, JsonValue]:
    return {"type": "control_request", "request_id": request_id, "request": request}


def input_text(inp: TurnInput) -> str:
    """Message text; image files are named so the model can open them with its Read tool."""
    if not inp.images:
        return inp.text
    listing = "\n".join(f"- {path}" for path in inp.images)
    return f"{inp.text}\n\nAttached image files (open them with the Read tool):\n{listing}"


def short(text: str, limit: int = SUMMARY_LIMIT) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= limit else one_line[: limit - 3] + "..."


def tool_summary(arguments: dict[str, JsonValue] | None) -> str:
    """One-line description of a tool call: its most telling argument."""
    if not arguments:
        return ""
    for key in _DETAIL_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value:
            return short(value)
    return short(json.dumps(arguments, ensure_ascii=False))


def token_usage(usage: Usage) -> TokenUsage:
    """``input_tokens`` is the whole prompt (uncached + cache writes + cache reads), as for Codex.

    ``cached_input_tokens`` is the part served from the prompt cache.
    """
    total = usage.input_tokens + usage.cache_creation_input_tokens + usage.cache_read_input_tokens
    return TokenUsage(
        input_tokens=total,
        cached_input_tokens=usage.cache_read_input_tokens,
        output_tokens=usage.output_tokens,
    )


def error_raw(result: ResultMessage) -> dict[str, JsonValue]:
    """Raw error payload handed to ``classify_error`` (keys it knows how to read)."""
    raw: dict[str, JsonValue] = {"subtype": result.subtype, "result": result.result or ""}
    if result.api_error_status is not None:
        raw["status"] = result.api_error_status
    return raw


def _from_epoch(seconds: int | float) -> datetime | None:
    try:
        return datetime.fromtimestamp(seconds, UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _percent(value: float) -> float:
    return round(min(max(value, 0.0), 100.0), 1)


def reading_from_usage(rate_limits: dict[str, JsonValue]) -> QuotaReading:
    """Convert the ``rate_limits`` of a ``get_usage`` response (percent, one decimal)."""
    windows: list[QuotaWindow] = []
    for wire, name in _WINDOW_NAMES:
        entry = rate_limits.get(wire)
        if not isinstance(entry, dict):
            continue
        precise = entry.get("utilization_precise", entry.get("utilization"))
        if not isinstance(precise, int | float) or isinstance(precise, bool):
            continue
        resets: datetime | None = None
        raw_reset = entry.get("resets_at")
        if isinstance(raw_reset, str):
            try:
                parsed = datetime.fromisoformat(raw_reset.replace("Z", "+00:00"))
            except ValueError:
                parsed = None
            resets = parsed if parsed is not None and parsed.tzinfo is not None else None
        windows.append(QuotaWindow(name=name, used_percent=_percent(precise), resets_at=resets))
    return QuotaReading(windows=tuple(windows))


def reading_from_event(info: RateLimitInfo) -> QuotaReading:
    """Convert ``rate_limit_event.unifiedWindows`` (``utilization`` is a 0..1 fraction)."""
    windows: list[QuotaWindow] = []
    for wire, name in _WINDOW_NAMES:
        entry = info.unified_windows.get(wire)
        if entry is None:
            continue
        fraction = entry.get("utilization")
        if not isinstance(fraction, int | float) or isinstance(fraction, bool):
            continue
        reset = entry.get("resetsAt")
        resets = (
            _from_epoch(reset)
            if isinstance(reset, int | float) and not isinstance(reset, bool)
            else None
        )
        windows.append(
            QuotaWindow(name=name, used_percent=_percent(fraction * 100), resets_at=resets)
        )
    return QuotaReading(windows=tuple(windows))


def init_info(message: InitMessage) -> InitInfo:
    names = tuple(str(s["name"]) for s in message.mcp_servers if "name" in s)
    return InitInfo(
        model=message.model,
        mcp_servers=names,
        skill_count=len(message.skills),
        plugin_count=len(message.plugins),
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
