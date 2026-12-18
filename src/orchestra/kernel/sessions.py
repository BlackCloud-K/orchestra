"""Pure decision: resume an earlier executor session, or open a new one (TSK-09)."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from orchestra.kernel.reducers.state import AttemptRecord, TaskRecord
from orchestra.schemas.common import TaskId, Vendor
from orchestra.schemas.config import SessionReuseConfig
from orchestra.schemas.spec import TaskSpec


@dataclass(frozen=True, slots=True)
class Predecessor:
    """The earlier attempt a new dispatch could continue, and the task it belongs to."""

    task: TaskSpec
    attempt: AttemptRecord


@dataclass(frozen=True, slots=True)
class SessionDecision:
    resume: str | None
    """The conversation id to resume, or ``None`` to open a new session."""
    reason: str
    """Why: for the log and for tests. Always filled."""


def find_predecessor(record: TaskRecord, tasks: Mapping[TaskId, TaskRecord]) -> Predecessor | None:
    """The latest earlier attempt of this task, else the last attempt of its ``continue_from``.

    ``record`` is the task being dispatched: its newest attempt is the one starting now.
    """
    earlier = record.attempt_log[:-1]
    if earlier:
        return Predecessor(record.spec, earlier[-1])
    source = tasks.get(record.spec.continue_from) if record.spec.continue_from else None
    if source is not None and source.attempt_log:
        return Predecessor(source.spec, source.attempt_log[-1])
    return None


def decide_session(
    spec: TaskSpec,
    vendor: Vendor,
    predecessor: Predecessor | None,
    limits: Mapping[Vendor, SessionReuseConfig],
    *,
    now: datetime,
) -> SessionDecision:
    """Resume only if every condition holds; any one failing opens a new session.

    ``now`` is the time of the event that triggered the dispatch, never a clock read (ADR-08).
    The limits are those of the vendor the task is dispatched to.
    """
    if predecessor is None:
        return SessionDecision(None, "no earlier attempt to continue")
    before, attempt = predecessor.task, predecessor.attempt
    config = limits.get(vendor)
    ended = attempt.ended_at
    idle = timedelta(0) if ended is None else now - ended
    max_idle = timedelta(minutes=config.max_idle_minutes if config else 0)
    max_tokens = config.max_context_tokens if config else 0
    tokens = attempt.context_tokens
    conditions = (
        (
            before.id in {spec.id, spec.continue_from},
            f"{spec.id} does not continue from {before.id}",
        ),
        (
            before.branch == spec.branch,
            f"{before.id} is on branch {before.branch}, not {spec.branch}",
        ),
        (
            attempt.vendor is vendor,
            f"the earlier session ran on {attempt.vendor}, not {vendor}",
        ),
        (attempt.session is not None, "the driver never confirmed the earlier session id"),
        (ended is not None, "the earlier attempt has no recorded end time"),
        (config is not None, f"no session_reuse limits are configured for {vendor}"),
        (
            idle <= max_idle,
            f"idle for {int(idle.total_seconds() // 60)} min, over the "
            f"{int(max_idle.total_seconds() // 60)} min limit",
        ),
        (tokens is not None, "the earlier context size is unknown"),
        (
            tokens is None or tokens <= max_tokens,
            f"context of {tokens} tokens is over the {max_tokens} limit",
        ),
    )
    for holds, reason in conditions:
        if not holds:
            return SessionDecision(None, reason)
    return SessionDecision(attempt.session, f"continuing session {attempt.session}")
