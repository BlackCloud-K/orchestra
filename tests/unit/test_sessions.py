"""TSK-09: the pure session reuse decision, one counter-example per condition."""

from datetime import UTC, datetime, timedelta

import pytest

from orchestra.kernel.reducers.state import (
    AttemptOutcome,
    AttemptRecord,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.sessions import Predecessor, decide_session, find_predecessor
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import SessionReuseConfig
from orchestra.schemas.spec import TaskSpec

from support import task_spec

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
LIMITS = {
    Vendor.CLAUDE: SessionReuseConfig(max_idle_minutes=30, max_context_tokens=60000),
    Vendor.CODEX: SessionReuseConfig(max_idle_minutes=5, max_context_tokens=40000),
}


def attempt(**update: object) -> AttemptRecord:
    base = AttemptRecord(
        number=1,
        vendor=Vendor.CODEX,
        model="m",
        started_at=NOW - timedelta(minutes=10),
        ended_at=NOW - timedelta(minutes=2),
        session="conv-1",
        context_tokens=1000,
        outcome=AttemptOutcome.INTERRUPTED,
    )
    return base.model_copy(update=update)


def spec(task: str = "T-0001", **update: object) -> TaskSpec:
    return task_spec(task).model_copy(update=update)


def decide(
    current: TaskSpec,
    earlier: AttemptRecord,
    owner: TaskSpec | None = None,
    vendor: Vendor = Vendor.CODEX,
    now: datetime = NOW,
) -> str | None:
    decision = decide_session(
        current, vendor, Predecessor(owner or current, earlier), LIMITS, now=now
    )
    assert decision.reason
    return decision.resume


def test_a_retry_that_meets_every_condition_resumes() -> None:
    assert decide(spec(), attempt()) == "conv-1"


def test_continue_from_a_task_on_the_same_branch_and_vendor_resumes() -> None:
    follower = spec("T-0002", continue_from="T-0001")
    assert decide(follower, attempt(), owner=spec("T-0001")) == "conv-1"


def test_no_earlier_attempt_opens_a_new_session() -> None:
    decision = decide_session(spec(), Vendor.CODEX, None, LIMITS, now=NOW)
    assert decision.resume is None and "no earlier attempt" in decision.reason


def test_a_task_that_is_neither_the_same_nor_the_continued_one_opens() -> None:
    other = spec("T-0003")
    assert decide(spec("T-0002", continue_from="T-0001"), attempt(), owner=other) is None
    assert decide(spec("T-0002"), attempt(), owner=spec("T-0001")) is None


def test_another_branch_opens() -> None:
    follower = spec("T-0002", continue_from="T-0001", branch="B-02")
    assert decide(follower, attempt(), owner=spec("T-0001")) is None


def test_another_vendor_opens() -> None:
    assert decide(spec(), attempt(vendor=Vendor.CLAUDE)) is None


@pytest.mark.parametrize(
    "update", [{"session": None}, {"ended_at": None}, {"context_tokens": None}]
)
def test_missing_facts_open_instead_of_failing(update: dict[str, object]) -> None:
    assert decide(spec(), attempt(**update)) is None


def test_the_idle_limit_is_inclusive_and_per_vendor() -> None:
    edge = attempt(ended_at=NOW - timedelta(minutes=5))
    assert decide(spec(), edge) == "conv-1"
    assert decide(spec(), edge, now=NOW + timedelta(seconds=1)) is None
    long_ago = attempt(vendor=Vendor.CLAUDE, ended_at=NOW - timedelta(minutes=30))
    assert decide(spec(), long_ago, vendor=Vendor.CLAUDE) == "conv-1"
    assert decide(spec(), long_ago, vendor=Vendor.CLAUDE, now=NOW + timedelta(minutes=1)) is None
    # Five minutes pass for Claude (30) but not for Codex (5).
    assert decide(spec(), attempt(ended_at=NOW - timedelta(minutes=6))) is None
    claude = attempt(vendor=Vendor.CLAUDE, ended_at=NOW - timedelta(minutes=6))
    assert decide(spec(), claude, vendor=Vendor.CLAUDE) == "conv-1"


def test_the_context_limit_is_inclusive_and_per_vendor() -> None:
    assert decide(spec(), attempt(context_tokens=40000)) == "conv-1"
    assert decide(spec(), attempt(context_tokens=40001)) is None
    claude = attempt(vendor=Vendor.CLAUDE, context_tokens=50000)
    assert decide(spec(), claude, vendor=Vendor.CLAUDE) == "conv-1"
    assert (
        decide(spec(), attempt(vendor=Vendor.CLAUDE, context_tokens=60001), vendor=Vendor.CLAUDE)
        is None
    )


def test_a_vendor_without_limits_opens() -> None:
    agy = attempt(vendor=Vendor.AGY)
    assert decide(spec(), agy, vendor=Vendor.AGY) is None


def test_reasons_say_what_failed() -> None:
    old = attempt(ended_at=NOW - timedelta(minutes=9))
    reason = decide_session(spec(), Vendor.CODEX, Predecessor(spec(), old), LIMITS, now=NOW).reason
    assert "idle for 9 min" in reason and "5 min limit" in reason
    big = attempt(context_tokens=99999)
    reason = decide_session(spec(), Vendor.CODEX, Predecessor(spec(), big), LIMITS, now=NOW).reason
    assert "99999" in reason and "40000" in reason


def record(task_id: str, attempts: tuple[AttemptRecord, ...], **spec_update: object) -> TaskRecord:
    return TaskRecord(
        spec=spec(task_id, **spec_update),
        status=TaskStatus.VERIFIED,
        submitted_seq=1,
        attempt_log=attempts,
    )


def test_find_predecessor_prefers_the_tasks_own_earlier_attempt() -> None:
    first, second = attempt(number=1), attempt(number=2, session="conv-2")
    own = record("T-0002", (first, second, attempt(number=3)), continue_from="T-0001")
    tasks = {"T-0001": record("T-0001", (attempt(session="other"),)), "T-0002": own}
    found = find_predecessor(own, tasks)
    assert found is not None and found.attempt == second and found.task.id == "T-0002"


def test_find_predecessor_falls_back_to_continue_from() -> None:
    source = record("T-0001", (attempt(number=1), attempt(number=2, session="conv-2")))
    follower = record("T-0002", (attempt(number=1, session=None),), continue_from="T-0001")
    found = find_predecessor(follower, {"T-0001": source, "T-0002": follower})
    assert found is not None and found.attempt.session == "conv-2" and found.task.id == "T-0001"


def test_find_predecessor_without_history_is_none() -> None:
    plain = record("T-0001", (attempt(),))
    assert find_predecessor(plain, {"T-0001": plain}) is None
    follower = record("T-0002", (attempt(),), continue_from="T-0001")
    assert find_predecessor(follower, {"T-0002": follower}) is None
