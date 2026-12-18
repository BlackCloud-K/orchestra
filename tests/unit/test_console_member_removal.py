"""T-179: removing a member from a conversation. The reducer keeps the member for the history
and refuses everything new for it; the command refuses while it is busy and closes its
process; the view marks it."""

from pathlib import Path

import pytest
from test_console_commands import body, conversation_with, make, running

from console_support import AT, CONSOLE, KERNEL, ConsoleRun
from orchestra.kernel.reducers.console import busy_reason, delegation_status, parent_for
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import ConsoleMember
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalOutcome,
    AskParent,
    DelegationStatus,
    MemberBody,
    MemberPatch,
    ReleaseReason,
    RoundMode,
)
from orchestra.schemas.events import EventType, UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskFinished,
    AskStarted,
    ConsoleHistoryReset,
    ConsoleMemberRemoved,
    ConsoleMemberSaved,
    ConsoleSessionBound,
    ConsoleSessionReleased,
)
from orchestra.schemas.personal import AskSource, AskStatus, ModelReport

MCP = UserActor(entry="mcp")


def two_members() -> tuple[ConsoleRun, str, str, str]:
    run = ConsoleRun()
    c = run.conversation()
    return run, c, run.member(c), run.member(c)


def remove(run: ConsoleRun, member: str) -> None:
    run.do(ConsoleMemberRemoved(member=member), CONSOLE)


# ---------------------------------------------------------------------------- reducer


def test_removing_keeps_the_member_for_the_history() -> None:
    run, c, m1, m2 = two_members()
    run.post(c, [m1])
    run.bind(m1)
    run.answer(m1, 1)
    remove(run, m1)
    state = run.state.console
    assert state.members[m1].removed is True
    assert state.members[m2].removed is False
    assert state.conversations[c].members == (m1, m2)
    assert any(m.author == m1 for m in state.messages.values())
    assert state.conversations[c].last_member == 2


def test_removed_is_recorded_only_for_the_console_user() -> None:
    run, _c, m1, _m2 = two_members()
    assert run.reject(ConsoleMemberRemoved(member=m1), KERNEL).code is RejectCode.NOT_AUTHORIZED
    assert run.reject(ConsoleMemberRemoved(member=m1), MCP).code is RejectCode.NOT_AUTHORIZED
    unknown = run.reject(ConsoleMemberRemoved(member=f"{m1.split('.')[0]}.m9"), CONSOLE)
    assert unknown.code is RejectCode.UNKNOWN_OBJECT


def test_a_removed_member_is_refused_everything_new() -> None:
    run, c, m1, m2 = two_members()
    run.bind(m1)
    remove(run, m1)
    again = run.reject(ConsoleMemberRemoved(member=m1), CONSOLE)
    assert again.code is RejectCode.ILLEGAL_TRANSITION
    assert "already removed" in again.reason
    saved = run.reject(ConsoleMemberSaved(member=m1, vendor=Vendor.CLAUDE, model="x"), CONSOLE)
    assert saved.code is RejectCode.ILLEGAL_TRANSITION
    assert "Add a new member" in saved.hint
    for recipients in ([m1], [m1, m2]):
        post = run.post_payload(c, recipients)
        assert run.reject(post, CONSOLE).code is RejectCode.ILLEGAL_TRANSITION
    assert run.reject(ConsoleHistoryReset(member=m1), CONSOLE).code is RejectCode.ILLEGAL_TRANSITION
    rebind = ConsoleSessionBound(
        member=m1, generation=2, vendor=Vendor.CLAUDE, session="s-new", resumed=False, at=AT
    )
    assert run.reject(rebind).code is RejectCode.ILLEGAL_TRANSITION
    # Its remaining members and a new member are unaffected.
    run.do(run.post_payload(c, [m2]), CONSOLE)
    newcomer = run.member(c)
    assert newcomer.endswith(".m3")


def test_an_interjection_cannot_name_a_removed_member() -> None:
    run, c, m1, _m2 = two_members()
    run.post(c, [m1])
    run.bind(m1)
    turn = run.dispatch(m1, 1)
    run.start(turn)
    run.end(turn)
    remove(run, m1)
    stale_join = run.post_payload(c, [m1], RoundMode.SINGLE, joins_turn=turn)
    assert run.reject(stale_join, CONSOLE).code in (
        RejectCode.ILLEGAL_TRANSITION,
        RejectCode.CONFLICT,
    )


def test_the_process_of_a_removed_member_can_still_be_released() -> None:
    run, _c, m1, _m2 = two_members()
    generation = run.bind(m1)
    remove(run, m1)
    assert run.state.console.members[m1].live
    run.do(ConsoleSessionReleased(member=m1, generation=generation, reason=ReleaseReason.REMOVED))
    assert not run.state.console.members[m1].live


def test_a_member_that_is_busy_cannot_be_removed() -> None:
    run, c, m1, m2 = two_members()
    run.post(c, [m1, m2])  # both are asked: queued
    queued = run.reject(ConsoleMemberRemoved(member=m1), CONSOLE)
    assert queued.code is RejectCode.CONFLICT
    assert "queued for round 1" in queued.reason
    assert "Stop the current turn" in queued.hint
    run.bind(m1)
    turn = run.dispatch(m1, 1)
    run.start(turn)
    answering = run.reject(ConsoleMemberRemoved(member=m1), CONSOLE)
    assert answering.code is RejectCode.CONFLICT
    assert f"answering ({turn})" in answering.reason
    approval = run.open_approval(turn)  # an open approval is a reason too, never the only one
    assert run.reject(ConsoleMemberRemoved(member=m1), CONSOLE).code is RejectCode.CONFLICT
    run.close_approval(approval, ApprovalOutcome.CANCELLED)
    run.end(turn)
    remove(run, m1)
    assert run.state.console.members[m1].removed
    # The other member, still queued, is as busy as before.
    assert run.reject(ConsoleMemberRemoved(member=m2), CONSOLE).code is RejectCode.CONFLICT


def source(session: str) -> AskSource:
    return AskSource(entry="mcp", vendor=Vendor.CLAUDE, session=session)


def test_delegations_of_a_removed_member_run_on_and_are_not_claimed_again() -> None:
    run, c, m1, m2 = two_members()
    run.bind(m1, "s-1")
    run.bind(m2, "s-2")
    parent = parent_for(run.state, source("s-1"))
    assert parent == AskParent(member=m1, turn=None)
    ask = AskAccepted(
        request_key="k-1",
        source=source("s-1"),
        input_hash="b" * 64,
        items=(AcceptedAsk(id="Q-1", target=Vendor.CODEX, model=ModelReport(requested="m")),),
        at=AT,
        parent=parent,
    )
    run.do(ask, MCP)
    run.do(AskStarted(id="Q-1", at=AT), KERNEL)
    assert busy_reason(run.state, c) is not None  # the delegation, not the member
    remove(run, m1)  # allowed while its delegation runs
    assert delegation_status(run.state.asks["Q-1"]) is DelegationStatus.RUNNING
    run.do(AskFinished(id="Q-1", status=AskStatus.SUCCEEDED, answer_chars=3, at=AT), KERNEL)
    assert run.state.asks["Q-1"].parent == parent
    # Its old session is nobody's parent now; and a new ask from it is refused.
    assert parent_for(run.state, source("s-1")) is None
    assert parent_for(run.state, source("s-2")) == AskParent(member=m2, turn=None)
    late = ask.model_copy(
        update={
            "request_key": "k-2",
            "items": (
                AcceptedAsk(id="Q-2", target=Vendor.CODEX, model=ModelReport(requested="m")),
            ),
        }
    )
    assert run.reject(late, MCP).code is RejectCode.NOT_AUTHORIZED


def test_a_log_without_removals_reads_every_member_as_present() -> None:
    run, _c, m1, _m2 = two_members()
    dumped = run.state.console.members[m1].model_dump(mode="json")
    dumped.pop("removed")
    assert ConsoleMember.model_validate(dumped).removed is False
    assert EventType.CONSOLE_MEMBER_REMOVED.value == "console.member_removed"


# ---------------------------------------------------------------------------- commands


async def test_removing_a_member_writes_one_event_and_closes_its_process(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1, m2) = await conversation_with(env, Vendor.CLAUDE, Vendor.CODEX)
    env.sink.console.bind(m1)
    before = len(env.sink.events)
    await env.commands.remove_member(m1)
    await env.commands.settle()
    assert [e.type for e in env.sink.events[before:]] == [EventType.CONSOLE_MEMBER_REMOVED]
    assert env.host.calls == [("release", m1)]
    view = env.views.conversation(c)
    assert {m.id: m.removed for m in view.members} == {m1: True, m2: False}
    assert env.views.member(m1).removed is True


async def test_a_member_without_a_process_needs_no_release(tmp_path: Path) -> None:
    env = make(tmp_path)
    _c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.remove_member(m1)
    await env.commands.settle()
    assert env.host.calls == []


async def test_a_busy_member_is_refused_with_a_next_step(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.post(c, body("go", m1))
    running(env, m1, 1)
    before = len(env.sink.events)
    with pytest.raises(InvalidEventError) as info:
        await env.commands.remove_member(m1)
    assert info.value.code is RejectCode.CONFLICT
    assert "Stop the current turn" in info.value.hint
    assert len(env.sink.events) == before
    assert ("release", m1) not in env.host.calls
    await env.commands.settle()


async def test_removing_twice_or_an_unknown_member_is_refused(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.remove_member(m1)
    with pytest.raises(InvalidEventError) as again:
        await env.commands.remove_member(m1)
    assert again.value.code is RejectCode.ILLEGAL_TRANSITION
    with pytest.raises(InvalidEventError) as unknown:
        await env.commands.remove_member(f"{c}.m9")
    assert unknown.value.code is RejectCode.UNKNOWN_OBJECT
    await env.commands.settle()


async def test_a_removed_member_cannot_be_patched_or_addressed(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1, m2) = await conversation_with(env, Vendor.CLAUDE, Vendor.CODEX)
    await env.commands.remove_member(m1)
    before = len(env.sink.events)
    for patch in (MemberPatch(name="新名字"), MemberPatch(model="m")):
        with pytest.raises(InvalidEventError) as info:
            await env.commands.patch_member(m1, patch)
        assert info.value.code is RejectCode.ILLEGAL_TRANSITION
    with pytest.raises(InvalidEventError) as posted:
        await env.commands.post(c, body("hi", m1))
    assert posted.value.code is RejectCode.ILLEGAL_TRANSITION
    with pytest.raises(InvalidEventError) as resent:
        await env.commands.resend_history(m1)
    assert resent.value.code is RejectCode.ILLEGAL_TRANSITION
    assert len(env.sink.events) == before
    await env.commands.post(c, body("hi", m2))  # the others go on
    await env.commands.settle()


async def test_the_next_member_takes_a_new_number(tmp_path: Path) -> None:
    env = make(tmp_path)
    c, (m1,) = await conversation_with(env, Vendor.CLAUDE)
    await env.commands.remove_member(m1)
    added = await env.commands.add_member(c, MemberBody(vendor=Vendor.CLAUDE))
    assert added.id == f"{c}.m2"
    assert not added.removed
    await env.commands.settle()
