"""Decisions, the supersede cascade (DEC-01, INT-01..03), approvals (DEC-05..07), jobs."""

from orchestra.kernel.reducers import RejectCode
from orchestra.kernel.reducers.state import (
    ApprovalStatus,
    DecisionState,
    DecisionVersion,
    JobStatus,
    TaskStatus,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.decision import DecisionLevel
from orchestra.schemas.events import EventDraft, EventType
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    CommandRejected,
    ConsentChannel,
    DecisionRecorded,
    DecisionSuperseded,
    Disposition,
    InterruptReason,
    JobFinished,
    JobReattached,
    JobStarted,
    TaskCancelled,
    TaskDispatched,
    TaskInterrupted,
    TaskReady,
    TaskSubmitted,
    UserConsent,
)
from orchestra.schemas.spec import DecisionRef, SupersedeAction

from support import COMMANDER, KERNEL, OTHER, Run, decision, task_spec

S = TaskStatus
CONSOLE = UserConsent(channel=ConsentChannel.CONSOLE)
QUESTION = "Run T-0001? It may use 25% of the weekly quota."


# ---------------------------------------------------------------------------- decisions


def test_record_decision() -> None:
    run = Run()
    run.mission()
    ref = run.decide()
    version = run.state.decision_version(ref)
    assert version is not None
    assert version.active
    assert run.reject(DecisionRecorded(record=decision()), actor=COMMANDER).code is (
        RejectCode.DUPLICATE
    )


def test_recording_checks_scope_and_authority() -> None:
    run = Run()
    run.mission()
    other_mission = DecisionRecorded(record=decision("D-0002", mission="M-0002"))
    assert run.reject(other_mission, actor=COMMANDER).code is RejectCode.MISSING_SCOPE
    l1 = DecisionRecorded(record=decision("D-0002", level=DecisionLevel.L1))
    assert run.reject(l1, actor=OTHER).code is RejectCode.NOT_AUTHORIZED
    l0 = DecisionRecorded(record=decision("D-0003", level=DecisionLevel.L0))
    run.do(l0, actor=OTHER)  # L0 (carry on with the plan) needs no command rights


def test_supersede_relation_is_not_a_plain_record() -> None:
    run = Run()
    run.mission()
    ref = run.decide()
    sneaky = DecisionRecorded(record=decision("D-0002", supersedes=ref))
    error = run.reject(sneaky, actor=COMMANDER)
    assert error.code is RejectCode.INVALID_PAYLOAD
    assert "decision.superseded" in error.hint


def _cascade_run() -> Run:
    """One task of D-0001 v1 in every interesting state, plus one unrelated task."""
    run = Run()
    run.mission()
    ref = run.decide()
    states = {
        "T-0001": S.READY,
        "T-0002": S.WAITING_DEPS,
        "T-0003": S.RUNNING,
        "T-0004": S.RUNNING,
        "T-0005": S.VERIFYING,
        "T-0006": S.VERIFIED,
        "T-0007": S.FAILED,
        "T-0008": S.CANCELLED,
        "T-0009": S.INTERRUPTED,
        "T-0010": S.PAUSED_QUOTA,
        "T-0011": S.BLOCKED,
        "T-0013": S.SUBMITTED,
        "T-0014": S.REJECTED,
    }
    run.submit(task_spec("T-0099"))  # an upstream that is never verified
    for task, target in states.items():
        upstream = ("T-0099",) if target is S.WAITING_DEPS else ()
        run.submit(task_spec(task, decision=ref, upstream=upstream))
        run.drive(task, target)
    run.submit(task_spec("T-0012", decision=ref))
    run.drive("T-0012", S.BLOCKED, approval=True)
    run.submit(task_spec("T-0020"))
    run.drive("T-0020", S.RUNNING)
    return run


def test_supersede_cascade_in_one_event() -> None:
    run = _cascade_run()
    old = decision().ref
    new = decision("D-0001", 2, supersedes=old)
    seq = run.state.seq
    run.do(
        DecisionSuperseded(
            record=new,
            dispositions=(Disposition(task="T-0004", action=SupersedeAction.STOP),),
        ),
        actor=COMMANDER,
    )
    assert run.state.seq == seq + 1
    expected = {
        "T-0001": (S.CANCELLED, True),  # not started -> cancelled
        "T-0002": (S.CANCELLED, True),
        "T-0009": (S.CANCELLED, True),
        "T-0010": (S.CANCELLED, True),
        "T-0012": (S.CANCELLED, True),  # held for approval: never started
        "T-0013": (S.CANCELLED, True),
        "T-0003": (S.RUNNING, True),  # running, not listed -> spec default: finish
        "T-0004": (S.CANCELLED, True),  # running, disposition stop
        "T-0005": (S.VERIFYING, True),
        "T-0011": (S.BLOCKED, True),  # delivered with questions: in flight, finishes
        "T-0006": (S.VERIFIED, True),  # finished -> marked
        "T-0007": (S.FAILED, True),
        "T-0008": (S.CANCELLED, False),  # already over: untouched
        "T-0014": (S.REJECTED, False),
        "T-0020": (S.RUNNING, False),  # other decision: untouched
    }
    got = {t: (run.status(t), run.state.tasks[t].superseded) for t in expected}
    assert got == expected
    assert run.state.tasks["T-0001"].end_reason == "decision D-0001 v1 was superseded"

    versions = run.state.decisions["D-0001"].versions
    assert [v.record.version for v in versions] == [1, 2]
    assert versions[0].superseded_by == new.ref
    assert versions[1].active


def test_supersede_by_a_new_decision() -> None:
    run = Run()
    run.mission()
    ref = run.decide()
    run.decide("D-0002")
    taken = DecisionSuperseded(record=decision("D-0002", supersedes=ref))
    assert run.reject(taken, actor=COMMANDER).code is RejectCode.DUPLICATE
    run.do(DecisionSuperseded(record=decision("D-0003", supersedes=ref)), actor=COMMANDER)
    old = run.state.decision_version(ref)
    assert old is not None
    assert old.superseded_by == decision("D-0003").ref
    # a superseded version cannot be superseded again
    again = DecisionSuperseded(record=decision("D-0001", 2, supersedes=ref))
    assert run.reject(again, actor=COMMANDER).code is RejectCode.DECISION_SUPERSEDED


def test_supersede_checks_its_inputs() -> None:
    run = _cascade_run()
    old = decision().ref
    new = decision("D-0001", 2, supersedes=old)

    def bad(task: str) -> RejectCode:
        payload = DecisionSuperseded(
            record=new, dispositions=(Disposition(task=task, action=SupersedeAction.STOP),)
        )
        return run.reject(payload, actor=COMMANDER).code

    assert bad("T-0001") is RejectCode.INVALID_PAYLOAD  # not running
    assert bad("T-0020") is RejectCode.INVALID_PAYLOAD  # other decision
    assert bad("T-0012") is RejectCode.INVALID_PAYLOAD  # held for approval
    assert run.reject(DecisionSuperseded(record=new), actor=OTHER).code is (
        RejectCode.NOT_AUTHORIZED
    )
    missing = DecisionSuperseded(record=decision("D-0404", 2, supersedes=decision("D-0404").ref))
    assert run.reject(missing, actor=COMMANDER).code is RejectCode.UNKNOWN_OBJECT


def test_tasks_of_a_superseded_version_cannot_be_submitted() -> None:
    run = Run()
    run.mission()
    run.mission("M-0002", activate=False, seat=False)
    ref = run.decide()
    run.do(DecisionSuperseded(record=decision("D-0001", 2, supersedes=ref)), actor=COMMANDER)
    error = run.reject(TaskSubmitted(spec=task_spec("T-0002", decision=ref)), actor=COMMANDER)
    assert error.code is RejectCode.DECISION_SUPERSEDED
    assert "D-0001 v2" in error.reason
    run.submit(task_spec("T-0002", decision=decision("D-0001", 2, supersedes=ref).ref))
    run.do(DecisionRecorded(record=decision("D-0005", mission="M-0002")), mission="M-0002")
    foreign = TaskSubmitted(spec=task_spec("T-0003", decision=decision("D-0005").ref))
    assert run.reject(foreign, actor=COMMANDER).code is RejectCode.MISSING_SCOPE


def test_a_task_let_finish_is_dispatched_again_after_an_interruption() -> None:
    """A task of the old version that ran and was left to finish is still dispatched after an
    interruption: its decision no longer decides (INT-02, T-066). INT-03 still refuses a task
    that never ran."""
    run = Run()
    run.mission()
    ref = run.decide()
    run.submit(task_spec("T-0001", decision=ref))
    run.drive("T-0001", S.RUNNING)
    run.do(DecisionSuperseded(record=decision("D-0001", 2, supersedes=ref)), actor=COMMANDER)
    run.do(TaskInterrupted(task="T-0001", reason=InterruptReason.STALLED), actor=KERNEL)
    run.do(TaskReady(task="T-0001"), actor=KERNEL)
    assert run.state.tasks["T-0001"].let_finish
    run.do(
        TaskDispatched(task="T-0001", vendor=Vendor.CODEX, model="sol", reason="retry"),
        actor=KERNEL,
    )
    assert run.status("T-0001") is S.DISPATCHED


def test_dispatch_checks_the_decision_version_of_a_task_that_never_ran() -> None:
    run = Run()
    run.mission()
    ref = run.decide()
    run.submit(task_spec("T-0001", decision=ref))
    run.drive("T-0001", S.READY)
    gone = DecisionState(
        versions=(
            DecisionVersion(record=decision(), superseded_by=DecisionRef(id="D-0001", version=2)),
        )
    )
    run.state = run.state.model_copy(update={"decisions": {"D-0001": gone}})
    assert not run.state.tasks["T-0001"].let_finish
    dispatch = TaskDispatched(task="T-0001", vendor=Vendor.CODEX, model="sol", reason="r")
    assert run.reject(dispatch, actor=KERNEL).code is RejectCode.DECISION_SUPERSEDED


# ---------------------------------------------------------------------------- approvals


def _held() -> Run:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.drive("T-0001", S.BLOCKED, approval=True)
    return run


def test_pending_approval_holds_the_task() -> None:
    run = _held()
    assert run.state.tasks["T-0001"].blocked_by_approval == "A-0001"
    assert run.state.approvals["A-0001"].status is ApprovalStatus.PENDING
    dispatch = TaskDispatched(task="T-0001", vendor=Vendor.CODEX, model="sol", reason="r")
    assert run.reject(dispatch, actor=KERNEL).code is RejectCode.ILLEGAL_TRANSITION


def test_console_approval_releases_the_task() -> None:
    run = _held()
    run.do(ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE))
    assert run.status("T-0001") is S.READY
    assert run.state.tasks["T-0001"].blocked_by_approval is None
    assert run.state.approvals["A-0001"].status is ApprovalStatus.APPROVED
    again = ApprovalResolved(approval="A-0001", approved=False, consent=CONSOLE)
    assert run.reject(again).code is RejectCode.ILLEGAL_TRANSITION


def test_rejected_approval_cancels_the_task() -> None:
    run = _held()
    run.do(ApprovalResolved(approval="A-0001", approved=False, consent=CONSOLE))
    assert run.status("T-0001") is S.CANCELLED
    assert run.state.tasks["T-0001"].end_reason == "approval A-0001 was rejected"


def test_native_approval_must_repeat_the_question() -> None:
    run = _held()
    wrong = UserConsent(channel=ConsentChannel.NATIVE, question="Proceed?", answer="Yes")
    resolve = ApprovalResolved(approval="A-0001", approved=True, consent=wrong)
    error = run.reject(resolve, actor=COMMANDER)
    assert error.code is RejectCode.INVALID_PAYLOAD
    right = UserConsent(channel=ConsentChannel.NATIVE, question=QUESTION, answer="Yes, run it.")
    run.do(ApprovalResolved(approval="A-0001", approved=True, consent=right), actor=COMMANDER)
    assert run.state.approvals["A-0001"].consent == right


def test_approval_after_the_task_moved_on_only_resolves_the_approval() -> None:
    run = _held()
    run.do(TaskCancelled(task="T-0001", reason="not needed"), actor=COMMANDER)
    run.do(ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE))
    assert run.status("T-0001") is S.CANCELLED


def test_approval_without_task_and_bad_references() -> None:
    run = Run()
    run.mission()
    ref = run.decide()
    merge = ApprovalRequested(
        approval="A-0001", kind=ApprovalKind.MERGE_MAIN, question="Merge to main?", decision=ref
    )
    run.do(merge, actor=COMMANDER)
    assert run.reject(merge, actor=COMMANDER).code is RejectCode.DUPLICATE
    ghost = ApprovalRequested(
        approval="A-0002",
        kind=ApprovalKind.OTHER,
        question="?",
        decision=decision("D-0404").ref,
    )
    assert run.reject(ghost, actor=COMMANDER).code is RejectCode.UNKNOWN_OBJECT
    unknown = ApprovalResolved(approval="A-0404", approved=True, consent=CONSOLE)
    assert run.reject(unknown).code is RejectCode.UNKNOWN_OBJECT
    run.do(ApprovalResolved(approval="A-0001", approved=True, consent=CONSOLE))


# ---------------------------------------------------------------------------- jobs


def test_job_lifecycle() -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    start = JobStarted(
        job="J-0001", task="T-0001", name="train", cmd="python train.py", log_path="log.txt"
    )
    assert run.reject(start, actor=KERNEL).code is RejectCode.ILLEGAL_TRANSITION
    run.drive("T-0001", S.RUNNING)
    run.do(start, actor=KERNEL)
    assert run.reject(start, actor=KERNEL).code is RejectCode.DUPLICATE
    run.do(JobReattached(job="J-0001", pid=4242), actor=KERNEL)
    assert run.state.jobs["J-0001"].pid == 4242
    run.do(JobFinished(job="J-0001", exit_code=0), actor=KERNEL)
    job = run.state.jobs["J-0001"]
    assert (job.status, job.exit_code) == (JobStatus.FINISHED, 0)
    error = run.reject(JobFinished(job="J-0001", exit_code=1), actor=KERNEL)
    assert error.code is RejectCode.ILLEGAL_TRANSITION
    unknown = JobReattached(job="J-0404", pid=1)
    assert run.reject(unknown, actor=KERNEL).code is RejectCode.UNKNOWN_OBJECT


# ---------------------------------------------------------------------------- envelope


def test_command_rejected_and_untyped_events_change_nothing_but_seq() -> None:
    run = Run()
    run.mission()
    before = run.state
    run.do(
        CommandRejected(command="task_dispatch", code="not_authorized", reason="no seat"),
        mission=None,
    )
    run.do_draft(EventDraft(type=EventType.TIMER_FIRED, actor=KERNEL, payload={"text": "hi"}))
    assert run.state.model_copy(update={"seq": before.seq}) == before
    assert run.state.seq == before.seq + 2


def test_malformed_payload_is_rejected_with_its_location() -> None:
    run = Run()
    draft = EventDraft(type=EventType.TASK_QUEUED, actor=KERNEL, payload={"task": "nope"})
    error = run.reject_draft(draft)
    assert error.code is RejectCode.INVALID_PAYLOAD
    assert "'task'" in error.reason
