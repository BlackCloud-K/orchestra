"""T-127 (W0): ``ask.accepted`` carries an optional console parent from the event into the
record; the reducer accepts only what the service would resolve (13.6, review item 1)."""

from datetime import timedelta

from console_support import AT, KERNEL, ConsoleRun
from orchestra.kernel.reducers.console import (
    busy_reason,
    delegation_status,
    delegations,
    parent_for,
)
from orchestra.kernel.reducers.errors import RejectCode
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import AskParent, DelegationStatus, TurnEndReason, TurnOutcome
from orchestra.schemas.events import EventDraft, EventType, UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskDelivered,
    AskFinished,
    AskStarted,
    ConsoleSessionBound,
)
from orchestra.schemas.personal import AskSource, AskStatus, ModelReport

MCP = UserActor(entry="mcp")
HASH = "b" * 64


def accepted(
    ask_id: str, source: AskSource, parent: AskParent | None = None, key: str | None = None
) -> AskAccepted:
    return AskAccepted(
        request_key=key or f"k-{ask_id}",
        source=source,
        input_hash=HASH,
        items=(AcceptedAsk(id=ask_id, target=Vendor.CODEX, model=ModelReport(requested="m")),),
        at=AT,
        parent=parent,
    )


def source(session: str, vendor: Vendor = Vendor.CLAUDE) -> AskSource:
    return AskSource(entry="mcp", vendor=vendor, session=session)


def two_conversations() -> tuple[ConsoleRun, str, str, str]:
    """I-1: two conversations, each with a Claude member on its own session; the first runs."""
    run = ConsoleRun()
    a = run.conversation()
    b = run.conversation()
    ma = run.member(a)
    mb = run.member(b)
    run.post(a, [ma])
    run.bind(ma, "s-a")
    run.bind(mb, "s-b")
    turn = run.dispatch(ma, 1)
    run.start(turn)
    return run, ma, mb, turn


def test_an_ask_written_before_t127_reads_without_a_parent() -> None:
    run = ConsoleRun()
    old = accepted("Q-1", source("s-x")).model_dump(mode="json", exclude={"parent"})
    assert "parent" not in old
    run.run.do_draft(EventDraft(type=EventType.ASK_ACCEPTED, actor=MCP, payload=old))
    assert run.state.asks["Q-1"].parent is None


def test_the_parent_resolved_at_acceptance_reaches_the_record() -> None:
    run, ma, mb, turn = two_conversations()
    parent = parent_for(run.state, source("s-a"))
    assert parent == AskParent(member=ma, turn=turn)
    assert parent_for(run.state, source("s-b")) == AskParent(member=mb, turn=None)
    run.do(accepted("Q-1", source("s-a"), parent), MCP)
    assert run.state.asks["Q-1"].parent == parent
    assert [r.id for r in delegations(run.state, ma.split(".")[0])] == ["Q-1"]
    assert delegations(run.state, mb.split(".")[0]) == []


def test_no_parent_is_guessed_for_an_unknown_or_anonymous_session() -> None:
    run, _, _, _ = two_conversations()
    assert parent_for(run.state, source("s-zzz")) is None
    assert parent_for(run.state, source("s-a", Vendor.CODEX)) is None
    assert parent_for(run.state, AskSource(entry="mcp")) is None
    assert (
        parent_for(run.state, AskSource(entry="cli", vendor=Vendor.CLAUDE, session="s-a")) is None
    )


def test_a_forged_parent_is_refused() -> None:
    run, ma, mb, turn = two_conversations()
    other = run.reject(accepted("Q-1", source("s-a"), AskParent(member=mb)), MCP)
    assert other.code is RejectCode.NOT_AUTHORIZED
    unbound = run.reject(accepted("Q-1", source("s-zzz"), AskParent(member=ma)), MCP)
    assert unbound.code is RejectCode.NOT_AUTHORIZED
    wrong_turn = AskParent(member=mb, turn=turn)
    assert run.reject(accepted("Q-1", source("s-b"), wrong_turn), MCP).code is (
        RejectCode.NOT_AUTHORIZED
    )


def test_a_lost_session_no_longer_claims_asks() -> None:
    run = ConsoleRun()
    conversation = run.conversation()
    member = run.member(conversation)
    run.post(conversation, [member])
    run.bind(member, "s-a")
    turn = run.dispatch(member, 1)
    run.end(turn, TurnOutcome.FAILED, TurnEndReason.RESUME_FAILED, answer=False, chars=None)
    assert parent_for(run.state, source("s-a")) is None


def test_the_delegation_status_needs_a_hand_over_not_a_notice_or_a_look() -> None:
    run, ma, _, turn = two_conversations()
    conversation = ma.split(".")[0]
    run.do(accepted("Q-1", source("s-a"), AskParent(member=ma, turn=turn)), MCP)
    assert delegation_status(run.state.asks["Q-1"]) is DelegationStatus.DISPATCHED
    assert busy_reason(run.state, conversation) is not None
    run.do(AskStarted(id="Q-1", at=AT), KERNEL)
    assert delegation_status(run.state.asks["Q-1"]) is DelegationStatus.RUNNING
    run.do(AskFinished(id="Q-1", status=AskStatus.SUCCEEDED, answer_chars=4, at=AT), KERNEL)
    assert delegation_status(run.state.asks["Q-1"]) is DelegationStatus.DONE_UNCLAIMED
    notice = AskDelivered(ids=("Q-1",), level="notified", source=source("s-a"), at=AT)
    run.do(notice, KERNEL)
    assert delegation_status(run.state.asks["Q-1"]) is DelegationStatus.DONE_UNCLAIMED
    later = AT + timedelta(minutes=1)
    run.do(AskDelivered(ids=("Q-1",), level="delivered", source=source("s-a"), at=later), KERNEL)
    assert delegation_status(run.state.asks["Q-1"]) is DelegationStatus.HANDED_BACK


def test_cancelled_and_failed_delegations_are_shown_as_they_are() -> None:
    run, ma, _, _ = two_conversations()
    for ask_id, status in (("Q-1", AskStatus.CANCELLED), ("Q-2", AskStatus.FAILED)):
        run.do(accepted(ask_id, source("s-a"), parent_for(run.state, source("s-a"))), MCP)
        run.do(AskFinished(id=ask_id, status=status, at=AT), KERNEL)
    statuses = [delegation_status(r) for r in delegations(run.state, ma.split(".")[0])]
    assert statuses == [DelegationStatus.CANCELLED, DelegationStatus.FAILED]


def test_one_native_session_is_bound_to_one_member_even_after_release() -> None:
    """Review item 5: a second member of the same vendor cannot take a session still held by
    another member's generation (open or released but resumable); ambiguity resolves to None."""
    run, ma, _mb, _turn = two_conversations()
    other = run.member(ma.split(".")[0])
    assert run.reject(run_bind(run, other, "s-a")).code is RejectCode.CONFLICT
    assert run.reject(run_bind(run, other, "s-b")).code is RejectCode.CONFLICT
    codex = run.member(ma.split(".")[0], Vendor.CODEX)
    run.bind(codex, "s-a")  # another vendor's id space
    assert parent_for(run.state, source("s-a", Vendor.CODEX)) == AskParent(member=codex)
    run.bind(other, "s-c")
    assert parent_for(run.state, source("s-c")) == AskParent(member=other)


def test_a_lost_session_can_be_bound_by_another_member() -> None:
    run, _ma, mb, _turn = two_conversations()
    run.post(mb.split(".")[0], [mb])
    turn = run.dispatch(mb, 1)
    run.end(turn, TurnOutcome.FAILED, TurnEndReason.RESUME_FAILED, answer=False, chars=None)
    assert parent_for(run.state, source("s-b")) is None
    newcomer = run.member(mb.split(".")[0])
    run.bind(newcomer, "s-b")
    assert parent_for(run.state, source("s-b")) == AskParent(member=newcomer)


def run_bind(run: ConsoleRun, member: str, session: str) -> ConsoleSessionBound:
    record = run.state.console.members[member]
    return ConsoleSessionBound(
        member=member,
        generation=record.generation + 1,
        vendor=record.vendor,
        session=session,
        resumed=False,
        at=AT,
    )
