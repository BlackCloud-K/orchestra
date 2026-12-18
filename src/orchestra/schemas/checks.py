"""Acceptance checks of a work order and their results (architecture.md 3.14, REV-01).

A task is verified only when the kernel itself ran every check in the task's worktree and each
one exited as expected; a worker saying "done" never counts (ADR-11).
"""

from typing import Annotated

from pydantic import Field

from orchestra.schemas.common import FrozenModel, TaskId

CheckName = Annotated[str, Field(pattern=r"^[A-Za-z0-9_.-]{1,64}$")]
"""Short identifier of a check, unique within one task spec."""


class CheckSpec(FrozenModel):
    """A command run in the worktree after delivery."""

    name: CheckName
    cmd: Annotated[str, Field(min_length=1)]
    """Command line, run by the kernel's shell in the worktree root."""
    timeout_s: Annotated[int, Field(gt=0, le=86_400)]
    expect_exit: int = 0


class CheckResult(FrozenModel):
    """Outcome of running one :class:`CheckSpec`."""

    name: CheckName
    passed: bool
    exit_code: int | None
    """``None`` when the command never produced an exit code (timed out or failed to start)."""
    timed_out: bool = False
    duration_ms: Annotated[int, Field(ge=0)]
    output_tail: str = ""
    """The last part of combined stdout and stderr, for humans and reviewers."""


class ChecksReport(FrozenModel):
    """Contents of ``checks.json``: every check of one task, in spec order."""

    task: TaskId
    results: tuple[CheckResult, ...]

    @property
    def passed(self) -> bool:
        """True only if there was at least one check and every check passed."""
        return bool(self.results) and all(r.passed for r in self.results)
