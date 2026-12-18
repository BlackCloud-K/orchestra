"""Read models computed from the kernel state."""

import pytest

from orchestra.kernel.commands import AmbiguousMissionError
from orchestra.kernel.reducers import initial_state
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.views import status_view, task_detail
from orchestra.schemas.payloads import MissionCreated, MissionPaused

from support import Run, mission_spec, task_spec


def test_empty_state_has_an_empty_status() -> None:
    view = status_view(initial_state())
    assert view.seq == 0
    assert view.missions == ()
    assert view.tasks == ()
    assert view.active_missions == ()


def test_status_shows_active_mission_tasks_and_counts() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.submit(task_spec("T-0002"))
    run.drive("T-0001", TaskStatus.RUNNING)
    view = status_view(run.state)
    assert view.active_missions == ("M-0001",)
    assert [t.id for t in view.tasks] == ["T-0001", "T-0002"]
    summary = view.missions[0]
    assert summary.task_counts == {"running": 1, "submitted": 1}
    assert summary.seat_holder == "claude-code session sess-a"


def test_status_for_a_named_mission_and_without_an_active_one() -> None:
    run = Run()
    run.mission("M-0001")
    run.submit(task_spec("T-0001"))
    run.do(MissionCreated(spec=mission_spec("M-0002")), mission="M-0002")
    assert status_view(run.state, "M-0002").tasks == ()
    assert [t.id for t in status_view(run.state, "M-0001").tasks] == ["T-0001"]
    run.do(MissionPaused(reason="lunch"))  # a legacy event: old logs hold paused missions
    paused = status_view(run.state)
    assert paused.active_missions == ()
    assert paused.tasks == ()


def test_status_without_a_mission_is_refused_while_several_are_active() -> None:
    run = Run()
    run.mission("M-0001")
    run.mission("M-0002", seat=False)
    assert status_view(run.state, "M-0001").active_missions == ("M-0001", "M-0002")
    assert status_view(run.state, "M-0002").tasks == ()  # naming one is always fine
    assert status_view(run.state, everything=True).tasks == ()
    with pytest.raises(AmbiguousMissionError) as caught:
        status_view(run.state)
    assert "M-0001" in caught.value.reason
    assert "M-0002" in caught.value.reason
    assert "mission" in caught.value.hint


def test_task_detail_carries_the_spec() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    detail = task_detail(run.state.tasks["T-0001"])
    assert detail.summary.id == "T-0001"
    assert detail.spec.id == "T-0001"
    assert detail.report is None
