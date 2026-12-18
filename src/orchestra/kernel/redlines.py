"""Red lines the kernel recognises by itself (DEC-03, DEC-04, architecture.md 3.9).

Pure functions of the state, the mission descriptions and the configuration. Each returns the
approval that must be asked before the operation may go ahead, or ``None``. The callers are the
places where the operation happens: ``PATCH /missions/{id}`` (:mod:`orchestra.kernel.commands`)
for metrics, and the scheduler for everything a dispatch triggers.
"""

from dataclasses import dataclass
from typing import Literal

from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.reducers.state import (
    ApprovalStatus,
    KernelState,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.reducers.unattended import pending_drafts
from orchestra.schemas.common import ApprovalId, TaskId, Vendor
from orchestra.schemas.config import TaskSize as ConfigTaskSize
from orchestra.schemas.mission import MissionSpec
from orchestra.schemas.payloads import ApprovalKind, UnattendedStatus

WEEKLY_ESTIMATE = 1
"""Index of the weekly share in a ``cost_estimates`` pair (``[five_hour %, weekly %]``)."""


BUDGET_BLOCK_MARK = "The unattended run's budget of"
"""How the reason of a budget stop begins; the scheduler recognises it to record the deferral."""

BUDGET_TOLERANCE = 1e-9
"""Slack for the rounding of summed percentages: a run may use exactly its budget."""


@dataclass(frozen=True, slots=True)
class RedLine:
    """An operation that needs approval, with the question to put to the user."""

    kind: ApprovalKind
    question: str


def next_approval_id(state: KernelState, *, taken: int = 0) -> ApprovalId:
    """The next free approval id; ``taken`` counts ids the caller has planned but not written."""
    numbers = [int(key.split("-", 1)[1]) for key in state.approvals]
    return f"A-{max(numbers, default=0) + 1 + taken:04d}"


def mission_update_redline(old: MissionSpec, new: MissionSpec) -> RedLine | None:
    """A change of the mission description that touches the metrics (DEC-03).

    Adding a metric is free. Removing or renaming one, and replacing the primary metric (name or
    direction) is not. A metric is only a name, so a rename is a removal plus an addition.
    """
    old_primary, new_primary = old.primary_metric, new.primary_metric
    if old_primary is not None and new_primary != old_primary:
        was = f"{old_primary.name} ({old_primary.direction})"
        now = (
            f"{new_primary.name} ({new_primary.direction})"
            if new_primary is not None
            else "no primary metric"
        )
        return RedLine(
            ApprovalKind.PRIMARY_METRIC_CHANGE,
            f"Change the primary metric of mission {old.id} from {was} to {now}?",
        )
    removed = [name for name in old.metrics if name not in new.metrics]
    if removed:
        return RedLine(
            ApprovalKind.METRIC_CHANGE,
            f"Remove or rename the existing metric(s) {', '.join(removed)} of mission {old.id}?",
        )
    return None


def estimate_weekly_pct(record: TaskRecord, vendor: Vendor, configs: LoadedConfigs) -> float:
    """The task's expected share of the vendor pool's weekly quota, in percent (QTA-04).

    There is no measurement before a task ran, so the estimate is the configured value for the
    task's size (``cost_estimates`` in ``routing.yaml``).
    """
    by_vendor = configs.routing.cost_estimates.get(ConfigTaskSize(record.spec.size.value), {})
    pair = by_vendor.get(vendor)
    return pair[WEEKLY_ESTIMATE] if pair is not None else 0.0


def spent_weekly_pct(
    state: KernelState, record: TaskRecord, vendor: Vendor, configs: LoadedConfigs
) -> float:
    """What the mission's tasks have used of the vendor's weekly quota so far (QTA-05).

    A task counts what the kernel attributed to it on this vendor; one that ran on the vendor
    and has no known attribution there (still running, or no conversion coefficient yet) counts
    its estimate. Spending stays with the vendor that did the work, whatever the task was
    dispatched to later (T-096).
    """
    total = 0.0
    for other in state.tasks.values():
        if other.spec.mission != record.spec.mission or other.spec.id == record.spec.id:
            continue
        total += _spent_by(other, vendor, configs)
    return total


_ACTIVE_ATTEMPT_STATUSES = frozenset(
    {TaskStatus.DISPATCHED, TaskStatus.ACCEPTED, TaskStatus.RUNNING}
)


def _spent_by(task: TaskRecord, vendor: Vendor, configs: LoadedConfigs) -> float:
    """What one task counts against the vendor's pool: its known attribution there (plus its
    estimate when an active retry on ``vendor`` has not yet been attributed), else its estimate
    if the vendor ran it, else nothing (before its first dispatch, or another vendor's work).
    A known ``0.0`` is nothing spent, not an unknown amount."""
    known = task.cost.quota_by_vendor.get(vendor)
    if known is not None:
        active_retry = (
            task.vendor is vendor
            and task.status in _ACTIVE_ATTEMPT_STATUSES
            and task.cost.attributed_attempt_by_vendor.get(vendor, 0) < task.attempts
        )
        return known + (estimate_weekly_pct(task, vendor, configs) if active_retry else 0.0)
    return estimate_weekly_pct(task, vendor, configs) if vendor in task.ran_on else 0.0


def pool_spent_weekly_pct(state: KernelState, vendor: Vendor, configs: LoadedConfigs) -> float:
    """What every work order of the project has used of the vendor's weekly quota, counted the
    way :func:`spent_weekly_pct` counts it. The unattended run records it as its starting point
    (T-054b)."""
    return sum(_spent_by(task, vendor, configs) for task in state.tasks.values())


def run_spent_weekly_pct(state: KernelState, vendor: Vendor, configs: LoadedConfigs) -> float:
    """What the active unattended run has used of the vendor's weekly quota since it began:
    the pool's spending now less the starting point. ``0`` without an active run."""
    run = state.unattended
    if run is None or run.status is not UnattendedStatus.ACTIVE:
        return 0.0
    return max(0.0, pool_spent_weekly_pct(state, vendor, configs) - run.baseline.get(vendor, 0.0))


def run_spent_by_pool(state: KernelState, configs: LoadedConfigs) -> dict[Vendor, float]:
    """What the active run has used of each pool's weekly quota since it began, for the pools it
    used any of; recorded in ``unattended.ended`` for the morning report (T-055)."""
    spent = {vendor: run_spent_weekly_pct(state, vendor, configs) for vendor in Vendor}
    return {vendor: pct for vendor, pct in spent.items() if pct > 0}


def unattended_budget_block(
    state: KernelState,
    record: TaskRecord,
    vendor: Vendor,
    configs: LoadedConfigs,
    placed_pct: float = 0.0,
) -> str | None:
    """Why the active unattended run's budget keeps ``record`` off ``vendor`` (T-054b), or
    ``None``. The run may spend ``budget_pct`` of each pool's weekly quota and no more; it never
    reaches into the reserve, which :func:`orchestra.kernel.quota.block_reason` still guards.
    ``placed_pct`` is what the scheduler has already placed on the pool in this round, which no
    event has booked yet. Outside an active run there is no budget."""
    run = state.unattended
    if run is None or run.status is not UnattendedStatus.ACTIVE:
        return None
    spent = run_spent_weekly_pct(state, vendor, configs) + placed_pct
    estimate = estimate_weekly_pct(record, vendor, configs)
    if spent + estimate <= run.budget_pct + BUDGET_TOLERANCE:
        return None
    return (
        f"{BUDGET_BLOCK_MARK} {run.budget_pct:g}% of the weekly {vendor} quota is used "
        f"up ({spent:g}% spent since it began, this task needs about {estimate:g}%). It stays "
        "queued; raise the budget (unattended tool, op=budget), or wait for the run to end."
    )


def run_is_active(state: KernelState) -> bool:
    """Whether an unattended run is under way: its rule is to put off to morning what needs the
    user (T-055)."""
    run = state.unattended
    return run is not None and run.status is UnattendedStatus.ACTIVE


_END_STATES = frozenset(
    {TaskStatus.VERIFIED, TaskStatus.FAILED, TaskStatus.CANCELLED, TaskStatus.REJECTED}
)


def run_end_reason(state: KernelState) -> Literal["plan_complete", "budget_exhausted"] | None:
    """Why the active run has nothing left to do, once the scheduler has no more to plan (T-055):
    ``plan_complete`` when every work order of the plan has an end state; ``budget_exhausted``
    when none is running and every one still open is queued and held back by the budget.
    ``None`` while the run still has something to do."""
    run = state.unattended
    if run is None or run.status is not UnattendedStatus.ACTIVE or pending_drafts(run):
        return None  # drafts the user approved are still to be submitted (T-060)
    open_tickets = [
        task
        for ticket in run.tickets
        if (task := state.tasks.get(ticket)) is not None and task.status not in _END_STATES
    ]
    if not open_tickets:
        return "plan_complete"
    held_by_budget = {d.task for d in run.deferred if d.kind == "budget"}
    if all(
        task.status is TaskStatus.READY and task.spec.id in held_by_budget for task in open_tickets
    ):
        return "budget_exhausted"
    return None


def already_deferred(state: KernelState, kind: str, task: TaskId | None, subject: str) -> bool:
    """Whether the active run has put this item off already; the list says it once."""
    run = state.unattended
    return run is not None and any(
        d.kind == kind and d.task == task and d.subject == subject for d in run.deferred
    )


def approved(state: KernelState, task: TaskId, kind: ApprovalKind) -> bool:
    """Whether the user already approved ``kind`` for ``task``: it is then not asked again."""
    return any(
        a.task == task and a.kind is kind and a.status is ApprovalStatus.APPROVED
        for a in state.approvals.values()
    )


def declared_redline(state: KernelState, record: TaskRecord) -> RedLine | None:
    """Operations the task's spec declares: deleting data, operating outside (DEC-03)."""
    spec = record.spec
    if spec.declares.deletes_data and not approved(state, spec.id, ApprovalKind.DELETE_DATA):
        return RedLine(
            ApprovalKind.DELETE_DATA,
            f"Task {spec.id} ({spec.title}) declares that it deletes data. Allow it to run?",
        )
    if spec.declares.external_ops and not approved(state, spec.id, ApprovalKind.EXTERNAL_OP):
        return RedLine(
            ApprovalKind.EXTERNAL_OP,
            f"Task {spec.id} ({spec.title}) declares operations outside this machine. "
            "Allow it to run?",
        )
    return None


def quota_redline(
    state: KernelState,
    record: TaskRecord,
    vendor: Vendor,
    configs: LoadedConfigs,
    reserved_pct: float = 0.0,
) -> RedLine | None:
    """A task that would use too much of one pool, or push the mission over its budget.

    ``reserved_pct`` is what the scheduler has already dispatched this round for the task's
    mission on ``vendor``, which no event has booked yet (T-096): two work orders of one round
    must not both pass a budget that only one of them fits in."""
    spec = record.spec
    estimate = estimate_weekly_pct(record, vendor, configs)
    limit = configs.global_config.quota.task_redline_pct
    if estimate > limit and not approved(state, spec.id, ApprovalKind.TASK_OVER_QUOTA):
        return RedLine(
            ApprovalKind.TASK_OVER_QUOTA,
            f"Task {spec.id} ({spec.title}) is expected to use {estimate:g}% of the weekly "
            f"{vendor} quota, above the {limit:g}% limit for one task. Run it?",
        )
    mission = state.missions.get(spec.mission)
    if mission is None:
        return None
    budget = mission.spec.budget.for_vendor(vendor)
    prior_attributed = record.cost.quota_by_vendor.get(vendor) or 0.0
    projected = (
        spent_weekly_pct(state, record, vendor, configs)
        + prior_attributed
        + reserved_pct
        + estimate
    )
    if projected > budget and not approved(state, spec.id, ApprovalKind.OVER_BUDGET):
        return RedLine(
            ApprovalKind.OVER_BUDGET,
            f"Task {spec.id} ({spec.title}) would bring mission {spec.mission} to "
            f"{projected:g}% of the weekly {vendor} quota, above its budget of {budget:g}%. "
            "Run it?",
        )
    return None
