"""Work order specification, ``spec.json`` (architecture.md 4.4, TSK-01).

A spec is checked twice: its shape here, when a command arrives; its references (mission,
branch, decision version, upstream tasks) by the reducer against the current state.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, StringConstraints, model_validator

from orchestra.schemas.checks import CheckSpec
from orchestra.schemas.common import (
    BranchId,
    DecisionId,
    FrozenModel,
    MissionId,
    NonEmptyStr,
    TaskId,
    Text,
    Vendor,
)

RelPath = Annotated[str, StringConstraints(min_length=1, max_length=400)]
"""A path or glob relative to the repository root, written with forward slashes."""


class TaskKind(StrEnum):
    IMPLEMENT = "implement"
    EXPLORE = "explore"
    EXPERIMENT = "experiment"
    RESEARCH = "research"
    ANALYSIS = "analysis"
    REVIEW = "review"
    FIX = "fix"
    CONFLICT = "conflict"


KINDS_NEEDING_CHECKS = frozenset({TaskKind.IMPLEMENT, TaskKind.FIX})
"""Kinds that change code and so must carry at least one executable check (3.14)."""


class TaskSize(StrEnum):
    S = "S"
    M = "M"
    L = "L"


class Tier(StrEnum):
    """Model tier on a vendor's ladder (router, architecture.md 3.6)."""

    LOW = "low"
    MID = "mid"
    HIGH = "high"


_TIER_ORDER: dict[Tier, int] = {
    Tier.LOW: 0,
    Tier.MID: 1,
    Tier.HIGH: 2,
}


class ReviewPolicy(StrEnum):
    # Deprecated (T-063): a task is verified when its checks pass, whatever the policy says. The
    # field stays so that specs in older logs still load. (A docstring here would land in the
    # tool schema, whose size is capped.)
    REQUIRED = "required"
    AUTO = "auto"
    NONE = "none"


class SupersedeAction(StrEnum):
    """If its source decision is superseded (INT-02)."""

    FINISH = "finish"
    STOP = "stop"


class DecisionRef(FrozenModel):
    """A decision version (INT-01)."""

    id: DecisionId
    version: Annotated[int, Field(ge=1)]

    def __str__(self) -> str:
        return f"{self.id} v{self.version}"


class TaskInputs(FrozenModel):
    files: tuple[RelPath, ...] = ()
    upstream: tuple[TaskId, ...] = ()
    """Tasks this one depends on: it becomes ready only when all of them are verified, and
    their summaries are injected into its context (TSK-03)."""

    @model_validator(mode="after")
    def _no_duplicate_upstream(self) -> Self:
        if len(set(self.upstream)) != len(self.upstream):
            raise ValueError("inputs.upstream lists the same task twice; list each task once")
        return self


class TaskConstraints(FrozenModel):
    paths_allowed: tuple[RelPath, ...] = Field(
        default=(),
        description="Globs the task may change; 'sim/' = sim/**. Empty: any file.",
    )
    """Globs the task may change; empty means the whole worktree (TSK-13). A pattern ending in
    ``/`` is a directory and covers every file under it: ``sim/`` is ``sim/**``."""
    max_minutes: Annotated[int, Field(gt=0, le=24 * 60)] = 90
    network: bool = False
    extra_writable: tuple[NonEmptyStr, ...] = ()


class RoutingHint(FrozenModel):
    role: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")] = "execute"
    pin_vendor: Vendor | None = None
    min_tier: Tier | None = Field(
        default=None,
        description="Floor on the ladder tier (low/mid/high); never caps.",
    )
    max_tier: Tier | None = Field(
        default=None,
        description="Cap on the ladder tier (low/mid/high); 'low' = cheapest rung.",
    )

    pin_model: str | None = Field(
        default=None,
        min_length=1,
        description="Exact model id; a wrong name returns valid ones. Unlisted: add pin_vendor.",
    )
    effort: str | None = Field(
        default=None,
        min_length=1,
        description="Thinking effort; default usually right, set only if the user names one.",
    )
    confirm_cautious: bool = Field(
        default=False,
        description="User named this cautious model; needs cautious_reason.",
    )
    cautious_reason: str | None = Field(default=None, min_length=1, description="User's own words.")

    self_run: bool = Field(
        default=False,
        description="Commander does it itself (size S implement/fix).",
    )

    @model_validator(mode="after")
    def _validate_cautious_confirmation(self) -> Self:
        if self.confirm_cautious and not (self.cautious_reason or "").strip():
            raise ValueError(
                "routing.confirm_cautious needs routing.cautious_reason: the user's own words "
                "that asked for the cautious model"
            )
        if self.cautious_reason is not None and not self.confirm_cautious:
            raise ValueError(
                "routing.cautious_reason without routing.confirm_cautious=true confirms nothing; "
                "set both, or drop the reason"
            )
        return self

    @model_validator(mode="after")
    def _validate_tier_bounds(self) -> Self:
        if (
            self.min_tier is not None
            and self.max_tier is not None
            and _TIER_ORDER[self.min_tier] > _TIER_ORDER[self.max_tier]
        ):
            raise ValueError(
                f"routing.min_tier ({self.min_tier.value}) cannot be higher than "
                f"routing.max_tier ({self.max_tier.value}); lower min_tier or raise max_tier"
            )
        return self


class OnJobDone(FrozenModel):
    """On job finish (TSK-11)."""

    action: Literal["notify", "dispatch"]
    task: TaskId | None = None
    """For ``dispatch``: the already submitted follow-up task to release."""

    @model_validator(mode="after")
    def _dispatch_needs_task(self) -> Self:
        if (self.action == "dispatch") != (self.task is not None):
            raise ValueError(
                "on_job_done: 'dispatch' needs the follow-up task id in 'task', and 'notify' "
                "must not name one"
            )
        return self


class Declares(FrozenModel):
    """Red-line ops, need approval (DEC-03)."""

    deletes_data: bool = False
    external_ops: bool = False


class TaskSubmission(FrozenModel):
    """A work order (the kernel fills in ``id`` and ``branch``)."""

    id: TaskId | None = Field(default=None, description="Leave out: the kernel assigns it.")
    mission: MissionId
    branch: BranchId | None = Field(
        default=None, description="Leave out: the default branch is used."
    )
    from_decision: DecisionRef | None = None
    """The decision version this task carries out; ``None`` only for work that follows no
    recorded decision (for example the first planning task of a mission)."""
    kind: TaskKind
    foundation: bool = False
    title: Text
    objective: Text
    inputs: TaskInputs = TaskInputs()
    constraints: TaskConstraints = TaskConstraints()
    checks: tuple[CheckSpec, ...] = ()
    routing: RoutingHint = RoutingHint()
    size: TaskSize
    continue_from: TaskId | None = None
    review: ReviewPolicy = ReviewPolicy.AUTO
    on_superseded: SupersedeAction = SupersedeAction.FINISH
    on_job_done: OnJobDone | None = None
    idempotent: bool = False
    declares: Declares = Declares()
    review_of: TaskId | None = None
    """For a review task: the task whose delivery it examines. The router prefers a vendor other
    than the one that did that work and falls back to the same one (REV-02)."""
    fix_of: TaskId | None = None
    """For a fix task made by the kernel's old automatic review loop (before T-063): the task that
    started the chain. Its ``continue_from`` is the work being fixed."""

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        names = [c.name for c in self.checks]
        if len(set(names)) != len(names):
            raise ValueError("checks: two checks share a name; give every check a unique name")
        if self.kind in KINDS_NEEDING_CHECKS and not self.checks:
            raise ValueError(
                f"a '{self.kind}' task needs at least one check the kernel can run (3.14); "
                f"add one to 'checks'"
            )
        if self.review_of is not None and self.kind is not TaskKind.REVIEW:
            raise ValueError("'review_of' belongs to tasks of kind 'review' only")
        if self.fix_of is not None and self.continue_from is None:
            raise ValueError("a fix task must name the work it fixes in 'continue_from'")
        if self.id is not None and (
            self.id in self.inputs.upstream or self.continue_from == self.id
        ):
            raise ValueError("a task cannot depend on or continue from itself")
        return self


class TaskSpec(TaskSubmission):
    """Contents of ``missions/<M>/tasks/<T>/spec.json``: a submission with its id and branch
    settled."""

    id: TaskId = Field()  # pyright: ignore[reportIncompatibleVariableOverride] - settled by kernel
    branch: BranchId = Field()  # pyright: ignore[reportIncompatibleVariableOverride] - settled
