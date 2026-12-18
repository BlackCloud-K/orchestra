"""Decision records (DEC-01, DEC-02, INT-01).

A decision has a stable id and numbered versions. Superseding a version either records the
next version of the same decision or a new decision; either way the new record names the
version it replaces in ``supersedes``. Tasks point at one exact version (``from_decision``).
"""

from enum import StrEnum
from typing import Annotated, Self

from pydantic import Field, model_validator

from orchestra.schemas.common import DecisionId, FrozenModel, MissionId, NonEmptyStr, Text
from orchestra.schemas.spec import DecisionRef


class DecisionLevel(StrEnum):
    """DEC-02."""

    L0 = "L0"
    """Carry out the current plan."""
    L1 = "L1"
    """Change how something is done (local, reversible)."""
    L2 = "L2"
    """Change what is done, or the direction."""
    L3 = "L3"
    """Change success criteria, or anything irreversible, external or over budget."""


class Resolution(StrEnum):
    """How the decision was reached (DEC-01, DEC-08)."""

    CONSENSUS = "consensus"
    COMMANDER = "commander"
    USER = "user"
    EXPERIMENT = "experiment"
    PARALLEL = "parallel"
    """Both options are carried out (DEC-09: cheap ties are done both ways)."""


class Alternative(FrozenModel):
    title: Text
    why_not: str = ""


class AdvisorPosition(FrozenModel):
    advisor: NonEmptyStr
    """Who took the position, e.g. ``agy`` or ``claude:opus``."""
    position: Text
    changed: bool = False
    persuaded_by: str | None = None
    """The argument that changed the advisor's mind; required when ``changed`` (DEC-09)."""

    @model_validator(mode="after")
    def _change_needs_reason(self) -> Self:
        if self.changed and not (self.persuaded_by and self.persuaded_by.strip()):
            raise ValueError(
                f"advisor {self.advisor} changed position without naming the argument that "
                f"persuaded them; fill 'persuaded_by'"
            )
        return self


class QuestionAnswer(FrozenModel):
    """A question put to the user and their answer, both verbatim (DEC-06)."""

    question: Text
    answer: Text


class DecisionRecord(FrozenModel):
    """One version of a decision. Rendered to ``missions/<M>/decisions/D-xxxx.md``."""

    id: DecisionId
    version: Annotated[int, Field(ge=1)] = 1
    mission: MissionId
    level: DecisionLevel
    title: Text
    rationale: Text
    alternatives: tuple[Alternative, ...] = ()
    advisors: tuple[AdvisorPosition, ...] = ()
    resolution: Resolution
    supersedes: DecisionRef | None = None
    approval_qa: tuple[QuestionAnswer, ...] = ()

    @property
    def ref(self) -> DecisionRef:
        return DecisionRef(id=self.id, version=self.version)

    @model_validator(mode="after")
    def _version_chain(self) -> Self:
        if self.supersedes is None:
            if self.version != 1:
                raise ValueError(
                    f"{self.id} v{self.version} must name the version it supersedes; only "
                    f"version 1 of a decision may stand alone"
                )
        elif self.supersedes.id == self.id:
            if self.supersedes.version != self.version - 1:
                raise ValueError(
                    f"{self.id} v{self.version} can only supersede v{self.version - 1} of the "
                    f"same decision, not v{self.supersedes.version}"
                )
        elif self.version != 1:
            raise ValueError(
                f"a new decision that supersedes {self.supersedes} starts at version 1, "
                f"not {self.version}"
            )
        return self


def render_markdown(record: DecisionRecord) -> str:
    """Human-readable form of a decision version (DEC-01). Pure; the caller writes the file."""
    lines = [
        f"# {record.id} v{record.version}: {record.title}",
        "",
        f"- Mission: {record.mission}",
        f"- Level: {record.level}",
        f"- Resolution: {record.resolution}",
    ]
    if record.supersedes is not None:
        lines.append(f"- Supersedes: {record.supersedes}")
    lines += ["", "## Rationale", "", record.rationale]
    if record.alternatives:
        lines += ["", "## Alternatives", ""]
        lines += [
            f"- {a.title}" + (f": {a.why_not}" if a.why_not else "") for a in record.alternatives
        ]
    if record.advisors:
        lines += ["", "## Advisors", ""]
        for p in record.advisors:
            line = f"- {p.advisor}: {p.position}"
            if p.changed:
                line += f" (changed position; persuaded by: {p.persuaded_by})"
            lines.append(line)
    if record.approval_qa:
        lines += ["", "## Approval", ""]
        for qa in record.approval_qa:
            lines += [f"> Q: {qa.question}", ">", f"> A: {qa.answer}", ""]
        lines.pop()
    return "\n".join(lines) + "\n"
