"""T-079: the events of the questions a brain's CLI asks about a tool, and of the user's presence.

Events are only added, never changed: a log written before still replays, and the new events
fold into the same state whether replayed from the log or applied one by one.
"""

import json
from pathlib import Path

import pytest
from pydantic import JsonValue

from orchestra.kernel.chat import ChatCommands
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.presence import away_reason, presence_line, user_present
from orchestra.kernel.reducers import RejectCode, replay
from orchestra.kernel.reducers.state import STATE_VERSION, ApprovalStatus
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, Event, EventType, UserActor
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    ConsentChannel,
    PresenceSet,
    ToolPermissionDeferred,
    ToolPermissionNotified,
    ToolPermissionRequest,
    UnattendedStatus,
    UserConsent,
    parse_payload,
)

from support import KERNEL, USER, Run

BRAIN = BrainActor(vendor=Vendor.CLAUDE, session="sess-1")
OTHER = BrainActor(vendor=Vendor.AGY, session="sess-2")
QUESTION = "允许 Claude 使用 Bash: git push origin x"
CARD = ToolPermissionRequest(
    brain=Vendor.CLAUDE, thread="thread-1", tool="Bash", summary="git push origin x"
)
CLICK = UserConsent(channel=ConsentChannel.CONSOLE)


def ask(run: Run, approval: str = "A-0001", *, actor: BrainActor = BRAIN) -> None:
    run.do(
        ApprovalRequested(
            approval=approval,
            kind=ApprovalKind.TOOL_PERMISSION,
            question=QUESTION,
            tool_permission=CARD,
        ),
        actor=actor,
        mission=None,
    )


def test_a_question_about_a_tool_is_a_pending_project_wide_card_of_the_brain_that_asked() -> None:
    run = Run()
    ask(run)
    card = run.state.approvals["A-0001"]
    assert card.kind is ApprovalKind.TOOL_PERMISSION and card.status is ApprovalStatus.PENDING
    assert card.mission is None and card.tool_permission == CARD and card.proposer == BRAIN
    assert card.deferred is None and not card.notified


def test_only_a_brain_session_asks_and_it_must_say_what_for() -> None:
    run = Run()
    request = ApprovalRequested(
        approval="A-0001",
        kind=ApprovalKind.TOOL_PERMISSION,
        question=QUESTION,
        tool_permission=CARD,
    )
    assert run.reject(request, actor=USER, mission=None).code is RejectCode.NOT_AUTHORIZED
    assert run.reject(request, actor=KERNEL, mission=None).code is RejectCode.NOT_AUTHORIZED
    bare = ApprovalRequested(
        approval="A-0001", kind=ApprovalKind.TOOL_PERMISSION, question=QUESTION
    )
    assert run.reject(bare, actor=BRAIN, mission=None).code is RejectCode.INVALID_PAYLOAD
    assert run.reject(request, actor=BRAIN, mission="M-0001").code is RejectCode.INVALID_PAYLOAD


def test_the_user_allows_or_refuses_on_the_card_once() -> None:
    run = Run()
    ask(run)
    run.do(ApprovalResolved(approval="A-0001", approved=True, consent=CLICK), mission=None)
    assert run.state.approvals["A-0001"].status is ApprovalStatus.APPROVED
    again = ApprovalResolved(approval="A-0001", approved=False, consent=CLICK)
    assert run.reject(again, mission=None).code is RejectCode.ILLEGAL_TRANSITION


def test_the_user_may_answer_in_the_chat_and_the_brain_records_their_words() -> None:
    run = Run()
    ask(run)
    spoken = UserConsent(channel=ConsentChannel.CHAT, question=QUESTION, answer="可以, 推吧")
    resolved = ApprovalResolved(approval="A-0001", approved=True, consent=spoken)
    stranger = run.reject(resolved, actor=OTHER, mission=None)
    assert stranger.code is RejectCode.NOT_AUTHORIZED  # another session than the one that asked
    wrong = UserConsent(channel=ConsentChannel.CHAT, question="something else", answer="可以")
    mismatch = ApprovalResolved(approval="A-0001", approved=True, consent=wrong)
    assert run.reject(mismatch, actor=BRAIN, mission=None).code is RejectCode.INVALID_PAYLOAD
    run.do(resolved, actor=BRAIN, mission=None)
    assert run.state.approvals["A-0001"].status is ApprovalStatus.APPROVED


def defer(reason: str) -> ToolPermissionDeferred:
    return ToolPermissionDeferred.model_validate({"approval": "A-0001", "reason": reason})


def test_a_question_that_went_unanswered_stays_on_the_card_until_the_user_answers() -> None:
    run = Run()
    ask(run)
    for reason in ("away", "timeout"):
        again = Run()
        ask(again)
        again.do(defer(reason), actor=KERNEL, mission=None)
        card = again.state.approvals["A-0001"]
        assert card.status is ApprovalStatus.PENDING and card.deferred == reason
        again.do(ApprovalResolved(approval="A-0001", approved=True, consent=CLICK), mission=None)
        assert again.state.approvals["A-0001"].status is ApprovalStatus.APPROVED
        assert again.state.approvals["A-0001"].deferred == reason


def test_stopping_the_turn_closes_the_card_as_rejected() -> None:
    run = Run()
    ask(run)
    run.do(ToolPermissionDeferred(approval="A-0001", reason="stopped"), actor=KERNEL, mission=None)
    card = run.state.approvals["A-0001"]
    assert card.status is ApprovalStatus.REJECTED and card.closed_reason
    late = ApprovalResolved(approval="A-0001", approved=True, consent=CLICK)
    assert run.reject(late, mission=None).code is RejectCode.ILLEGAL_TRANSITION


def test_only_the_kernel_defers_and_only_a_tool_card_can_be_deferred() -> None:
    run = Run()
    ask(run)
    deferred = ToolPermissionDeferred(approval="A-0001", reason="away")
    assert run.reject(deferred, actor=USER, mission=None).code is RejectCode.NOT_AUTHORIZED
    assert run.reject(deferred, actor=BRAIN, mission=None).code is RejectCode.NOT_AUTHORIZED
    missing = ToolPermissionDeferred(approval="A-0099", reason="away")
    assert run.reject(missing, actor=KERNEL, mission=None).code is RejectCode.UNKNOWN_OBJECT
    run.do(ToolPermissionDeferred(approval="A-0001", reason="away"), actor=KERNEL, mission=None)
    run.do(ApprovalResolved(approval="A-0001", approved=False, consent=CLICK), mission=None)
    assert run.reject(deferred, actor=KERNEL, mission=None).code is RejectCode.ILLEGAL_TRANSITION


def test_the_brain_is_told_of_a_late_answer_once() -> None:
    run = Run()
    ask(run)
    told = ToolPermissionNotified(approval="A-0001")
    assert run.reject(told, actor=KERNEL, mission=None).code is RejectCode.ILLEGAL_TRANSITION
    run.do(ToolPermissionDeferred(approval="A-0001", reason="away"), actor=KERNEL, mission=None)
    assert run.reject(told, actor=KERNEL, mission=None).code is RejectCode.ILLEGAL_TRANSITION
    run.do(ApprovalResolved(approval="A-0001", approved=True, consent=CLICK), mission=None)
    assert run.reject(told, actor=USER, mission=None).code is RejectCode.NOT_AUTHORIZED
    run.do(told, actor=KERNEL, mission=None)
    assert run.state.approvals["A-0001"].notified


# ---------------------------------------------------------------------------- presence


def test_only_the_user_says_they_are_away_or_back() -> None:
    run = Run()
    assert not run.state.away
    run.do(PresenceSet(away=True), mission=None)
    assert run.state.away and away_reason(run.state) == "我先离开"
    assert presence_line(run.state) == "[用户: 不在 (我先离开)]"
    run.do(PresenceSet(away=False), mission=None)
    assert user_present(run.state) and presence_line(run.state) == "[用户: 在场]"
    assert run.reject(PresenceSet(away=True), actor=BRAIN, mission=None).code is (
        RejectCode.NOT_AUTHORIZED
    )
    assert run.reject(PresenceSet(away=True), mission="M-0001").code is RejectCode.INVALID_PAYLOAD
    assert run.reject(PresenceSet(away=True), actor=KERNEL, mission=None).code is (
        RejectCode.NOT_AUTHORIZED
    )


def test_an_active_unattended_run_counts_as_away_with_its_own_reason() -> None:
    from orchestra.kernel.reducers.state import UnattendedRun  # noqa: PLC0415

    run = Run()
    state = run.state
    active = UnattendedRun.model_construct(status=UnattendedStatus.ACTIVE)
    away = state.model_copy(update={"unattended": active})
    assert not user_present(away)
    assert presence_line(away) == "[用户: 不在 (无人值守)]"
    ended = UnattendedRun.model_construct(status=UnattendedStatus.ENDED)
    assert user_present(state.model_copy(update={"unattended": ended}))


async def test_a_message_of_the_user_in_the_chat_does_not_bring_them_back(
    tmp_path: Path, clock: ManualClock
) -> None:
    """Only the switch says the user is back (12-12): they may chat while away."""
    async with Kernel.open(tmp_path, clock=clock) as kernel:
        commands = Commands(kernel)
        chat = ChatCommands(commands)
        await commands.set_presence(away=True, actor=UserActor(entry="console"))
        assert kernel.state.away
        await chat.send_user_message(ChatMessageBody(text="我回来了"))
        assert kernel.state.away
        types = [e.type for e in kernel.events()]
        assert types.count(EventType.PRESENCE_SET) == 1  # the message wrote no event of its own


async def test_the_away_state_survives_a_restart_from_the_log_and_from_a_snapshot(
    tmp_path: Path, clock: ManualClock
) -> None:
    async with Kernel.open(tmp_path, clock=clock) as kernel:
        await Commands(kernel).set_presence(away=True, actor=UserActor(entry="console"))
    async with Kernel.open(tmp_path, clock=clock) as again:
        assert again.state.away
        assert replay(list(again.events())).away


# ---------------------------------------------------------------------------- old logs


def test_an_old_approval_without_the_new_field_still_parses_and_replays() -> None:
    """A line written before T-079: no ``tool_permission`` in the payload."""
    line = {
        "approval": "A-0001",
        "kind": "metric_change",
        "question": "改指标?",
    }
    payload = parse_payload(EventType.APPROVAL_REQUESTED, line)
    assert isinstance(payload, ApprovalRequested) and payload.tool_permission is None


def test_a_log_written_before_t079_replays_to_a_state_without_the_new_fields(
    tmp_path: Path,
) -> None:
    project = tmp_path / "p"
    log = project / ".orchestra" / "events.jsonl"
    log.parent.mkdir(parents=True)
    stamp = "2026-12-01T00:00:00+00:00"
    lines = [
        {
            "v": 1,
            "seq": 1,
            "id": "01HZZZZZZZZZZZZZZZZZZZZZZ1",
            "ts": stamp,
            "type": "kernel.started",
            "actor": {"kind": "kernel"},
            "payload": {},
        },
        {
            "v": 1,
            "seq": 2,
            "id": "01HZZZZZZZZZZZZZZZZZZZZZZ2",
            "ts": stamp,
            "type": "project.autonomy_set",
            "actor": {"kind": "user", "entry": "console"},
            "payload": {"autonomy": "ask"},
        },
    ]
    log.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    events = [Event.model_validate(line) for line in lines]
    state = replay(events)
    assert not state.away and state.approvals == {}
    assert STATE_VERSION >= 36  # an older snapshot is replaced by a replay of the log


def test_every_new_event_type_has_a_payload_model() -> None:
    for event_type in (
        EventType.PRESENCE_SET,
        EventType.TOOL_PERMISSION_DEFERRED,
        EventType.TOOL_PERMISSION_NOTIFIED,
    ):
        assert parse_payload(event_type, _minimal(event_type)) is not None


def _minimal(event_type: EventType) -> dict[str, JsonValue]:
    if event_type is EventType.PRESENCE_SET:
        return {"away": True}
    if event_type is EventType.TOOL_PERMISSION_DEFERRED:
        return {"approval": "A-0001", "reason": "away"}
    return {"approval": "A-0001"}


def test_the_reasons_of_a_deferral_are_a_closed_set() -> None:
    with pytest.raises(ValueError, match="reason"):
        ToolPermissionDeferred.model_validate({"approval": "A-0001", "reason": "whim"})


def test_the_morning_report_lists_the_calls_that_wait_for_the_user() -> None:
    from orchestra.kernel.morning_report import morning_report  # noqa: PLC0415
    from orchestra.kernel.reducers.state import UnattendedRun  # noqa: PLC0415
    from orchestra.schemas.payloads import UnattendedEnded  # noqa: PLC0415

    run = Run()
    ask(run)
    run.do(defer("away"), actor=KERNEL, mission=None)
    ask(run, "A-0002")  # asked in the moment and still waiting: not "refused while away"
    state = run.state
    ended = UnattendedEnded(approval="A-0009", reason="expired")
    plan = UnattendedRun.model_construct(
        status=UnattendedStatus.ENDED,
        tickets=(),
        deferred=(),
        budget_changes=(),
    )
    text = morning_report(plan, ended, state)
    assert "待你确认的操作" in text
    assert "Claude 想用 Bash: git push origin x (对话 thread-1, 审批 A-0001)" in text
    assert "A-0002" not in text
    assert "仍待审批: 2 项" in text
