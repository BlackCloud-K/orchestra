"""Missions (PRJ-04, PRJ-05), seats (AUT-01..03), branches and authority (AUT-02, AUT-04/05)."""

import pytest

from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.missions import MISSION_EDGES, WITHDRAWN_TASK
from orchestra.kernel.reducers.state import BranchStatus, MissionStatus, TaskStatus
from orchestra.schemas.events import EventType, WorkerActor
from orchestra.schemas.payloads import (
    BranchCreated,
    BranchHandedOver,
    ConsentChannel,
    MissionAbandoned,
    MissionActivated,
    MissionCompleted,
    MissionCreated,
    MissionPaused,
    MissionReopened,
    MissionUpdated,
    Payload,
    RelayForwarded,
    SeatClaimed,
    SeatReleased,
    SeatTransferred,
    TaskCancelled,
    TaskSubmitted,
    UserConsent,
)

from support import (
    COMMANDER,
    COMMANDER_ID,
    KERNEL,
    OTHER,
    OTHER_ID,
    TOKEN,
    USER,
    Run,
    mission_spec,
    task_spec,
)

M = MissionStatus
CONSOLE = UserConsent(channel=ConsentChannel.CONSOLE)


def status(run: Run, mission: str = "M-0001") -> M:
    return run.state.missions[mission].status


# ---------------------------------------------------------------------------- lifecycle


def test_lifecycle_records_every_step() -> None:
    run = Run()
    run.do(MissionCreated(spec=mission_spec()))
    assert status(run) is M.DRAFT
    run.do(MissionActivated())
    assert status(run) is M.ACTIVE
    assert run.state.default_mission == "M-0001"
    run.do(MissionPaused(reason="away"))  # legacy: no command writes it any more (T-049)
    assert status(run) is M.PAUSED
    assert run.state.default_mission is None
    run.do(MissionActivated())
    run.do(MissionCompleted(summary="done"))
    assert status(run) is M.COMPLETED
    assert len(run.events) == 5


_LIFECYCLE_PAYLOADS: dict[EventType, Payload] = {
    EventType.MISSION_UPDATED: MissionUpdated(spec=mission_spec(title="new title")),
    EventType.MISSION_ACTIVATED: MissionActivated(),
    EventType.MISSION_PAUSED: MissionPaused(),
    EventType.MISSION_COMPLETED: MissionCompleted(),
    EventType.MISSION_REOPENED: MissionReopened(),
    EventType.MISSION_ABANDONED: MissionAbandoned(reason="dropped"),
}


def _run_in(state: M) -> Run:
    run = Run()
    run.do(MissionCreated(spec=mission_spec()))
    path = {
        M.DRAFT: [],
        M.ACTIVE: [MissionActivated()],
        M.PAUSED: [MissionActivated(), MissionPaused()],
        M.COMPLETED: [MissionActivated(), MissionCompleted()],
    }[state]
    for payload in path:
        run.do(payload)
    return run


@pytest.mark.parametrize(
    ("event", "source"),
    [(e, s) for e in MISSION_EDGES for s in M],
)
def test_lifecycle_table(event: EventType, source: M) -> None:
    run = _run_in(source)
    sources, target = MISSION_EDGES[event]
    payload = _LIFECYCLE_PAYLOADS[event]
    if source in sources:
        run.do(payload)
        assert status(run) is (target or source)
    else:
        assert run.reject(payload).code is RejectCode.ILLEGAL_TRANSITION


def test_update_replaces_the_spec_but_not_the_id() -> None:
    run = _run_in(M.ACTIVE)
    run.do(MissionUpdated(spec=mission_spec(title="sharper goal")))
    assert run.state.missions["M-0001"].spec.title == "sharper goal"
    other = MissionUpdated(spec=mission_spec("M-0002"))
    assert run.reject(other).code is RejectCode.MISSING_SCOPE


def test_create_checks_ids() -> None:
    run = Run()
    created = MissionCreated(spec=mission_spec())
    assert run.reject(created, mission="M-0002").code is RejectCode.MISSING_SCOPE
    assert run.reject(created, mission=None).code is RejectCode.MISSING_SCOPE
    run.do(created)
    assert run.reject(created).code is RejectCode.DUPLICATE
    assert run.reject(MissionActivated(), mission="M-0404").code is RejectCode.UNKNOWN_OBJECT


def test_several_missions_are_active_together_in_activation_order() -> None:
    run = Run()
    run.mission("M-0001")
    run.mission("M-0002", activate=False, seat=False)
    assert run.state.active_missions == ("M-0001",)
    assert run.state.default_mission == "M-0001"
    run.do(MissionActivated(), mission="M-0002")  # no longer refused (T-049)
    assert run.state.active_missions == ("M-0001", "M-0002")
    assert run.state.default_mission is None  # two: nothing is "the" mission any more
    assert run.state.missions["M-0002"].activated_seq > run.state.missions["M-0001"].activated_seq
    # Old logs paused a mission before activating another: the legacy event still replays.
    run.do(MissionPaused(), mission="M-0001")
    assert run.state.active_missions == ("M-0002",)
    assert run.state.default_mission == "M-0002"
    run.do(MissionActivated(), mission="M-0001")  # a paused mission is activated again
    assert run.state.active_missions == ("M-0002", "M-0001")  # by when it was activated last


def test_completing_withdraws_unstarted_orders_and_closes_open_branches_in_one_event() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    seq = run.state.seq
    run.do(MissionCompleted())
    assert run.state.seq == seq + 1  # one event, however many orders and branches it touched
    assert run.status("T-0001") is TaskStatus.CANCELLED
    assert run.state.tasks["T-0001"].end_reason == WITHDRAWN_TASK
    assert run.state.missions["M-0001"].branches["B-01"].status is BranchStatus.COMPLETED
    assert run.state.missions["M-0001"].seat is None
    run.do(MissionReopened())
    assert run.state.missions["M-0001"].branches["B-01"].status is BranchStatus.ACTIVE
    assert run.status("T-0001") is TaskStatus.CANCELLED  # stays withdrawn


def test_an_order_in_the_active_pipeline_blocks_completion_and_is_named() -> None:
    for live in (
        TaskStatus.DISPATCHED,
        TaskStatus.RUNNING,
        TaskStatus.REPORTED,
        TaskStatus.VERIFYING,
    ):
        run = Run()
        run.mission()
        run.submit(task_spec("T-0001"))
        run.drive("T-0001", live)
        error = run.reject(MissionCompleted())
        assert "T-0001" in error.reason


def test_abandon_cancels_unfinished_tasks_in_one_event() -> None:
    run = Run()
    run.mission()
    for task in ("T-0001", "T-0002", "T-0003"):
        run.submit(task_spec(task))
    run.drive("T-0001", TaskStatus.RUNNING)
    run.drive("T-0002", TaskStatus.VERIFIED)
    seq = run.state.seq
    run.do(MissionAbandoned(reason="direction dropped"))
    assert run.state.seq == seq + 1
    assert run.status("T-0001") is TaskStatus.CANCELLED
    assert run.status("T-0002") is TaskStatus.VERIFIED
    assert run.status("T-0003") is TaskStatus.CANCELLED
    assert run.state.tasks["T-0003"].end_reason == "mission abandoned: direction dropped"
    assert run.state.missions["M-0001"].seat is None


def test_finished_mission_accepts_no_more_work() -> None:
    run = _run_in(M.COMPLETED)
    claim = SeatClaimed(holder=COMMANDER_ID, token_sha256=TOKEN)
    assert run.reject(claim, actor=COMMANDER).code is RejectCode.MISSION_NOT_ACTIVE
    branch = BranchCreated(title="x")
    assert run.reject(branch, branch="B-01").code is RejectCode.MISSION_NOT_ACTIVE


# ---------------------------------------------------------------------------- seats


def test_seat_has_one_holder() -> None:
    run = Run()
    run.mission()
    seat = run.state.missions["M-0001"].seat
    assert seat is not None
    assert seat.holder == COMMANDER_ID
    error = run.reject(SeatClaimed(holder=OTHER_ID, token_sha256=TOKEN), actor=OTHER)
    assert error.code is RejectCode.CONFLICT
    assert "sess-a" in error.reason


def test_executor_cannot_take_a_seat() -> None:
    run = Run()
    run.mission(seat=False)
    claim = SeatClaimed(holder=OTHER_ID, token_sha256=TOKEN)
    assert run.reject(claim, actor=WorkerActor(task="T-0001")).code is RejectCode.NOT_AUTHORIZED
    transfer = SeatTransferred(to=OTHER_ID, token_sha256=TOKEN, consent=CONSOLE)
    assert run.reject(transfer, actor=WorkerActor(task="T-0001")).code is (
        RejectCode.NOT_AUTHORIZED
    )


def test_release_by_holder_or_user_only() -> None:
    run = Run()
    run.mission()
    assert run.reject(SeatReleased(), actor=OTHER).code is RejectCode.NOT_AUTHORIZED
    worker = WorkerActor(task="T-0001")
    assert run.reject(SeatReleased(), actor=worker).code is RejectCode.NOT_AUTHORIZED
    run.do(SeatReleased(reason="done for today"), actor=COMMANDER)
    assert run.state.missions["M-0001"].seat is None
    assert run.reject(SeatReleased(), actor=USER).code is RejectCode.ILLEGAL_TRANSITION
    run.do(SeatClaimed(holder=OTHER_ID, token_sha256=TOKEN), actor=OTHER)
    run.do(SeatReleased(), actor=USER)


def test_transfer_needs_recorded_consent() -> None:
    run = Run()
    run.mission()
    native = UserConsent(
        channel=ConsentChannel.NATIVE,
        question="Hand the seat of M-0001 to the agy session?",
        answer="Yes, hand it over.",
    )
    run.do(SeatTransferred(to=OTHER_ID, token_sha256="cd" * 32, consent=native), actor=COMMANDER)
    seat = run.state.missions["M-0001"].seat
    assert seat is not None
    assert seat.holder == OTHER_ID
    assert seat.token_sha256 == "cd" * 32
    # the old holder lost command rights
    submit = TaskSubmitted(spec=task_spec("T-0001"))
    assert run.reject(submit, actor=COMMANDER).code is RejectCode.NOT_AUTHORIZED
    run.do(submit, actor=OTHER)


def test_transfer_without_consent_texts_is_invalid() -> None:
    run = Run()
    run.mission()
    draft = run.draft(SeatClaimed(holder=OTHER_ID, token_sha256=TOKEN))
    bad = draft.model_copy(
        update={
            "type": EventType.SEAT_TRANSFERRED,
            "payload": {
                "to": OTHER_ID.model_dump(mode="json"),
                "token_sha256": TOKEN,
                "consent": {"channel": "native", "question": "ok?"},
            },
        }
    )
    error = run.reject_draft(bad)
    assert error.code is RejectCode.INVALID_PAYLOAD
    assert "consent" in error.reason


def test_commander_operations_need_the_seat() -> None:
    run = Run()
    run.mission(seat=False)
    submit = TaskSubmitted(spec=task_spec("T-0001"))
    error = run.reject(submit, actor=COMMANDER)
    assert error.code is RejectCode.NOT_AUTHORIZED
    assert "Claim the command seat" in error.hint
    run.do(submit, actor=USER)  # the user may always act
    run.do(TaskCancelled(task="T-0001", reason="x"), actor=KERNEL)  # so may the kernel


# ---------------------------------------------------------------------------- branches


def test_branch_creation_and_scope() -> None:
    run = Run()
    run.mission()
    assert run.reject(BranchCreated(title="x")).code is RejectCode.MISSING_SCOPE
    assert run.reject(BranchCreated(title="x"), branch="B-01").code is RejectCode.DUPLICATE
    run.do(BranchCreated(title="ablation"), branch="B-02")
    assert run.state.missions["M-0001"].branches["B-02"].owner is None


def test_handover_moves_command_of_the_branch() -> None:
    run = Run()
    run.mission()
    run.do(BranchCreated(title="small fix"), branch="B-02")
    run.submit(task_spec("T-0001", branch="B-02"))
    quote = "Let the agy session take branch B-02."
    handover = BranchHandedOver(to=OTHER_ID, user_quote=quote)
    assert run.reject(handover, actor=OTHER, branch="B-02").code is RejectCode.NOT_AUTHORIZED
    run.do(handover, actor=COMMANDER, branch="B-02")
    branch = run.state.missions["M-0001"].branches["B-02"]
    assert (branch.owner, branch.handover_quote) == (OTHER_ID, quote)

    # the queue moves with the branch: the new owner may cancel, the old one may not dispatch
    old = run.reject(TaskSubmitted(spec=task_spec("T-0002", branch="B-02")), actor=COMMANDER)
    assert old.code is RejectCode.NOT_AUTHORIZED
    assert "handed over" in old.reason
    cancel = TaskCancelled(task="T-0001", reason="superfluous")
    assert run.reject(cancel, actor=COMMANDER).code is RejectCode.NOT_AUTHORIZED
    run.do(cancel, actor=OTHER)
    run.submit(task_spec("T-0002", branch="B-02"), actor=OTHER)
    # the commander still commands its other branches
    run.submit(task_spec("T-0003"), actor=COMMANDER)
    assert run.reject(TaskSubmitted(spec=task_spec("T-0004")), actor=OTHER).code is (
        RejectCode.NOT_AUTHORIZED
    )
    # and the user can hand the branch back to the commander
    run.do(BranchHandedOver(to=None, user_quote="Give B-02 back."), actor=USER, branch="B-02")
    run.submit(task_spec("T-0005", branch="B-02"), actor=COMMANDER)


def test_relay_needs_a_known_branch() -> None:
    run = Run()
    run.mission()
    relay = RelayForwarded(text="use a smaller batch", source_entry="console")
    run.do(relay, branch="B-01")
    assert run.reject(relay, branch="B-07").code is RejectCode.UNKNOWN_OBJECT
