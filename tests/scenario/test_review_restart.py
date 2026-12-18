"""WP2.8: a restart while a review is under way, with the real HTTP kernel, log and git."""

from datetime import timedelta

from effects_support import runnable
from orchestra.drivers.fake import Hang, Reply, ReviewDelivery
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import TaskReady, TaskSubmitted
from orchestra.schemas.spec import ReviewPolicy, RoutingHint, TaskKind
from scenario_support import KernelHarness, delivered

AUTHOR, REVIEW = "T-0001", "T-0002"


def submitted(harness: KernelHarness) -> list[str]:
    events = harness.events_of(EventType.TASK_SUBMITTED)
    return [TaskSubmitted.model_validate(event.payload).spec.id for event in events]


def test_a_restart_during_a_review_neither_repeats_nor_loses_it(harness: KernelHarness) -> None:
    harness.start()
    harness.prepare_mission()
    spec = runnable(AUTHOR).model_copy(
        update={"review": ReviewPolicy.REQUIRED, "routing": RoutingHint(pin_vendor=Vendor.CODEX)}
    )
    harness.script(AUTHOR, delivered(AUTHOR, "done", {"src/a.py": "x = 1\n"}))
    harness.script(REVIEW, Hang())  # the reviewer is still working when the kernel stops
    harness.submit(spec)
    harness.wait_status(AUTHOR, TaskStatus.VERIFIED)  # T-063: no review is awaited
    assert submitted(harness) == [AUTHOR]
    harness.client.review_task(AUTHOR)  # the commander asks for an advisory review
    harness.wait_events(EventType.TASK_SUBMITTED, 2)  # the author's task and its review task
    harness.wait_status(REVIEW, TaskStatus.RUNNING)
    assert harness.client.get_task(AUTHOR).summary.status == TaskStatus.VERIFIED

    harness.crash()
    harness.start()
    # The review task was running: the restart interrupts it, and nothing is submitted again.
    harness.wait_status(REVIEW, TaskStatus.INTERRUPTED)
    assert submitted(harness) == [AUTHOR, REVIEW]
    assert len(harness.events_of(EventType.REVIEW_REQUESTED)) == 1
    assert harness.client.get_task(AUTHOR).summary.status == TaskStatus.VERIFIED

    # Retry the review: this time the reviewer approves; the author's task stays as it was.
    approval = ReviewDelivery({}, {}, attempt=None, review={"verdict": "approve", "findings": []})
    harness.script(REVIEW, Reply("reviewed", delivery=approval))
    harness.advance(timedelta(minutes=1))
    harness.emit(TaskReady(task=REVIEW, reason="retry"), branch="B-01")
    harness.wait_status(REVIEW, TaskStatus.VERIFIED)
    assert submitted(harness) == [AUTHOR, REVIEW]  # still one review task, and no fix task
    (completed,) = harness.events_of(EventType.REVIEW_COMPLETED)
    assert completed.payload["verdict"] == "approve" and completed.payload["task"] == AUTHOR
    assert harness.client.get_task(AUTHOR).summary.status == TaskStatus.VERIFIED
    detail = harness.client.get_task(REVIEW)
    assert detail.summary.kind == TaskKind.REVIEW


def test_the_demo_drivers_verify_without_review_and_review_on_request(
    harness: KernelHarness,
) -> None:
    harness.start()
    harness.prepare_mission()
    spec = runnable(AUTHOR).model_copy(update={"review": ReviewPolicy.REQUIRED})
    harness.submit(spec)
    harness.wait_status(AUTHOR, TaskStatus.VERIFIED)
    assert submitted(harness) == [AUTHOR]
    harness.client.review_task(AUTHOR)
    harness.wait_events(EventType.TASK_SUBMITTED, 2)
    harness.wait_status(REVIEW, TaskStatus.VERIFIED)
    assert harness.client.get_task(REVIEW).summary.kind == TaskKind.REVIEW
    assert harness.client.get_task(AUTHOR).summary.status == TaskStatus.VERIFIED
