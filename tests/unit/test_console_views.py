"""T-130 (W2): what the Console V2 page reads. Sealed blind answers, incremental reads around
a reveal, partial answers, member status, approvals and delegated asks."""

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import pytest

from console_support import AT, CONSOLE, ConsoleRun
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.store import FileConsoleStore, StoredMember
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.reducers.console import next_id, restart_payloads, rounds_to_reveal
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import AskRecord, KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalKind,
    ApprovalOption,
    ApprovalOutcome,
    ApprovalPrompt,
    AskParent,
    Capability,
    DelegationStatus,
    MemberStatus,
    RoundMode,
    StoredConversation,
    StoredMessage,
    StoredPartial,
    StoredProject,
    TurnEndReason,
    TurnId,
    TurnOutcome,
    TurnPhase,
)
from orchestra.schemas.payloads import (
    ConsoleProjectSaved,
    ConsoleStopRequested,
    ConsoleTurnProgress,
)
from orchestra.schemas.personal import AskSource, AskStatus, DeniedAction, ModelReport

ANSWER_ONE = "第一位的封存回答 alpha"
ANSWER_TWO = "第二位的封存回答, 更长一些 beta-beta"


class Holder:
    """A state source whose state a test may replace (to add ask records)."""

    def __init__(self, run: ConsoleRun) -> None:
        self.run = run
        self.override: KernelState | None = None

    @property
    def state(self) -> KernelState:
        return self.override if self.override is not None else self.run.state


@dataclass
class Env:
    run: ConsoleRun
    store: FileConsoleStore
    clock: ManualClock
    views: ConsoleViews
    holder: Holder


def make(
    tmp_path: Path,
    *,
    delegate: dict[Vendor, Capability] | None = None,
    unavailable: dict[Vendor, str] | None = None,
) -> Env:
    run = ConsoleRun()
    store = FileConsoleStore(tmp_path / "console")
    clock = ManualClock(AT)
    holder = Holder(run)
    views = ConsoleViews(holder, store, clock, delegate=delegate, unavailable=unavailable)
    return Env(run, store, clock, views, holder)


def post(env: Env, conversation: str, members: list[str], text: str, mode: RoundMode) -> str:
    message = env.run.post(conversation, members, mode)
    env.store.write_message(message, StoredMessage(text=text))
    return message


def answer(env: Env, turn: TurnId, text: str, *, sealed: bool) -> str:
    """Store the answer body, then end the turn with it (the order W3 follows)."""
    message = next_id(env.run.state, turn.split(".")[0], "n")
    env.store.write_message(message, StoredMessage(text=text))
    ended = env.run.end(turn, chars=None if sealed else len(text))
    assert ended == message
    return message


def started(env: Env, member: str, round_number: int, *, upto: int | None = None) -> TurnId:
    record = env.run.state.console.members[member]
    if not record.live:
        env.run.bind(member, session=f"s-{member}")
    turn = env.run.dispatch(member, round_number, upto=upto)
    env.run.start(turn)
    return turn


def reveal(env: Env) -> None:
    for payload in rounds_to_reveal(env.run.state):
        env.run.do(payload)


def leaks(view_json: str) -> bool:
    return any(
        secret in view_json
        for secret in (
            ANSWER_ONE,
            ANSWER_TWO,
            f'"chars":{len(ANSWER_ONE)}',
            f'"chars":{len(ANSWER_TWO)}',
        )
    )


# ---------------------------------------------------------------------------- blind rounds


def test_a_sealed_round_leaks_nothing_and_two_disconnects_miss_nothing(tmp_path: Path) -> None:
    env = make(tmp_path)
    c = env.run.conversation()
    m1, m2 = env.run.member(c), env.run.member(c, Vendor.CODEX)
    opener = post(env, c, [m1, m2], "各自回答", RoundMode.BLIND)
    t1 = started(env, m1, 1)
    n1 = answer(env, t1, ANSWER_ONE, sealed=True)
    t2 = started(env, m2, 1, upto=env.run.state.console.messages[opener].seq)
    env.store.write_partial(t2, StoredPartial(text=ANSWER_TWO[:5], steps=2))
    env.run.do(ConsoleTurnProgress(turn=t2))

    first = env.views.conversation(c)
    assert not leaks(first.model_dump_json())
    by_id = {m.id: m for m in first.messages}
    assert by_id[opener].text == "各自回答"
    assert by_id[n1].sealed
    assert by_id[n1].text == ""
    assert by_id[n1].chars is None
    turns = {t.turn: t for t in first.turns}
    assert turns[t2].partial_text is None
    assert turns[t2].steps is None
    reader_a = first.latest_seq  # disconnect 1: before the last answer

    n2 = answer(env, t2, ANSWER_TWO, sealed=True)
    second = env.views.conversation(c, after_seq=reader_a)
    assert not leaks(second.model_dump_json())
    assert [m.id for m in second.messages] == [n2]
    reader_b = second.latest_seq  # disconnect 2: after the last answer, before the reveal

    reveal(env)
    for after, expected in ((reader_a, [n1, n2]), (reader_b, [n1, n2])):
        view = env.views.conversation(c, after_seq=after)
        got = [m.id for m in view.messages]
        assert got == expected  # no duplicate, none missing
        revealed = {m.id: m for m in view.messages}
        assert revealed[n1].text == ANSWER_ONE
        assert revealed[n1].chars == len(ANSWER_ONE)
        assert revealed[n2].text == ANSWER_TWO
        assert revealed[n1].seq == by_id[n1].seq  # same id and seq: the page replaces it
        assert revealed[n1].revealed_seq is not None
        assert {t.turn for t in view.turns} == {t1, t2}
    assert env.views.conversation(c, after_seq=env.run.seq).messages == ()


def test_revealed_blind_round_preserves_checkpoint_steps_without_partial_text(
    tmp_path: Path,
) -> None:
    env = make(tmp_path)
    c = env.run.conversation()
    m1, m2 = env.run.member(c), env.run.member(c, Vendor.CODEX)
    opener = post(env, c, [m1, m2], "各自回答", RoundMode.BLIND)
    t1 = started(env, m1, 1)
    t2 = started(env, m2, 1, upto=env.run.state.console.messages[opener].seq)
    env.store.write_partial(t1, StoredPartial(text="草稿", steps=5))
    n1 = answer(env, t1, ANSWER_ONE, sealed=True)
    answer(env, t2, ANSWER_TWO, sealed=True)
    before_reveal = env.views.conversation(c).latest_seq

    sealed_turn = next(t for t in env.views.conversation(c).turns if t.turn == t1)
    assert sealed_turn.steps is None
    assert sealed_turn.partial_text is None

    reveal(env)
    after = env.views.conversation(c, after_seq=before_reveal)
    revealed_turn = next(t for t in after.turns if t.turn == t1)
    assert revealed_turn.message == n1
    assert revealed_turn.steps == 5
    assert revealed_turn.partial_text is None
    assert revealed_turn.partial_offset is None


# ---------------------------------------------------------------------------- partial answers


def test_a_partial_answer_is_read_from_its_checkpoint_even_after_a_restart(tmp_path: Path) -> None:
    env = make(tmp_path)
    c = env.run.conversation()
    m1 = env.run.member(c)
    post(env, c, [m1], "写一段", RoundMode.SINGLE)
    turn = started(env, m1, 1)
    env.store.write_partial(turn, StoredPartial(text="写到一半", steps=4))
    env.run.do(ConsoleTurnProgress(turn=turn, chars=4, steps=3))
    view = env.views.conversation(c)
    running = next(t for t in view.turns if t.turn == turn)
    assert running.phase is TurnPhase.STARTED
    assert running.partial_text == "写到一半"
    assert running.partial_offset == 4
    assert running.steps == 4
    for payload in restart_payloads(env.run.state, AT):
        env.run.do(payload)
    after = next(t for t in env.views.conversation(c).turns if t.turn == turn)
    assert after.outcome is TurnOutcome.INTERRUPTED
    assert after.reason_code is TurnEndReason.RESTART
    assert after.partial_text == "写到一半"


def test_a_completed_answer_shows_its_message_not_the_checkpoint(tmp_path: Path) -> None:
    env = make(tmp_path)
    c = env.run.conversation()
    m1 = env.run.member(c)
    post(env, c, [m1], "q", RoundMode.SINGLE)
    turn = started(env, m1, 1)
    env.store.write_partial(turn, StoredPartial(text="半"))
    message = answer(env, turn, "完整回答", sealed=False)
    view = env.views.conversation(c)
    done = next(t for t in view.turns if t.turn == turn)
    assert done.partial_text is None
    assert done.message == message
    reply = next(m for m in view.messages if m.id == message)
    assert reply.author == m1
    assert reply.turn == turn
    assert reply.chars == len("完整回答")
    assert reply.recipients == ()
    assert reply.mode is None


# ---------------------------------------------------------------------------- members


def test_member_status_paused_until_the_reset_then_idle(tmp_path: Path) -> None:
    env = make(tmp_path)
    c = env.run.conversation()
    m1 = env.run.member(c)
    env.store.write_member(m1, StoredMember(name="甲"))
    post(env, c, [m1], "q", RoundMode.SINGLE)
    turn = started(env, m1, 1)
    payload = env.run.end_payload(
        turn, TurnOutcome.FAILED, TurnEndReason.RATE_LIMITED, answer=False, chars=None
    )
    env.run.do(payload.model_copy(update={"resets_at": AT + timedelta(hours=1)}))
    paused = env.views.member(m1)
    assert paused.status is MemberStatus.PAUSED
    assert paused.resets_at == AT + timedelta(hours=1)
    assert paused.reason
    assert paused.name == "甲"
    assert paused.delegate is Capability.UNVERIFIED
    env.clock.advance(timedelta(hours=2))
    later = env.views.member(m1)
    assert later.status is MemberStatus.IDLE
    assert later.resets_at is None
    assert later.reason is None


def test_a_rate_limit_without_reset_time_stays_paused(tmp_path: Path) -> None:
    env = make(tmp_path)
    c = env.run.conversation()
    m1 = env.run.member(c)
    post(env, c, [m1], "q", RoundMode.SINGLE)
    turn = started(env, m1, 1)
    env.run.end(turn, TurnOutcome.FAILED, TurnEndReason.RATE_LIMITED, answer=False, chars=None)
    env.clock.advance(timedelta(days=1))
    assert env.views.member(m1).status is MemberStatus.PAUSED


def test_an_unconfirmed_stop_and_an_unusable_vendor_read_as_unavailable(tmp_path: Path) -> None:
    env = make(
        tmp_path,
        unavailable={Vendor.AGY: "此环境下 Gemini 直连未通过检查"},
        delegate={Vendor.CODEX: Capability.UNAVAILABLE},
    )
    c = env.run.conversation()
    m1, m2 = env.run.member(c), env.run.member(c, Vendor.AGY)
    m3 = env.run.member(c, Vendor.CODEX)
    post(env, c, [m1], "q", RoundMode.SINGLE)
    turn = started(env, m1, 1)
    env.run.do(
        ConsoleStopRequested(turn=turn),
        CONSOLE,
    )
    env.run.end(turn, TurnOutcome.UNCONFIRMED, TurnEndReason.STOP_UNCONFIRMED, answer=False)
    stale = env.views.member(m1)
    assert stale.status is MemberStatus.UNAVAILABLE
    assert stale.reason
    agy = env.views.member(m2)
    assert agy.status is MemberStatus.UNAVAILABLE
    assert agy.reason == "此环境下 Gemini 直连未通过检查"
    assert env.views.member(m3).delegate is Capability.UNAVAILABLE
    with pytest.raises(InvalidEventError) as info:
        env.views.member(f"{c}.m9")
    assert info.value.code is RejectCode.UNKNOWN_OBJECT


# ---------------------------------------------------------------------------- approvals


def _prompt() -> ApprovalPrompt:
    return ApprovalPrompt(
        kind=ApprovalKind.COMMAND,
        title="运行命令",
        detail="git push",
        options=(
            ApprovalOption(id="allow", label="允许", allow=True),
            ApprovalOption(id="deny", label="拒绝", allow=False),
        ),
    )


def test_open_approvals_are_listed_with_their_binding(tmp_path: Path) -> None:
    env = make(tmp_path)
    c = env.run.conversation()
    m1, m2 = env.run.member(c), env.run.member(c, Vendor.CODEX)
    post(env, c, [m1, m2], "q", RoundMode.BLIND)
    t1, t2 = started(env, m1, 1), started(env, m2, 1)
    a1 = env.run.open_approval(t1)
    env.store.write_approval(a1, _prompt())
    a2 = env.run.open_approval(t2)
    env.store.write_approval(a2, _prompt())
    a3 = env.run.open_approval(t2)  # its prompt was never stored: not shown
    listed = env.views.approvals()
    assert [a.approval for a in listed] == [a1, a2]
    assert listed[0].binding.turn == t1
    assert listed[0].binding.generation == 1
    assert listed[0].prompt.detail == "git push"
    env.run.close_approval(a1, ApprovalOutcome.DENIED, "deny")
    env.run.close_approval(a3, ApprovalOutcome.CANCELLED)
    assert [a.approval for a in env.views.conversation(c).approvals] == [a2]
    assert env.views.member(m2).status is MemberStatus.AWAITING_APPROVAL


# ---------------------------------------------------------------------------- delegations


def _ask(
    ask_id: str, seq: int, parent: AskParent | None, status: AskStatus, **extra: object
) -> AskRecord:
    return AskRecord.model_validate(
        {
            "id": ask_id,
            "target": Vendor.CODEX,
            "status": status,
            "source": AskSource(entry="mcp", vendor=Vendor.CLAUDE, session="s-x"),
            "request_key": ask_id,
            "accepted_seq": seq,
            "accepted_at": AT,
            "parent": parent,
            **extra,
        }
    )


def test_delegated_asks_are_shown_under_their_parent_turn(tmp_path: Path) -> None:
    env = make(tmp_path)
    c = env.run.conversation()
    other = env.run.conversation()
    m1 = env.run.member(c)
    o1 = env.run.member(other)
    post(env, c, [m1], "q", RoundMode.SINGLE)
    turn = started(env, m1, 1)
    asks = {
        "Q-3": _ask("Q-3", 3, AskParent(member=m1, turn=turn), AskStatus.SUCCEEDED),
        "Q-1": _ask(
            "Q-1",
            1,
            AskParent(member=m1, turn=turn),
            AskStatus.RUNNING,
            model=ModelReport(requested="gpt-a", resolved="gpt-b"),
        ),
        "Q-2": _ask("Q-2", 2, AskParent(member=m1), AskStatus.SUCCEEDED, delivered_at=AT),
        "Q-4": _ask("Q-4", 4, AskParent(member=o1), AskStatus.QUEUED),
        "Q-5": _ask("Q-5", 5, None, AskStatus.QUEUED),
    }
    env.holder.override = env.run.state.model_copy(update={"asks": asks})
    view = env.views.conversation(c)
    assert [d.ask_id for d in view.delegations] == ["Q-1", "Q-2", "Q-3"]
    by_id = {d.ask_id: d for d in view.delegations}
    assert by_id["Q-1"].status is DelegationStatus.RUNNING
    assert by_id["Q-1"].model == "gpt-b"
    assert by_id["Q-2"].status is DelegationStatus.HANDED_BACK
    assert by_id["Q-3"].status is DelegationStatus.DONE_UNCLAIMED
    assert by_id["Q-3"].parent.turn == turn
    assert [d.ask_id for d in env.views.conversation(other).delegations] == ["Q-4"]
    assert env.views.summary(other).busy  # an open delegated ask keeps it busy


def test_a_delegation_view_carries_what_the_graph_needs(tmp_path: Path) -> None:
    env = make(tmp_path)
    c = env.run.conversation()
    m1 = env.run.member(c)
    post(env, c, [m1], "q", RoundMode.SINGLE)
    turn = started(env, m1, 1)
    later = AT + timedelta(minutes=1)
    parent = AskParent(member=m1, turn=turn)
    asks = {
        "Q-1": _ask(
            "Q-1",
            7,
            parent,
            AskStatus.SUCCEEDED,
            effort="low",
            started_at=AT,
            finished_at=later,
            delivered_at=later,
            delivered_seq=12,
            denied=tuple(DeniedAction(action=f"rm {i}") for i in range(5)),
            reason="why",
        ),
        "Q-2": _ask("Q-2", 7, parent, AskStatus.SUCCEEDED, continue_from="Q-1"),
        "Q-3": _ask("Q-3", 8, parent, AskStatus.SUCCEEDED),  # recorded before T-171
    }
    env.holder.override = env.run.state.model_copy(update={"asks": asks})
    by_id = {d.ask_id: d for d in env.views.conversation(c).delegations}
    one = by_id["Q-1"]
    assert (one.accepted_seq, one.request_key, one.effort) == (7, "Q-1", "low")
    assert (one.started_at, one.finished_at, one.delivered_at) == (AT, later, later)
    assert one.delivered_seq == 12 and one.reason == "why"
    assert one.denied_count == 5 and len(one.denied) == 3
    assert by_id["Q-2"].accepted_seq == 7 and by_id["Q-2"].continue_from == "Q-1"
    old = by_id["Q-3"]
    assert old.delivered_seq is None and old.denied_count == 0 and old.denied == ()


# ---------------------------------------------------------------------------- lists and errors


def test_conversations_list_newest_change_first_with_titles(tmp_path: Path) -> None:
    env = make(tmp_path)
    env.run.do(
        ConsoleProjectSaved(project="P-0001"),
        CONSOLE,
    )
    env.store.write_project("P-0001", StoredProject(title="仓库", path="D:/w"))
    first = env.run.conversation(project="P-0001")
    second = env.run.conversation()
    env.store.write_conversation(first, StoredConversation(title="甲", cwd="D:/w"))
    m1 = env.run.member(first)
    post(env, first, [m1], "q", RoundMode.SINGLE)
    listed = env.views.conversations()
    assert [s.id for s in listed] == [first, second]
    assert listed[0].title == "甲"
    assert listed[1].title == second  # no stored body: the id stands in
    view = env.views.conversation(first)
    assert view.project is not None
    assert view.project.title == "仓库"
    assert env.views.projects()[0].path == "D:/w"
    with pytest.raises(InvalidEventError) as info:
        env.views.conversation("C-0099")
    assert info.value.code is RejectCode.UNKNOWN_OBJECT
    with pytest.raises(InvalidEventError):
        env.views.summary("C-0099")
    with pytest.raises(InvalidEventError):
        env.views.project("P-0042")


def test_a_damaged_or_missing_body_does_not_hide_the_page(tmp_path: Path) -> None:
    env = make(tmp_path)
    env.run.do(
        ConsoleProjectSaved(project="P-0001"),
        CONSOLE,
    )
    c = env.run.conversation()
    m1 = env.run.member(c)
    message = env.run.post(c, [m1])
    path = tmp_path / "console" / "messages" / c / f"{message}.json"
    path.parent.mkdir(parents=True)
    path.write_text("{broken", encoding="utf-8")
    view = env.views.conversation(c)
    shown = next(m for m in view.messages if m.id == message)
    assert shown.text == ""
    assert shown.chars == 5
    assert env.views.project("P-0001").title == "P-0001"
