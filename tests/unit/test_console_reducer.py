"""T-127 (W0): the Console V2 state machine: delivery confirmation, generations, sealing,
interjections, stops and approvals. Pure reducer, no driver."""

import pytest

from console_support import AT, CONSOLE, KERNEL, ConsoleRun
from orchestra.kernel.reducers.console import (
    busy_reason,
    changed_messages,
    changed_turns,
    delivery_bound,
    member_status,
    pending_rounds,
    restart_payloads,
    rounds_to_reveal,
    stream_visible,
)
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalOutcome,
    MemberStatus,
    ReleaseReason,
    RoundMode,
    SteerResult,
    TurnEndReason,
    TurnOutcome,
    TurnPhase,
)
from orchestra.schemas.events import EventDraft, EventType, UserActor
from orchestra.schemas.payloads import (
    ConsoleApprovalClosed,
    ConsoleConversationSaved,
    ConsoleHistoryReset,
    ConsoleInterjected,
    ConsoleProjectSaved,
    ConsoleRoundRevealed,
    ConsoleSessionReleased,
    ConsoleStopRequested,
    ConsoleTurnEnded,
    ConsoleTurnProgress,
)


def one_member(vendor: Vendor = Vendor.CLAUDE) -> tuple[ConsoleRun, str, str]:
    run = ConsoleRun()
    conversation = run.conversation()
    member = run.member(conversation, vendor)
    return run, conversation, member


def test_the_console_starts_empty_and_a_delivery_moves_the_cursor_only_when_confirmed() -> None:
    run, conversation, member = one_member()
    assert run.state.console.turns == {}
    run.post(conversation, [member])
    assert run.bind(member) == 1
    turn = run.dispatch(member, 1)
    posted_seq = run.state.console.messages[f"{conversation}.n1"].seq
    assert run.state.console.members[member].cursor == 0
    assert run.state.console.turns[turn].phase is TurnPhase.DISPATCHED
    run.start(turn)
    assert run.state.console.members[member].cursor >= posted_seq
    answer = run.end(turn)
    assert answer is not None
    message = run.state.console.messages[answer]
    assert (message.author, message.round, message.chars, message.turn) == (member, 1, 7, turn)
    assert run.state.console.members[member].active_turn is None


def test_an_event_carrying_a_text_is_refused() -> None:
    run, conversation, member = one_member()
    payload = run.post_payload(conversation, [member]).model_dump(mode="json")
    payload["text"] = "secret body"
    draft = EventDraft(type=EventType.CONSOLE_MESSAGE_POSTED, actor=CONSOLE, payload=payload)
    error = run.run.reject_draft(draft)
    assert error.code is RejectCode.INVALID_PAYLOAD and "text" in error.reason


def test_only_the_console_page_writes_user_events() -> None:
    run, conversation, member = one_member()
    payload = run.post_payload(conversation, [member])
    assert run.reject(payload, UserActor(entry="mcp")).code is RejectCode.NOT_AUTHORIZED
    assert run.reject(payload, KERNEL).code is RejectCode.NOT_AUTHORIZED
    run.do(payload, CONSOLE)
    assert run.reject(ConsoleProjectSaved(project="P-0001"), KERNEL).code is (
        RejectCode.NOT_AUTHORIZED
    )


def test_a_repeated_client_key_or_a_foreign_recipient_is_refused() -> None:
    run, conversation, member = one_member()
    first = run.post_payload(conversation, [member])
    run.do(first, CONSOLE)
    again = run.post_payload(conversation, [member]).model_copy(
        update={"client_key": first.client_key}
    )
    assert run.reject(again, CONSOLE).code is RejectCode.DUPLICATE
    other = run.conversation()
    stranger = run.member(other)
    foreign = run.post_payload(conversation, [stranger])
    assert run.reject(foreign, CONSOLE).code is RejectCode.UNKNOWN_OBJECT
    second = run.member(conversation, Vendor.CODEX)
    wrong_mode = run.post_payload(conversation, [member, second], RoundMode.SINGLE)
    assert run.reject(wrong_mode, CONSOLE).code is RejectCode.INVALID_PAYLOAD


def test_a_failed_write_leaves_the_cursor_and_a_lost_confirmation_marks_it_possibly_seen() -> None:
    run, conversation, member = one_member()
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.end(turn, TurnOutcome.FAILED, TurnEndReason.SEND_FAILED, answer=False, chars=None)
    record = run.state.console.members[member]
    assert (record.cursor, record.unconfirmed_upto) == (0, 0)
    upto = run.seq
    turn = run.dispatch(member, 1)
    run.end(turn, TurnOutcome.INTERRUPTED, TurnEndReason.DELIVERY_UNKNOWN, answer=False, chars=None)
    record = run.state.console.members[member]
    assert (record.cursor, record.unconfirmed_upto) == (0, upto)
    turn = run.dispatch(member, 1)
    run.start(turn)
    record = run.state.console.members[member]
    assert record.cursor >= upto and record.unconfirmed_upto == 0


def test_an_unconfirmed_turn_cannot_end_with_an_answer() -> None:
    run, conversation, member = one_member()
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    assert run.reject(run.end_payload(turn)).code is RejectCode.ILLEGAL_TRANSITION
    answered = run.end_payload(turn, TurnOutcome.FAILED, TurnEndReason.FAILED, answer=False)
    assert run.reject(answered).code is RejectCode.ILLEGAL_TRANSITION


def test_a_package_of_an_old_generation_is_refused_and_resume_failure_forces_a_new_one() -> None:
    run, conversation, member = one_member()
    run.post(conversation, [member])
    run.bind(member, "s-1")
    run.answer(member, 1)
    run.do(ConsoleSessionReleased(member=member, generation=1, reason=ReleaseReason.IDLE))
    run.post(conversation, [member])
    run.bind(member, "s-1", resumed=True)
    stale = run.dispatch_payload(member, 2).model_copy(update={"generation": 2})
    assert run.reject(stale).code is RejectCode.STALE_STATE
    turn = run.dispatch(member, 2)
    run.end(turn, TurnOutcome.FAILED, TurnEndReason.RESUME_FAILED, answer=False, chars=None)
    record = run.state.console.members[member]
    assert not record.live and record.session_lost and record.cursor > 0
    with pytest.raises(InvalidEventError):
        run.bind(member, "s-1", resumed=True)
    assert run.bind(member, "s-2") == 2
    record = run.state.console.members[member]
    assert (record.generation, record.cursor, record.session) == (2, 0, "s-2")


def test_an_unanswered_stop_blocks_the_session_until_it_is_recycled() -> None:
    run, conversation, member = one_member(Vendor.CODEX)
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    early = run.end_payload(turn, TurnOutcome.UNCONFIRMED, TurnEndReason.STOP_UNCONFIRMED)
    assert run.reject(early).code is RejectCode.ILLEGAL_TRANSITION
    run.do(ConsoleStopRequested(turn=turn), CONSOLE)
    assert run.reject(ConsoleStopRequested(turn=turn), CONSOLE).code is RejectCode.DUPLICATE
    assert member_status(run.state, member) is MemberStatus.STOPPING
    run.end(turn, TurnOutcome.UNCONFIRMED, TurnEndReason.STOP_UNCONFIRMED, answer=False)
    assert member_status(run.state, member) is MemberStatus.UNAVAILABLE
    run.post(conversation, [member])
    assert run.reject(run.dispatch_payload(member, 2)).code is RejectCode.ILLEGAL_TRANSITION
    idle = ConsoleSessionReleased(member=member, generation=1, reason=ReleaseReason.IDLE)
    assert run.reject(idle).code is RejectCode.INVALID_PAYLOAD
    run.do(ConsoleSessionReleased(member=member, generation=1, reason=ReleaseReason.UNCONFIRMED))
    run.bind(member, "s-1", resumed=True)
    run.answer(member, 2)


def test_an_ended_turn_is_no_longer_stopping_however_the_stop_ended() -> None:
    """Real report #9: a stopped turn ended (interrupted) but the page kept 正在停止."""
    run, conversation, member = one_member()
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    run.do(ConsoleStopRequested(turn=turn), CONSOLE)
    assert run.state.console.turns[turn].stopping
    run.end(turn, TurnOutcome.INTERRUPTED, TurnEndReason.STOPPED, answer=False)
    ended = run.state.console.turns[turn]
    assert ended.phase is TurnPhase.ENDED
    assert not ended.stopping
    assert member_status(run.state, member) is not MemberStatus.STOPPING
    assert run.reject(ConsoleStopRequested(turn=turn), CONSOLE).code is (
        RejectCode.ILLEGAL_TRANSITION
    )


def test_interjections_move_the_cursor_only_when_injected() -> None:
    run, conversation, member = one_member(Vendor.CODEX)
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    injected = run.post(conversation, [member], joins_turn=turn)
    run.do(
        ConsoleInterjected(
            turn=turn, message=injected, result=SteerResult.INJECTED, upto_seq=run.seq
        )
    )
    cursor = run.state.console.members[member].cursor
    assert cursor == run.state.console.messages[injected].seq
    again = ConsoleInterjected(turn=turn, message=injected, result=SteerResult.QUEUED)
    assert run.reject(again).code is RejectCode.DUPLICATE
    unknown = run.post(conversation, [member], joins_turn=turn)
    run.do(ConsoleInterjected(turn=turn, message=unknown, result=SteerResult.UNKNOWN))
    record = run.state.console.members[member]
    assert record.cursor == cursor
    assert record.unconfirmed_upto == run.state.console.messages[unknown].seq
    queued = run.post(conversation, [member], joins_turn=turn)
    moved = ConsoleInterjected(turn=turn, message=queued, result=SteerResult.QUEUED, upto_seq=1)
    assert run.reject(moved).code is RejectCode.INVALID_PAYLOAD
    run.do(ConsoleInterjected(turn=turn, message=queued, result=SteerResult.QUEUED))
    assert run.state.console.members[member].cursor == cursor


def test_an_interjection_names_the_running_member_alone_and_never_a_blind_round() -> None:
    run, conversation, member = one_member()
    other = run.member(conversation, Vendor.CODEX)
    run.post(conversation, [member, other], RoundMode.BLIND)
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    blind = run.post_payload(conversation, [member], joins_turn=turn)
    assert run.reject(blind, CONSOLE).code is RejectCode.ILLEGAL_TRANSITION
    wrong = run.post_payload(conversation, [other], joins_turn=turn)
    assert run.reject(wrong, CONSOLE).code is RejectCode.INVALID_PAYLOAD


def blind_round() -> tuple[ConsoleRun, str, str, str, str]:
    run = ConsoleRun()
    conversation = run.conversation()
    first = run.member(conversation)
    second = run.member(conversation, Vendor.CODEX)
    run.post(conversation, [first, second], RoundMode.BLIND)
    run.bind(first, "s-a")
    run.bind(second, "s-b")
    turn = run.dispatch(first, 1)
    run.start(turn)
    return run, conversation, first, second, turn


def test_a_blind_answer_is_sealed_without_a_length_and_stops_the_other_packages() -> None:
    run, conversation, _first, second, turn = blind_round()
    assert not stream_visible(run.state, turn)
    progress = ConsoleTurnProgress(turn=turn, chars=40, steps=1)
    assert run.reject(progress).code is RejectCode.INVALID_PAYLOAD
    run.do(ConsoleTurnProgress(turn=turn))
    leaky = run.end_payload(turn, chars=40)
    assert run.reject(leaky).code is RejectCode.INVALID_PAYLOAD
    answer = run.end(turn, chars=None)
    assert answer is not None
    sealed = run.state.console.messages[answer]
    assert sealed.sealed and sealed.chars is None
    assert run.state.console.turns[turn].chars is None
    past = run.dispatch_payload(second, 1)
    assert run.reject(past).code is RejectCode.INVALID_PAYLOAD
    before = run.dispatch(second, 1, upto=sealed.seq - 1)
    run.start(before)
    reveal = ConsoleRoundRevealed(conversation=conversation, round=1)
    assert run.reject(reveal).code is RejectCode.ILLEGAL_TRANSITION
    run.end(before, chars=None)
    run.do(reveal)
    revealed = run.state.console.messages[answer]
    assert not revealed.sealed and revealed.revealed_seq == run.seq
    assert stream_visible(run.state, turn)
    assert run.reject(reveal).code is RejectCode.ILLEGAL_TRANSITION


def test_a_revealed_answer_is_read_again_by_id_without_a_new_seq() -> None:
    run, conversation, _first, second, turn = blind_round()
    answer = run.end(turn, chars=None)
    assert answer is not None
    seen = run.seq
    other = run.dispatch(second, 1, upto=run.state.console.messages[answer].seq - 1)
    run.start(other)
    run.end(other, chars=None)
    assert answer not in changed_messages(run.state, conversation, seen)
    run.do(ConsoleRoundRevealed(conversation=conversation, round=1))
    assert answer in changed_messages(run.state, conversation, seen)
    assert changed_messages(run.state, conversation, run.seq) == ()
    assert run.state.console.messages[answer].seq <= seen


def test_a_failed_or_stopped_member_counts_as_ended_for_the_reveal() -> None:
    run, conversation, _first, second, turn = blind_round()
    run.do(ConsoleStopRequested(turn=turn), CONSOLE)
    run.end(turn, TurnOutcome.STOPPED, TurnEndReason.STOPPED, answer=True, chars=None)
    other = run.dispatch(second, 1, upto=run.state.console.turns[turn].dispatched_seq)
    run.end(other, TurnOutcome.FAILED, TurnEndReason.SEND_FAILED, answer=False, chars=None)
    run.do(ConsoleRoundRevealed(conversation=conversation, round=1))


def test_approvals_take_one_answer_and_close_before_the_turn() -> None:
    run, conversation, member = one_member()
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    with pytest.raises(InvalidEventError):
        run.open_approval(turn)
    run.start(turn)
    first = run.open_approval(turn)
    assert member_status(run.state, member) is MemberStatus.AWAITING_APPROVAL
    assert run.reject(run.end_payload(turn)).code is RejectCode.ILLEGAL_TRANSITION
    run.close_approval(first, ApprovalOutcome.ALLOWED, "allow_once")
    with pytest.raises(InvalidEventError):
        run.close_approval(first, ApprovalOutcome.DENIED, "deny")
    second = run.open_approval(turn)
    run.close_approval(second, ApprovalOutcome.EXPIRED)
    run.end(turn)
    assert run.state.console.approvals[first].outcome is ApprovalOutcome.ALLOWED
    assert run.state.console.approvals[second].outcome is ApprovalOutcome.EXPIRED


def test_an_approval_is_answered_by_the_page_only_and_a_late_answer_finds_it_closed() -> None:
    run, conversation, member = one_member()
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    approval = run.open_approval(turn)
    by_model = ConsoleApprovalClosed(
        approval=approval, outcome=ApprovalOutcome.ALLOWED, option="allow", at=AT
    )
    assert run.reject(by_model, UserActor(entry="mcp")).code is RejectCode.NOT_AUTHORIZED
    no_option = ConsoleApprovalClosed(approval=approval, outcome=ApprovalOutcome.ALLOWED, at=AT)
    assert run.reject(no_option, CONSOLE).code is RejectCode.INVALID_PAYLOAD
    run.close_approval(approval, ApprovalOutcome.CANCELLED)
    run.end(turn)
    assert run.reject(by_model, CONSOLE).code is RejectCode.ILLEGAL_TRANSITION


def test_a_restart_ends_everything_open_without_sending_again() -> None:
    run = ConsoleRun()
    conversation = run.conversation()
    started = run.member(conversation)
    sent = run.member(conversation, Vendor.CODEX)
    run.post(conversation, [started, sent], RoundMode.ORDERED)
    run.bind(started, "s-a")
    run.bind(sent, "s-b")
    running = run.dispatch(started, 1)
    run.start(running)
    approval = run.open_approval(running)
    unconfirmed = run.dispatch(sent, 1)
    upto = run.state.console.turns[unconfirmed].upto_seq
    payloads = restart_payloads(run.state, AT)
    assert [type(p).__name__ for p in payloads] == [
        "ConsoleApprovalClosed",
        "ConsoleTurnEnded",
        "ConsoleTurnEnded",
        "ConsoleSessionReleased",
        "ConsoleSessionReleased",
    ]
    for payload in payloads:
        run.do(payload)
    console = run.state.console
    assert console.approvals[approval].outcome is ApprovalOutcome.CANCELLED
    assert console.turns[running].reason_code is TurnEndReason.RESTART
    assert console.turns[unconfirmed].reason_code is TurnEndReason.DELIVERY_UNKNOWN
    assert all(t.outcome is TurnOutcome.INTERRUPTED for t in console.turns.values())
    assert console.members[sent].unconfirmed_upto == upto
    assert not any(m.live or m.active_turn for m in console.members.values())
    assert restart_payloads(run.state, AT) == ()


def test_moving_a_busy_conversation_is_refused() -> None:
    run, conversation, member = one_member()
    run.do(ConsoleProjectSaved(project="P-0001"), CONSOLE)
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    move = ConsoleConversationSaved(conversation=conversation, project="P-0001")
    assert busy_reason(run.state, conversation) is not None
    assert run.reject(move, CONSOLE).code is RejectCode.CONFLICT
    run.start(turn)
    run.end(turn)
    assert busy_reason(run.state, conversation) is None
    run.do(move, CONSOLE)
    assert run.state.console.conversations[conversation].project == "P-0001"


def test_resending_the_history_resets_the_cursor_of_the_current_generation() -> None:
    run, conversation, member = one_member()
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    reset = ConsoleHistoryReset(member=member)
    assert run.reject(reset, CONSOLE).code is RejectCode.ILLEGAL_TRANSITION
    run.end(turn)
    run.do(reset, CONSOLE)
    record = run.state.console.members[member]
    assert (record.cursor, record.generation) == (0, 1)


def test_a_member_skipped_for_three_rounds_is_still_owed_everything() -> None:
    run = ConsoleRun()
    conversation = run.conversation()
    talker = run.member(conversation)
    quiet = run.member(conversation, Vendor.CODEX)
    run.bind(talker, "s-a")
    run.bind(quiet, "s-b")
    for number in (1, 2, 3):
        run.post(conversation, [talker])
        run.answer(talker, number)
    assert run.state.console.members[quiet].cursor == 0
    run.post(conversation, [quiet])
    assert pending_rounds(run.state, quiet) == (4,)
    turn = run.dispatch(quiet, 4)
    run.start(turn)
    assert run.state.console.members[quiet].cursor == run.state.console.turns[turn].upto_seq
    assert run.state.console.members[talker].cursor < run.seq


def test_two_conversations_with_the_same_vendor_do_not_share_anything() -> None:
    run = ConsoleRun()
    a = run.conversation()
    b = run.conversation()
    ma = run.member(a)
    mb = run.member(b)
    run.post(a, [ma])
    run.post(b, [mb])
    run.bind(ma, "s-a")
    run.bind(mb, "s-b")
    ta = run.dispatch(ma, 1)
    tb = run.dispatch(mb, 1)
    run.start(ta)
    run.do(ConsoleStopRequested(turn=tb), CONSOLE)
    assert run.state.console.members[mb].cursor == 0
    assert not run.state.console.turns[ta].stopping
    assert ta.startswith(a) and tb.startswith(b)
    assert changed_turns(run.state, a, 0) == (ta,)


def test_a_turn_that_could_not_open_a_session_ends_unsent() -> None:
    run, conversation, member = one_member()
    run.post(conversation, [member])
    ended = ConsoleTurnEnded(
        turn=f"{conversation}.t1",
        member=member,
        round=1,
        outcome=TurnOutcome.FAILED,
        reason_code=TurnEndReason.OPEN_FAILED,
        at=AT,
    )
    wrong = ended.model_copy(update={"reason_code": TurnEndReason.SEND_FAILED})
    assert run.reject(wrong).code is RejectCode.UNKNOWN_OBJECT
    run.do(ended)
    assert run.state.console.turns[ended.turn].phase is TurnPhase.ENDED
    assert pending_rounds(run.state, member) == ()


def test_a_rate_limit_pauses_the_member_and_a_dispatch_needs_a_live_unbusy_session() -> None:
    run, conversation, member = one_member()
    run.post(conversation, [member])
    unbound = run.dispatch_payload(member, 1).model_copy(update={"generation": 1})
    assert run.reject(unbound).code is RejectCode.ILLEGAL_TRANSITION
    run.bind(member)
    turn = run.dispatch(member, 1)
    assert run.reject(run.dispatch_payload(member, 1)).code is RejectCode.CONFLICT
    run.start(turn)
    run.end(turn, TurnOutcome.FAILED, TurnEndReason.RATE_LIMITED, answer=True, chars=3)
    assert member_status(run.state, member) is MemberStatus.PAUSED
    assert run.state.console.messages[f"{conversation}.n2"].chars == 3


# ---------------------------------------------------------------------------- review fixes


def ordered_pair() -> tuple[ConsoleRun, str, str, str]:
    run = ConsoleRun()
    conversation = run.conversation()
    first = run.member(conversation)
    second = run.member(conversation, Vendor.CODEX)
    run.bind(first, "s-a")
    run.bind(second, "s-b")
    return run, conversation, first, second


def test_an_earlier_answer_after_the_next_round_opened_goes_as_extra_once() -> None:
    """Review item 1: round 1 is A -> B; round 2 for B opens while A still answers round 1."""
    run, conversation, a, b = ordered_pair()
    run.post(conversation, [a, b], RoundMode.ORDERED)
    ta = run.dispatch(a, 1)
    run.start(ta)
    opener2 = run.post(conversation, [b])
    bound = run.state.console.messages[opener2].seq
    answer_a = run.end(ta)
    assert answer_a is not None
    assert delivery_bound(run.state, b, 1) == bound
    assert pending_rounds(run.state, b) == (1, 2)
    past = run.dispatch_payload(b, 1, upto=run.seq)
    assert run.reject(past).code is RejectCode.INVALID_PAYLOAD
    own = run.dispatch_payload(b, 1, extra=[opener2])
    assert run.reject(own).code is RejectCode.INVALID_PAYLOAD
    tb = run.dispatch(b, 1, extra=[answer_a])
    run.start(tb)
    record = run.state.console.members[b]
    assert record.cursor == bound - 1 and record.beyond == (answer_a,)
    run.end(tb)
    again = run.dispatch_payload(b, 2, extra=[answer_a])
    assert run.reject(again).code is RejectCode.INVALID_PAYLOAD
    t2 = run.dispatch(b, 2)
    run.start(t2)
    record = run.state.console.members[b]
    assert record.cursor >= run.state.console.messages[answer_a].seq and record.beyond == ()


def test_unconfirmed_extras_are_marked_and_a_new_generation_forgets_them() -> None:
    run, conversation, a, b = ordered_pair()
    run.post(conversation, [a, b], RoundMode.ORDERED)
    ta = run.dispatch(a, 1)
    run.start(ta)
    run.post(conversation, [b])
    answer_a = run.end(ta)
    assert answer_a is not None
    tb = run.dispatch(b, 1, extra=[answer_a])
    run.end(tb, TurnOutcome.INTERRUPTED, TurnEndReason.DELIVERY_UNKNOWN, answer=False, chars=None)
    record = run.state.console.members[b]
    assert record.beyond == () and record.beyond_unconfirmed == (answer_a,)
    run.do(ConsoleSessionReleased(member=b, generation=1, reason=ReleaseReason.IDLE))
    run.bind(b, "s-b2")
    record = run.state.console.members[b]
    assert (record.cursor, record.beyond, record.beyond_unconfirmed) == (0, (), ())


def test_a_queued_interjection_opens_a_round_the_member_answers_next() -> None:
    """Review item 2: agy refuses a steer; the interjection must not be lost."""
    run, conversation, member = one_member(Vendor.AGY)
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    extra = run.post(conversation, [member], joins_turn=turn)
    run.do(ConsoleInterjected(turn=turn, message=extra, result=SteerResult.QUEUED))
    message = run.state.console.messages[extra]
    assert (message.round, message.steer) == (2, SteerResult.QUEUED)
    assert run.state.console.conversations[conversation].rounds[2].queued_from == turn
    seen = message.steered_seq
    assert seen is not None and extra in changed_messages(run.state, conversation, seen - 1)
    run.end(turn)
    assert pending_rounds(run.state, member) == (2,)
    assert member_status(run.state, member) is MemberStatus.QUEUED
    second = run.dispatch(member, 2)
    run.start(second)
    assert run.state.console.members[member].cursor >= message.seq


def test_an_interjection_settles_before_the_next_turn_and_survives_a_restart() -> None:
    run, conversation, member = one_member(Vendor.CODEX)
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    extra = run.post(conversation, [member], joins_turn=turn)
    run.end(turn)
    assert run.reject(run.dispatch_payload(member, 1)).code is RejectCode.CONFLICT
    late = ConsoleInterjected(turn=turn, message=extra, result=SteerResult.INJECTED)
    assert run.reject(late).code is RejectCode.ILLEGAL_TRANSITION
    payloads = restart_payloads(run.state, AT)
    assert ConsoleInterjected(turn=turn, message=extra, result=SteerResult.UNKNOWN) in payloads
    for payload in payloads:
        run.do(payload)
    assert not pending_rounds(run.state, member)
    again = ConsoleInterjected(turn=turn, message=extra, result=SteerResult.QUEUED)
    assert run.reject(again).code is RejectCode.DUPLICATE


def test_restart_never_queues_a_possibly_accepted_interjection() -> None:
    run, conversation, member = one_member(Vendor.CODEX)
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    extra = run.post(conversation, [member], joins_turn=turn)
    for payload in restart_payloads(run.state, AT):
        run.do(payload)
    state = run.state.console
    assert state.messages[extra].steer is SteerResult.UNKNOWN
    assert state.members[member].unconfirmed_upto == state.messages[extra].seq
    assert not pending_rounds(run.state, member)
    assert not restart_payloads(run.state, AT)


def test_a_steer_cannot_pass_a_waiting_round_of_the_member() -> None:
    run, conversation, member = one_member(Vendor.CODEX)
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    run.start(turn)
    first = run.post(conversation, [member], joins_turn=turn)
    run.do(ConsoleInterjected(turn=turn, message=first, result=SteerResult.QUEUED))
    second = run.post(conversation, [member], joins_turn=turn)
    injected = ConsoleInterjected(
        turn=turn, message=second, result=SteerResult.INJECTED, upto_seq=run.seq
    )
    assert run.reject(injected).code is RejectCode.CONFLICT
    run.do(ConsoleInterjected(turn=turn, message=second, result=SteerResult.QUEUED))
    run.end(turn)
    assert pending_rounds(run.state, member) == (2, 3)


def test_a_restart_reveals_a_blind_round_whose_last_answer_was_written() -> None:
    """Review item 3: crash between the last turn_ended and round_revealed."""
    run, conversation, first, second, turn = blind_round()
    answer = run.end(turn, chars=None)
    assert answer is not None
    other = run.dispatch(second, 1, upto=run.state.console.messages[answer].seq - 1)
    run.start(other)
    assert rounds_to_reveal(run.state) == ()
    run.end(other, chars=None)
    reveal = ConsoleRoundRevealed(conversation=conversation, round=1)
    assert rounds_to_reveal(run.state) == (reveal,)
    payloads = restart_payloads(run.state, AT)
    assert reveal in payloads
    seen = run.seq
    for payload in payloads:
        run.do(payload)
    assert not run.state.console.messages[answer].sealed
    assert answer in changed_messages(run.state, conversation, seen)
    assert set(changed_turns(run.state, conversation, seen)) == {turn, other}
    assert rounds_to_reveal(run.state) == ()
    run.post(conversation, [first])
    run.bind(first, "s-a", resumed=True)
    run.answer(first, 2)


def test_a_restart_ends_the_last_blind_turn_and_then_reveals() -> None:
    run, conversation, _first, second, turn = blind_round()
    answer = run.end(turn, chars=None)
    assert answer is not None
    run.dispatch(second, 1, upto=run.state.console.messages[answer].seq - 1)
    names = [type(p).__name__ for p in restart_payloads(run.state, AT)]
    assert names.index("ConsoleTurnEnded") < names.index("ConsoleRoundRevealed")
    for payload in restart_payloads(run.state, AT):
        run.do(payload)
    assert run.state.console.conversations[conversation].rounds[1].revealed_seq is not None


def test_a_rate_limit_before_acceptance_is_unknown_not_a_confirmation() -> None:
    """Review item 4: an error before positive evidence leaves the cursor, marks the range."""
    run, conversation, member = one_member(Vendor.AGY)
    run.post(conversation, [member])
    run.bind(member)
    turn = run.dispatch(member, 1)
    upto = run.state.console.turns[turn].upto_seq
    run.end(turn, TurnOutcome.FAILED, TurnEndReason.RATE_LIMITED, answer=False, chars=None)
    record = run.state.console.members[member]
    assert (record.cursor, record.unconfirmed_upto) == (0, upto)
    assert member_status(run.state, member) is MemberStatus.PAUSED
