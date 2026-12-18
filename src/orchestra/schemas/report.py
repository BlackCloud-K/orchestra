"""What an executor delivers at the end of its turn, ``report.json`` (architecture.md 4.5).

The report is the worker's own account. It never makes a task verified on its own: the kernel
runs the checks itself (ADR-11).
"""

from enum import StrEnum
from typing import Annotated

from pydantic import Field, JsonValue

from orchestra.schemas.common import FrozenModel, NonEmptyStr, TaskId, Text


class Confidence(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class SelfCheck(FrozenModel):
    passed: bool
    notes: str = ""


class WorkerReport(FrozenModel):
    """Contents of ``missions/<M>/tasks/<T>/report.json``."""

    task: TaskId
    summary: Text
    files_changed: tuple[NonEmptyStr, ...] = ()
    commands_run: tuple[NonEmptyStr, ...] = ()
    self_check: SelfCheck
    confidence: Confidence
    questions: tuple[Text, ...] = ()
    """Open questions for the owner; any question blocks the task until answered (TSK-08)."""
    findings: tuple[Text, ...] = ()
    metrics: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])
    attempt_log: Annotated[str, Field(min_length=1)] = "attempt.md"
    """Path of the attempt log, relative to the task directory."""


class DeliveryAudit(FrozenModel):
    """What git shows a task changed, set against what its report claimed (R6).

    The kernel computes this at acceptance time. A difference never fails the task; it is
    recorded so reviewers and downstream tasks can see which claims were not confirmed.
    """

    actual_files: tuple[NonEmptyStr, ...] = ()
    """Files changed in the task worktree against the integration branch, sorted."""
    unreported: tuple[NonEmptyStr, ...] = ()
    """Changed in fact but missing from the report's ``files_changed``."""
    not_changed: tuple[NonEmptyStr, ...] = ()
    """Listed in the report's ``files_changed`` but not changed in fact."""
    discarded: tuple[NonEmptyStr, ...] = ()
    """Untracked files outside ``paths_allowed`` the kernel deleted at delivery instead of
    failing the task: by-products of the executor's own commands (T-072)."""

    @property
    def consistent(self) -> bool:
        return not self.unreported and not self.not_changed
