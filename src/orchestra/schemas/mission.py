"""Mission description, ``mission.yaml`` (architecture.md 4.7, PRJ-02, PRJ-03).

The file is YAML for people; the kernel loads it into :class:`MissionSpec` and records the
validated form in ``mission.created`` / ``mission.updated`` events.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, JsonValue, StringConstraints, model_validator

from orchestra.schemas.common import FrozenModel, MissionId, Text, Vendor

MetricName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z][A-Za-z0-9_.-]{0,63}$")]
Percent = Annotated[float, Field(ge=0, le=100)]


class Mode(StrEnum):
    """Parameter presets (MOD)."""

    EXPLORE = "explore"
    COLLAB = "collab"
    NIGHT = "night"


class Profile(StrEnum):
    """Mission profiles; engineering requires requirements review (PRJ-06)."""

    RESEARCH = "research"
    ENGINEERING = "engineering"


class Commander(FrozenModel):
    """The brain that should hold the mission's seat: Claude, Gemini through agy, or Codex."""

    brain: Literal[Vendor.CLAUDE, Vendor.AGY, Vendor.CODEX] = Vendor.CLAUDE
    model: Annotated[str, StringConstraints(min_length=1, max_length=64)] = "opus"


class PrimaryMetric(FrozenModel):
    name: MetricName
    direction: Literal["max", "min"]


class Budget(FrozenModel):
    """Upper bound on each pool's weekly quota this mission may spend, in percent."""

    claude_weekly_pct: Percent
    codex_weekly_pct: Percent
    agy_weekly_pct: Percent

    def for_vendor(self, vendor: Vendor) -> float:
        return {
            Vendor.CLAUDE: self.claude_weekly_pct,
            Vendor.CODEX: self.codex_weekly_pct,
            Vendor.AGY: self.agy_weekly_pct,
        }[vendor]


class MissionSpec(FrozenModel):
    """Contents of ``missions/<M>/mission.yaml``."""

    id: MissionId
    title: Text
    profile: tuple[Profile, ...] = ()
    mode: Mode
    commander: Commander = Commander()
    goal: Text
    success_criteria: Annotated[tuple[Text, ...], Field(min_length=1)]
    primary_metric: PrimaryMetric | None = None
    metrics: tuple[MetricName, ...] = ()
    budget: Budget
    overrides: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])
    """Mode parameters this mission overrides (PRJ-03); keys are checked against the mode
    parameter table when the configuration is loaded."""

    @model_validator(mode="after")
    def _metrics_consistent(self) -> Self:
        if len(set(self.metrics)) != len(self.metrics):
            raise ValueError("metrics lists the same metric twice; list each metric once")
        if self.primary_metric is not None and self.primary_metric.name not in self.metrics:
            raise ValueError(
                f"primary_metric '{self.primary_metric.name}' is not declared in 'metrics'; "
                f"add it there first"
            )
        return self


class MissionProposalSpec(FrozenModel):
    """Proposed mission specification without an id; the kernel allocates ``MissionId`` upon
    approval (PRJ-02a)."""

    title: Text
    profile: tuple[Profile, ...] = ()
    mode: Mode
    commander: Commander | None = None
    """Ignored (T-050): the commander is the proposer, by the seat rules. Kept so that logs
    written before T-050, which carry it, replay unchanged."""
    goal: Text
    success_criteria: Annotated[tuple[Text, ...], Field(min_length=1)]
    primary_metric: PrimaryMetric | None = None
    metrics: tuple[MetricName, ...] = ()
    budget: Budget
    overrides: dict[str, JsonValue] = Field(default_factory=dict[str, JsonValue])

    @model_validator(mode="after")
    def _metrics_consistent(self) -> Self:
        if len(set(self.metrics)) != len(self.metrics):
            raise ValueError("metrics lists the same metric twice; list each metric once")
        if self.primary_metric is not None and self.primary_metric.name not in self.metrics:
            raise ValueError(
                f"primary_metric '{self.primary_metric.name}' is not declared in 'metrics'; "
                f"add it there first"
            )
        return self

    def to_spec(self, mission_id: MissionId) -> MissionSpec:
        """Materialize a full :class:`MissionSpec` with a kernel-assigned ``mission_id``."""
        return MissionSpec(
            id=mission_id,
            title=self.title,
            profile=self.profile,
            mode=self.mode,
            goal=self.goal,
            success_criteria=self.success_criteria,
            primary_metric=self.primary_metric,
            metrics=self.metrics,
            budget=self.budget,
            overrides=self.overrides,
        )


SCOREBOARD_LIMIT = 50
"""Most entries one mission's scoreboard holds."""

ScoreboardTitle = Annotated[str, StringConstraints(min_length=1, max_length=120)]
ScoreboardNote = Annotated[str, StringConstraints(max_length=200)]


class ScoreboardItem(FrozenModel):
    """One line of a mission's progress checklist (T-052); the commander keeps it."""

    id: Annotated[str, StringConstraints(pattern=r"^s[1-9][0-9]*$")]
    """Assigned by the kernel, ``s1``, ``s2`` ... and never reused after a removal."""
    title: ScoreboardTitle
    done: bool = False
    note: ScoreboardNote | None = None
