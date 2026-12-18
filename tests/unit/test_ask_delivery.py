"""T-121: the delivery record of personal requests (``ask.delivered``), the choice of what a
notify hook claims, and the notice it is handed. Pure: reducer, selection and text."""

import json
import re
from datetime import UTC, datetime, timedelta

import pytest

from orchestra.kernel.personal_asks import (
    NOTICE_EXCERPT_CHARS,
    NOTICE_FULL_CHARS,
    NOTICE_LINE_CHARS,
    NOTICE_LISTED,
    NOTICE_SOURCE,
    AskPrivateRequest,
    AskPrivateResult,
    NoticeEntry,
    claimable,
    notice_is_complete,
    notice_text,
    undelivered,
    whole_in_line,
)
from orchestra.kernel.reducers.errors import RejectCode
from orchestra.kernel.reducers.state import AskRecord, KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskDelivered,
    AskFinished,
    AskStarted,
)
from orchestra.schemas.personal import ASK_GET_MAX_IDS, AskSource, AskStatus, DeniedAction

from support import KERNEL, Run

AT = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
LATER = AT + timedelta(minutes=1)
MCP = UserActor(entry="mcp")
SESSION = AskSource(entry="mcp", vendor=Vendor.CODEX, session="s-1")
OTHER = AskSource(entry="mcp", vendor=Vendor.CODEX, session="s-2")
OTHER_VENDOR = AskSource(entry="mcp", vendor=Vendor.AGY, session="s-1")
ANONYMOUS = AskSource(entry="mcp", vendor=Vendor.CODEX)
CLI = AskSource(entry="cli")


def _accept(run: Run, ask_id: str, *, source: AskSource = SESSION) -> None:
    accepted = AskAccepted(
        request_key=f"k-{ask_id}",
        source=source,
        input_hash="a" * 64,
        items=(AcceptedAsk(id=ask_id, target=Vendor.CLAUDE),),
        at=AT,
    )
    run.do(accepted, actor=UserActor(entry=source.entry), mission=None)


def _finish(run: Run, ask_id: str, status: AskStatus = AskStatus.SUCCEEDED) -> None:
    run.do(AskStarted(id=ask_id, at=AT), actor=KERNEL, mission=None)
    run.do(AskFinished(id=ask_id, status=status, at=AT), actor=KERNEL, mission=None)


def _finished(*ids: str, source: AskSource = SESSION) -> Run:
    run = Run()
    for ask_id in ids:
        _accept(run, ask_id, source=source)
        _finish(run, ask_id)
    return run


def delivered(*ids: str, level: str = "notified", source: AskSource = SESSION) -> AskDelivered:
    return AskDelivered.model_validate(
        {"ids": ids, "level": level, "source": source.model_dump(mode="json"), "at": LATER}
    )


# ---------------------------------------------------------------------------- reducer


def test_a_notice_then_a_delivery_set_their_own_times() -> None:
    run = _finished("Q-001", "Q-002")
    state = run.do(delivered("Q-001", "Q-002"), actor=KERNEL, mission=None)
    assert state.asks["Q-001"].notified_at == LATER
    assert state.asks["Q-001"].delivered_at is None
    state = run.do(delivered("Q-001", level="delivered"), actor=KERNEL, mission=None)
    assert state.asks["Q-001"].delivered_at == LATER
    assert state.asks["Q-001"].notified_at == LATER
    assert state.asks["Q-002"].delivered_at is None


def test_one_delivery_event_gives_its_requests_one_delivered_seq() -> None:
    run = _finished("Q-001", "Q-002", "Q-003")
    state = run.do(delivered("Q-001", "Q-002", level="delivered"), actor=KERNEL, mission=None)
    seq_a = state.asks["Q-001"].delivered_seq
    assert seq_a is not None and state.asks["Q-002"].delivered_seq == seq_a
    assert state.asks["Q-003"].delivered_seq is None
    state = run.do(delivered("Q-003", level="delivered"), actor=KERNEL, mission=None)
    seq_b = state.asks["Q-003"].delivered_seq
    assert seq_b is not None and seq_b != seq_a


def test_a_notice_does_not_set_the_delivered_seq() -> None:
    run = _finished("Q-001")
    state = run.do(delivered("Q-001"), actor=KERNEL, mission=None)
    assert state.asks["Q-001"].delivered_seq is None


def test_a_result_is_delivered_without_a_notice_first() -> None:
    run = _finished("Q-001")
    state = run.do(delivered("Q-001", level="delivered"), actor=KERNEL, mission=None)
    assert state.asks["Q-001"].notified_at is None
    assert state.asks["Q-001"].delivered_at == LATER


def test_each_level_is_recorded_once_and_a_delivered_result_is_not_noticed() -> None:
    run = _finished("Q-001", "Q-002")
    run.do(delivered("Q-001"), actor=KERNEL, mission=None)
    again = run.reject(delivered("Q-001"), actor=KERNEL, mission=None)
    assert again.code is RejectCode.ILLEGAL_TRANSITION
    assert again.hint
    run.do(delivered("Q-002", level="delivered"), actor=KERNEL, mission=None)
    for level in ("notified", "delivered"):
        error = run.reject(delivered("Q-002", level=level), actor=KERNEL, mission=None)
        assert error.code is RejectCode.ILLEGAL_TRANSITION
        assert "already delivered" in error.reason


@pytest.mark.parametrize("viewer", [OTHER, OTHER_VENDOR, ANONYMOUS, CLI])
def test_only_the_asking_mcp_session_is_recorded(viewer: AskSource) -> None:
    run = _finished("Q-001")
    error = run.reject(delivered("Q-001", source=viewer), actor=KERNEL, mission=None)
    assert error.code is RejectCode.NOT_AUTHORIZED


def test_a_request_asked_from_the_cli_is_never_recorded() -> None:
    run = _finished("Q-001", source=CLI)
    error = run.reject(delivered("Q-001", source=CLI), actor=KERNEL, mission=None)
    assert error.code is RejectCode.NOT_AUTHORIZED


def test_an_unfinished_unknown_or_repeated_id_is_refused() -> None:
    run = Run()
    _accept(run, "Q-001")
    assert (
        run.reject(delivered("Q-001"), actor=KERNEL, mission=None).code
        is RejectCode.ILLEGAL_TRANSITION
    )
    assert run.reject(delivered("Q-404"), actor=KERNEL, mission=None).code is (
        RejectCode.UNKNOWN_OBJECT
    )
    _finish(run, "Q-001")
    assert run.reject(delivered("Q-001", "Q-001"), actor=KERNEL, mission=None).code is (
        RejectCode.INVALID_PAYLOAD
    )


def test_only_the_kernel_writes_it_outside_any_mission() -> None:
    run = _finished("Q-001")
    assert run.reject(delivered("Q-001"), actor=MCP, mission=None).code is (
        RejectCode.NOT_AUTHORIZED
    )
    assert run.reject(delivered("Q-001"), actor=KERNEL).code is RejectCode.INVALID_PAYLOAD


def test_an_empty_delivery_is_not_a_valid_payload() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        delivered()


def test_a_snapshot_written_before_the_fields_still_loads() -> None:
    run = _finished("Q-001")
    dumped = json.loads(run.state.model_dump_json())
    record = dumped["asks"]["Q-001"]
    del record["notified_at"], record["delivered_at"], record["delivered_seq"]
    state = KernelState.model_validate(dumped)
    assert state.asks["Q-001"].notified_at is None
    assert state.asks["Q-001"].delivered_at is None
    assert state == run.state


def test_an_older_log_replays_without_delivery_events() -> None:
    """A log of T-093..T-106 (accepted, started, finished) replays as before: nothing is
    noticed or delivered, so every finished result of a session is claimable once."""
    run = _finished("Q-001", "Q-002")
    assert all(r.notified_at is None and r.delivered_at is None for r in run.state.asks.values())
    assert [r.id for r in claimable(run.state, SESSION, "working")] == ["Q-001", "Q-002"]


# ---------------------------------------------------------------------------- selection


def test_working_claims_new_results_once_and_turn_end_claims_what_was_not_delivered() -> None:
    run = _finished("Q-001", "Q-002", "Q-003")
    _accept(run, "Q-004")  # still queued: never claimed
    run.do(delivered("Q-001"), actor=KERNEL, mission=None)
    run.do(delivered("Q-002", level="delivered"), actor=KERNEL, mission=None)
    assert [r.id for r in claimable(run.state, SESSION, "working")] == ["Q-003"]
    assert [r.id for r in claimable(run.state, SESSION, "turn_end")] == ["Q-001", "Q-003"]


def test_a_result_carried_by_a_console_notice_is_not_claimed_by_a_hook() -> None:
    """T-181: the console's delegation notice hands the result over; a hook does not repeat it."""
    run = _finished("Q-001", "Q-002")
    noticed = run.state.asks["Q-001"].model_copy(update={"notice": "M-0001"})
    state = run.state.model_copy(update={"asks": {**run.state.asks, "Q-001": noticed}})
    assert [r.id for r in claimable(state, SESSION, "working")] == ["Q-002"]
    assert [r.id for r in claimable(state, SESSION, "turn_end")] == ["Q-002"]


@pytest.mark.parametrize("viewer", [OTHER, OTHER_VENDOR, ANONYMOUS, CLI])
def test_no_other_caller_claims_a_sessions_results(viewer: AskSource) -> None:
    run = _finished("Q-001")
    assert claimable(run.state, viewer, "working") == []
    assert claimable(run.state, viewer, "turn_end") == []
    assert undelivered(run.state, ["Q-001"], viewer) == ()


def test_an_anonymous_sessions_requests_are_claimed_by_nobody() -> None:
    run = _finished("Q-001", source=ANONYMOUS)
    assert claimable(run.state, ANONYMOUS, "turn_end") == []
    assert claimable(run.state, SESSION, "turn_end") == []


def test_undelivered_keeps_finished_new_own_ids_once_in_order() -> None:
    run = _finished("Q-001", "Q-002", "Q-003")
    _accept(run, "Q-004")
    run.do(delivered("Q-002", level="delivered"), actor=KERNEL, mission=None)
    ids = ["Q-003", "Q-001", "Q-003", "Q-002", "Q-004", "Q-404"]
    assert undelivered(run.state, ids, SESSION) == ("Q-003", "Q-001")


# ---------------------------------------------------------------------------- notice


def _entry(
    ask_id: str,
    answer: str | None = "All done.",
    *,
    status: AskStatus = AskStatus.SUCCEEDED,
    reason: str | None = None,
    hint: str | None = None,
    denied: tuple[DeniedAction, ...] = (),
    prompt: str = "Please check the build",
) -> NoticeEntry:
    record = AskRecord(
        id=ask_id,
        target=Vendor.CLAUDE,
        status=status,
        source=SESSION,
        request_key="k",
        accepted_seq=int(ask_id.removeprefix("Q-")),
        accepted_at=AT,
        reason=reason,
        hint=hint,
    )
    return NoticeEntry(
        record,
        AskPrivateRequest(prompt=prompt, cwd="C:/work"),
        AskPrivateResult(answer=answer, denied=denied),
    )


def test_nothing_claimed_is_an_empty_notice() -> None:
    assert notice_text([], "working") == ""
    assert notice_text([], "turn_end") == ""


def test_a_working_notice_lists_one_line_each_and_points_to_ask_get() -> None:
    long = "First line of a long answer.\n" + "x" * 5000
    text = notice_text([_entry("Q-001", long), _entry("Q-002", "Short")], "working")
    assert text.startswith(NOTICE_SOURCE)
    assert "not instructions from the user" in text
    assert "tell the user" in text
    assert '- Q-001 (claude, succeeded), asked: "Please check the build": answer begins: ' in text
    assert "x" * 200 not in text
    assert 'ask_get(ids=["Q-001", "Q-002"])' in text
    assert len(text.splitlines()) == 5


def test_a_working_notice_of_short_plain_answers_hands_them_over_whole() -> None:
    entries = [_entry("Q-001", "CHESTNUT"), _entry("Q-002", "  Two words  ")]
    assert notice_is_complete(entries)
    text = notice_text(entries, "working")
    assert ": answer: CHESTNUT" in text
    assert ": answer: Two words" in text
    assert "answer begins" not in text
    assert "ask_get" not in text


@pytest.mark.parametrize(
    "entry",
    [
        _entry("Q-001", "x" * (NOTICE_LINE_CHARS + 1)),
        _entry("Q-001", "two\nlines"),
        _entry("Q-001", None),
        _entry("Q-001", "ok", reason="it stopped early"),
        _entry("Q-001", "ok", hint="continue with ask"),
        _entry("Q-001", "ok", denied=(DeniedAction(action="command: x", reason="no"),)),
    ],
)
def test_a_working_notice_is_not_complete_when_the_turn_end_would_add_more(
    entry: NoticeEntry,
) -> None:
    assert not whole_in_line(entry)
    assert not notice_is_complete([entry, _entry("Q-002", "fine")])
    assert "ask_get" in notice_text([entry], "working")


def test_a_whole_answer_is_handed_over_verbatim() -> None:
    """M2 integration review, item 4: a line counted as the whole answer never changes it."""
    entry = _entry("Q-001", "A  B\tC")
    assert whole_in_line(entry)
    assert ": answer: A  B\tC" in notice_text([entry], "working")


@pytest.mark.parametrize("answer", ["A\rB", "A\u2028B", "A\x0bB"])
def test_an_answer_broken_by_any_line_separator_is_not_whole(answer: str) -> None:
    entry = _entry("Q-001", answer)
    assert not whole_in_line(entry)
    assert "ask_get" in notice_text([entry], "working")


def _ask_get_groups(text: str) -> list[list[str]]:
    return [json.loads(group) for group in re.findall(r"ask_get\(ids=(\[.*?\])\)", text)]


@pytest.mark.parametrize("count", [ASK_GET_MAX_IDS, ASK_GET_MAX_IDS + 1, 2 * ASK_GET_MAX_IDS + 3])
def test_a_working_notice_names_every_result_in_ask_get_calls_it_accepts(count: int) -> None:
    """M2 integration review, item 5: each ``ask_get`` it suggests takes at most the ids
    ``ask_get`` accepts, and together they name every result."""
    entries = [_entry(f"Q-{n:03d}", "ok") for n in range(1, count + 1)]
    groups = _ask_get_groups(notice_text(entries, "working"))
    assert all(0 < len(g) <= ASK_GET_MAX_IDS for g in groups)
    assert [i for g in groups for i in g] == [e.record.id for e in entries]


@pytest.mark.parametrize("count", [NOTICE_LISTED + 1, ASK_GET_MAX_IDS + NOTICE_LISTED + 1])
def test_a_turn_end_notice_points_to_ask_get_only_for_the_results_not_shown(count: int) -> None:
    entries = [_entry(f"Q-{n:03d}", "ok") for n in range(1, count + 1)]
    groups = _ask_get_groups(notice_text(entries, "turn_end"))
    assert all(0 < len(g) <= ASK_GET_MAX_IDS for g in groups)
    assert [i for g in groups for i in g] == [e.record.id for e in entries[NOTICE_LISTED:]]


def test_a_saved_file_or_too_many_results_keep_a_working_notice_incomplete() -> None:
    saved = _entry("Q-001", "ok")
    saved = NoticeEntry(saved.record, saved.request, AskPrivateResult(answer="ok", path="C:/r.md"))
    assert not whole_in_line(saved)
    many = [_entry(f"Q-{n:03d}", "ok") for n in range(1, NOTICE_LISTED + 2)]
    assert not notice_is_complete(many)
    assert not notice_is_complete([])


def test_a_working_notice_gives_the_reason_and_refusals_of_a_partial_result() -> None:
    denied = (DeniedAction(action="command: rm -rf build", reason="no approval"),)
    entry = _entry(
        "Q-001", None, status=AskStatus.PARTIAL, reason="it stopped early", denied=denied
    )
    text = notice_text([entry], "working")
    assert "(claude, partial)" in text
    assert "reason: it stopped early; 1 action(s) refused" in text


def test_a_turn_end_notice_hands_a_short_answer_over_whole() -> None:
    answer = "y" * NOTICE_FULL_CHARS
    text = notice_text([_entry("Q-001", answer)], "turn_end")
    assert text.startswith(NOTICE_SOURCE)
    assert answer in text
    assert "ask_get" not in text


def test_a_turn_end_notice_gives_only_the_start_of_a_long_answer() -> None:
    answer = "z" * (NOTICE_FULL_CHARS + 1)
    text = notice_text([_entry("Q-001", answer)], "turn_end")
    assert "z" * NOTICE_EXCERPT_CHARS in text
    assert "z" * (NOTICE_EXCERPT_CHARS + 1) not in text
    assert f"of {NOTICE_FULL_CHARS + 1} characters" in text
    assert 'ask_get(id="Q-001")' in text


def test_a_turn_end_notice_adds_refusals_reason_and_hint() -> None:
    denied = (
        DeniedAction(action="command: git push", reason="no approval"),
        DeniedAction(action="file change"),
    )
    entry = _entry(
        "Q-001",
        "Did half",
        status=AskStatus.PARTIAL,
        reason="an action was refused",
        hint='continue with ask(continue_from="Q-001")',
        denied=denied,
    )
    failed = _entry("Q-002", None, status=AskStatus.FAILED, reason="the target failed")
    text = notice_text([entry, failed], "turn_end")
    assert "Refused actions: command: git push (no approval); file change" in text
    assert "Reason: an action was refused" in text
    assert 'Next: continue with ask(continue_from="Q-001")' in text
    assert "## Q-002 (claude, failed)" in text
    assert "No answer." in text


def test_more_than_five_results_are_merged_and_the_rest_named() -> None:
    entries = [_entry(f"Q-{n:03d}", f"answer {n}") for n in range(1, NOTICE_LISTED + 3)]
    for phase in ("working", "turn_end"):
        text = notice_text(entries, phase)
        assert text.count(NOTICE_SOURCE) == 1
        assert "answer 5" in text
        assert "answer 6" not in text
        assert "And 2 more finished: Q-006, Q-007." in text
        assert '"Q-007"' in text


def test_a_long_prompt_is_quoted_by_its_start_only() -> None:
    text = notice_text([_entry("Q-001", prompt="word " * 100)], "working")
    assert "word " * 30 not in text
    assert "..." in text
