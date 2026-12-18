"""``GET /api/v1/usage``: what the project's work used, per vendor (QTA-09, T-044).

Tokens come from the event log (``task.cost_attributed`` for work orders, ``brain.turn_usage``
for the chat brains' turns). The percentage is an estimate: the tokens times the vendor's current
token-to-weekly-quota conversion; without enough readings to know that conversion it is ``None``
and the console shows "not counted" instead of a number.
"""

from datetime import datetime
from enum import StrEnum

from pydantic import AwareDatetime

from orchestra.schemas.common import BranchId, FrozenModel, MissionId, TaskId, Vendor


class UsageRange(StrEnum):
    DAY = "1d"
    THREE_DAYS = "3d"
    WEEK = "week"
    ALL = "all"


class WindowSource(StrEnum):
    """Where a range's start came from."""

    ALL = "all"
    FIXED = "fixed"
    """A 1- or 3-day range: the last N days."""
    QUOTA_WINDOW = "quota_window"
    """``week``: the start of the vendor's weekly quota window (from its reset time)."""
    LAST_7_DAYS = "last_7_days"
    """``week`` when the vendor's reset time is unknown: the last seven days instead."""


class SegmentKind(StrEnum):
    MISSION = "mission"
    TASK = "task"
    BRANCH = "branch"
    CHAT = "chat"
    """The brains' answers in the group chat, outside any one mission."""
    COMMANDER = "commander"
    """Turns of a brain whose session held the selected mission's command seat."""
    TITLE = "title"
    """The one-shot calls that named conversations (T-046), kept apart from the chat itself."""


class UsageSegment(FrozenModel):
    key: str
    """A mission id, a branch id, ``chat``, ``commander`` or ``title``."""
    label: str
    kind: SegmentKind
    input_tokens: int = 0
    """Prompt tokens, cache hits included."""
    cached_tokens: int = 0
    output_tokens: int = 0
    tokens: int = 0
    """``input_tokens + output_tokens``: what the bar's hover shows."""
    quota_pct: float | None = None
    """Estimated points of the vendor's weekly quota; ``None``: no conversion known yet."""


class UsageTask(FrozenModel):
    task: TaskId
    title: str
    branch: BranchId
    tokens: int
    quota_pct: float | None = None


class VendorUsage(FrozenModel):
    vendor: Vendor
    since: AwareDatetime | None = None
    """Start of the counted range; ``None`` for all time."""
    window_source: WindowSource
    quota_pct_known: bool
    """The kernel has enough quota readings to turn tokens into percent for this vendor."""
    total_tokens: int = 0
    total_quota_pct: float | None = None
    segments: tuple[UsageSegment, ...] = ()
    top_tasks: tuple[UsageTask, ...] = ()
    """The work orders that used the most, within the selection (at most five)."""


class UsageView(FrozenModel):
    range: UsageRange
    mission: MissionId | None = None
    now: datetime
    vendors: tuple[VendorUsage, ...]
    chat_measured_from: AwareDatetime | None = None
    """When the kernel began recording the chat brains' tokens; ``None``: it never has."""
    chat_gap: bool = False
    """Brains answered in the chat before ``chat_measured_from``: those turns are not counted."""
