"""Per-task statistics and their CSV export (T-058, RTE-06).

Pure functions: state in, rows out. Nothing here reads the clock or writes an event.
"""

import csv
import io

from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.api import TaskStatRow
from orchestra.schemas.common import MissionId

CSV_COLUMNS: tuple[str, ...] = (
    "task",
    "mission",
    "kind",
    "vendor",
    "model",
    "effort",
    "first_verified",
    "review_rounds",
    "quota_pct",
    "state",
)
"""The fixed header of the CSV export, in the order of :class:`TaskStatRow`'s fields."""


def task_stats(state: KernelState, *, mission: MissionId | None = None) -> tuple[TaskStatRow, ...]:
    """One row per work order, in submission order; ``mission`` keeps one mission's tasks."""
    records = sorted(state.tasks.values(), key=lambda r: r.submitted_seq)
    return tuple(
        TaskStatRow(
            task=r.spec.id,
            mission=r.spec.mission,
            kind=r.spec.kind.value,
            vendor=r.vendor,
            model=r.model,
            effort=r.effort,
            first_verified=r.first_verified,
            review_rounds=r.review_round,
            quota_pct=r.cost.quota_pct,
            state=r.status.value,
        )
        for r in records
        if mission is None or r.spec.mission == mission
    )


def _cell(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    enum_value = getattr(value, "value", None)
    return str(enum_value if enum_value is not None else value)


def stats_csv(rows: tuple[TaskStatRow, ...]) -> str:
    """The rows as CSV text: fixed header, ``\\n`` line ends, empty cells for ``None``."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([_cell(getattr(row, name)) for name in CSV_COLUMNS])
    return out.getvalue()
