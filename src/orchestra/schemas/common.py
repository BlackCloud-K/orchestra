"""Identifiers and small value types used across schemas."""

from enum import StrEnum
from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints


class FrozenModel(BaseModel):
    """Base for contract models: immutable, and unknown fields are an error, not ignored."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class Vendor(StrEnum):
    """CLI vendor."""

    CLAUDE = "claude"
    CODEX = "codex"
    AGY = "agy"


MissionId = Annotated[str, StringConstraints(pattern=r"^M-\d{4,}$")]
"""A mission, e.g. ``M-0001`` (requirements.md glossary: 任务)."""

BranchId = Annotated[str, StringConstraints(pattern=r"^B-\d{2,}$")]
"""A command branch inside a mission, e.g. ``B-01``."""

TaskId = Annotated[str, StringConstraints(pattern=r"^T-\d{4,}$")]
"""A work order, e.g. ``T-0001`` (glossary: 工单)."""

EventId = Annotated[str, StringConstraints(pattern=r"^[0-9A-HJKMNP-TV-Z]{26}$")]
"""A ULID in Crockford base32: sortable by creation time."""

DecisionId = Annotated[str, StringConstraints(pattern=r"^D-\d{4,}$")]
"""A decision, e.g. ``D-0007``; its versions are numbered from 1 (DEC-01)."""

ApprovalId = Annotated[str, StringConstraints(pattern=r"^A-\d{4,}$")]
"""An approval request, e.g. ``A-0003`` (DEC-05/06)."""

JobId = Annotated[str, StringConstraints(pattern=r"^J-\d{4,}$")]
"""A background job started by a task, e.g. ``J-0001`` (TSK-11)."""

NonEmptyStr = Annotated[str, StringConstraints(min_length=1)]
"""A string that must contain at least one character."""

Text = Annotated[str, StringConstraints(min_length=1, pattern=r"\S")]
"""Free text that must contain at least one non-whitespace character."""
