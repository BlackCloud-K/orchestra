"""A wait woken by the end of an unattended run carries the morning report (no log reading)."""

from datetime import UTC, datetime

from orchestra.kernel.pending import summarize
from orchestra.kernel.wait_summary import MAX_CHARS, wait_summary
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    ConsentChannel,
    UnattendedEnded,
    UnattendedPlanned,
    UnattendedStarted,
    UserConsent,
)

from support import COMMANDER, USER, Run, task_spec

ENDS = datetime(2026, 12, 11, 7, 0, tzinfo=UTC)


def _ended_run() -> Run:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.do(
        ApprovalRequested(approval="A-0001", kind=ApprovalKind.NIGHT_PLAN, question="plan"),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        UnattendedPlanned(approval="A-0001", tickets=("T-0001",), budget_pct=20, ends_at=ENDS),
        actor=COMMANDER,
        mission=None,
    )
    consent = UserConsent(channel=ConsentChannel.CONSOLE)
    run.do(
        ApprovalResolved(approval="A-0001", approved=True, consent=consent),
        actor=USER,
        mission=None,
    )
    run.do(UnattendedStarted(approval="A-0001"), actor=COMMANDER, mission=None)
    run.do(UnattendedEnded(approval="A-0001", reason="requested"), actor=USER, mission=None)
    return run


def test_the_wake_summary_holds_the_morning_report() -> None:
    run = _ended_run()
    ended = run.events[-1:]
    pending = summarize(ended[0].seq - 1, ended[0].seq, ended, run.state)
    assert pending.morning_report is not None
    assert pending.morning_report.startswith("无人值守运行早报")
    text = wait_summary(pending)
    assert "无人值守运行早报" in text and "结束原因" in text
    assert "events.jsonl" not in text and len(text) <= MAX_CHARS


def test_without_the_state_or_an_end_there_is_no_report() -> None:
    run = _ended_run()
    ended = run.events[-1:]
    assert summarize(0, ended[0].seq, ended).morning_report is None
    others = run.events[:1]
    assert summarize(0, others[0].seq, others, run.state).morning_report is None
