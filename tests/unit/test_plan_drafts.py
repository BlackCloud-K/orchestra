"""T-060: the shape of a plan of drafts, how it replays with older logs, and how it is shown."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from orchestra.kernel.morning_report import morning_report
from orchestra.kernel.reducers import replay
from orchestra.kernel.reducers.state import UnattendedRun
from orchestra.kernel.views import unattended_view
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    ConsentChannel,
    PlanDraftRef,
    TaskSubmitted,
    UnattendedDraftDropped,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UserConsent,
)
from unattended_support import submission

from support import COMMANDER, KERNEL, USER, Run, task_spec

ENDS = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)
CONSOLE = UserConsent(channel=ConsentChannel.CONSOLE)


def test_a_plan_lists_drafts_without_numbers_or_old_style_tickets() -> None:
    plan = UnattendedPlanned(approval="A-0001", drafts=(submission("a"),), ends_at=ENDS)
    assert plan.tickets == () and plan.drafts[0].id is None
    UnattendedPlanned(approval="A-0001", tickets=("T-0001",), ends_at=ENDS)  # older logs
    with pytest.raises(ValidationError):
        UnattendedPlanned(approval="A-0001", ends_at=ENDS)  # nothing planned
    numbered = submission("a").model_copy(update={"id": "T-0001"})
    with pytest.raises(ValidationError):
        UnattendedPlanned(approval="A-0001", drafts=(numbered,), ends_at=ENDS)


def test_an_older_task_submission_and_run_record_still_load() -> None:
    spec = task_spec("T-0001")
    assert TaskSubmitted.model_validate({"spec": spec.model_dump(mode="json")}).plan_draft is None
    record = UnattendedRun.model_validate(
        {
            "status": "active",
            "approval": "A-0001",
            "tickets": ["T-0001"],
            "budget_pct": 20,
            "ends_at": ENDS.isoformat(),
        }
    )
    assert (record.drafts, record.selected, record.submitted, record.dropped) == ((), None, (), ())


def drafted_run() -> Run:
    run = Run()
    run.mission()
    card = ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan")
    run.do(card, actor=COMMANDER, mission=None)
    drafts = (submission("a"), submission("b"), submission("c"))
    run.do(
        UnattendedPlanned(approval="A-0001", drafts=drafts, ends_at=ENDS),
        actor=COMMANDER,
        mission=None,
    )
    return run


def test_the_view_says_where_each_draft_stands() -> None:
    run = drafted_run()
    view = unattended_view(run.state)
    assert view is not None
    assert [(d.index, d.title, d.state) for d in view.drafts] == [
        (0, "a", "pending"),
        (1, "b", "pending"),
        (2, "c", "pending"),
    ]
    answer = ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE, selected=(0, 1))
    run.do(answer, actor=USER, mission=None)
    run.do(UnattendedStarted(approval="A-0001"), actor=KERNEL, mission=None)
    spec = task_spec("T-0001").model_copy(update={"title": "a"})
    run.do(
        TaskSubmitted(spec=spec, plan_draft=PlanDraftRef(approval="A-0001", index=0)),
        actor=KERNEL,
    )
    run.do(
        UnattendedDraftDropped(
            approval="A-0001", index=1, title="b", reason="its mission is complete", at=ENDS
        ),
        actor=KERNEL,
        mission=None,
    )
    view = unattended_view(run.state)
    assert view is not None
    assert [(d.index, d.state, d.task) for d in view.drafts] == [
        (0, "submitted", "T-0001"),
        (1, "dropped", None),
        (2, "skipped", None),
    ]
    assert view.tickets == ("T-0001",)
    # the morning report lists the dropped draft among what was put off
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    assert run.state.unattended is not None
    ended = UnattendedEnded.model_validate(run.events[-1].payload)
    text = morning_report(run.state.unattended, ended, run.state)
    assert "批准的草稿没能提交" in text and "its mission is complete" in text
    assert replay(run.events) == run.state
