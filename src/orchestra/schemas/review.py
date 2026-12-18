"""What a reviewer delivers, ``review.json`` (architecture.md 3.14, REV-02).

A reviewer reads a task's diff and report and answers with a verdict and findings. The kernel
validates the file itself; a missing or malformed one makes the review task's delivery
incomplete (ADR-11: a worker's word is never trusted unchecked).
"""

from enum import StrEnum
from typing import Literal, Self

from pydantic import model_validator

from orchestra.schemas.common import FrozenModel, Text


class Severity(StrEnum):
    """How much a finding matters, most serious first."""

    CRITICAL = "critical"
    """Wrong or dangerous: the change must not be accepted as it is."""
    MAJOR = "major"
    MINOR = "minor"
    NIT = "nit"


Verdict = Literal["approve", "request_changes"]


class ReviewFinding(FrozenModel):
    """One problem a reviewer found, with what to do about it."""

    severity: Severity
    file: str | None = None
    """Path relative to the repository root, with ``/`` separators; ``None`` for a general point."""
    line: int | None = None
    issue: Text
    suggestion: str = ""
    """A concrete, actionable change that would resolve the issue."""

    @model_validator(mode="after")
    def _line_needs_file(self) -> Self:
        if self.line is not None and self.file is None:
            raise ValueError("a finding with a 'line' must also name its 'file'")
        if self.line is not None and self.line < 1:
            raise ValueError("'line' counts from 1")
        return self

    def render(self) -> str:
        """One line for a human, and for the context of the task that fixes it."""
        where = ""
        if self.file is not None:
            where = f" {self.file}" if self.line is None else f" {self.file}:{self.line}"
        advice = f" Suggestion: {self.suggestion}" if self.suggestion.strip() else ""
        return f"[{self.severity}]{where} {self.issue}{advice}"


class ReviewReport(FrozenModel):
    """Contents of ``.orchestra-task/review.json``."""

    verdict: Verdict
    findings: tuple[ReviewFinding, ...] = ()

    @model_validator(mode="after")
    def _changes_need_findings(self) -> Self:
        if self.verdict == "request_changes" and not self.findings:
            raise ValueError(
                "verdict 'request_changes' needs at least one finding: the author can only fix "
                "what the review names. List what must change, or approve"
            )
        return self
