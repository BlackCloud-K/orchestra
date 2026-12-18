"""T-079: a brain's CLI asks to use a tool and the answer comes back to it.

The kernel side of both CLIs: the broker judges the request, makes a card, waits for the user (or
does not, when they are away), and answers the CLI. Allow, refuse, time out, stop, away and an
unattended run are covered, and so is telling the brain about an answer that came late.
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.permissions import PermissionPolicy
from orchestra.kernel.reducers.state import ApprovalStatus
from orchestra.kernel.tool_permissions import (
    AWAY_MESSAGE,
    REFUSED_MESSAGE,
    STOPPED_MESSAGE,
    TIMEOUT_MESSAGE,
    PermissionAnswer,
    PermissionBroker,
    permission_notice,
    question_for,
)
from orchestra.schemas.api import ApprovalResolveBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import BrainPermissionsConfig
from orchestra.schemas.events import BrainActor, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    ApprovalResolved,
    BrainSessionStarted,
    ChatMember,
    ConsentChannel,
    UserConsent,
    typed_draft,
)

CLAUDE = BrainActor(vendor=Vendor.CLAUDE, session="s-claude")
GEMINI = BrainActor(vendor=Vendor.AGY, session="s-gemini")
CONSOLE = UserActor(entry="console")
PUSH = ("Bash", {"command": "git push origin topic"})


class Rig:
    def __init__(self, kernel: Kernel, commands: Commands, broker: PermissionBroker) -> None:
        self.kernel = kernel
        self.commands = commands
        self.broker = broker

    async def answer(self, approval: str, *, approved: bool) -> None:
        body = ApprovalResolveBody(
            approved=approved, consent=UserConsent(channel=ConsentChannel.CONSOLE)
        )
        await self.commands.resolve_approval(approval, body, actor=CONSOLE)

    def cards(self) -> list[str]:
        return list(self.kernel.state.approvals)

    async def until_card(self) -> str:
        for _ in range(500):
            if self.kernel.state.approvals:
                return next(iter(self.kernel.state.approvals))
            await asyncio.sleep(0.01)
        raise AssertionError("no card was made")

    def types(self) -> list[EventType]:
        return [e.type for e in self.kernel.events()]


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Rig]:
    async with Kernel.open(tmp_path, clock=clock) as kernel:
        for member, session in ((ChatMember.CLAUDE, "s-claude"), (ChatMember.GEMINI, "s-gemini")):
            started = BrainSessionStarted(
                member=member, session_id=session, model="m", effort="e", thread="thread-1"
            )
            await kernel.emit(typed_draft(started, actor=KernelActor()))
        commands = Commands(kernel)
        policy = PermissionPolicy(project=str(tmp_path), state_dir=str(tmp_path / "state"))

        async def branch() -> str | None:
            return "feature"

        broker = PermissionBroker(commands, BrainPermissionsConfig(), policy, branch_of=branch)
        kernel.subscribe(broker.on_event)
        yield Rig(kernel, commands, broker)


async def test_a_call_the_rules_allow_is_answered_yes_without_a_card(rig: Rig) -> None:
    status = {"toolCall": {"name": "run_command", "rawInput": {"CommandLine": "git status"}}}
    assert (await rig.broker.ask_agy(GEMINI, status)).allow and rig.cards() == []
    # Claude Code only asks when one of its rules says so: the kernel overrules it for a merge
    # that is not onto the mainline, which its rules cannot tell.
    merge = await rig.broker.ask_claude(CLAUDE, "Bash", {"command": "git merge topic"})
    assert merge.allow and rig.cards() == []


async def test_what_is_denied_is_refused_with_no_card_and_no_way_round_it(rig: Rig) -> None:
    answer = await rig.broker.ask_claude(CLAUDE, "Bash", {"command": "cat .orchestra/events.jsonl"})
    assert not answer.allow and "固定规则" in answer.message
    assert rig.cards() == []
    gemini = await rig.broker.ask_agy(
        GEMINI,
        {
            "toolCall": {
                "name": "view_file",
                "rawInput": {"AbsolutePath": ".orchestra/events.jsonl"},
            }
        },
    )
    assert not gemini.allow and rig.cards() == []


async def test_a_session_the_kernel_does_not_host_is_refused(rig: Rig) -> None:
    stranger = BrainActor(vendor=Vendor.CLAUDE, session="native")
    answer = await rig.broker.ask_claude(stranger, *PUSH)
    assert not answer.allow and rig.cards() == []


async def test_the_user_allows_and_the_cli_gets_yes(rig: Rig) -> None:
    task = asyncio.create_task(rig.broker.ask_claude(CLAUDE, *PUSH))
    approval = await rig.until_card()
    card = rig.kernel.state.approvals[approval]
    assert card.tool_permission is not None and card.tool_permission.summary == PUSH[1]["command"]
    assert card.tool_permission.brain is Vendor.CLAUDE and card.tool_permission.thread == "thread-1"
    assert question_for(card.tool_permission) in card.question
    await rig.answer(approval, approved=True)
    assert (await task) == PermissionAnswer.yes()
    assert rig.kernel.state.approvals[approval].status is ApprovalStatus.APPROVED
    assert EventType.TOOL_PERMISSION_DEFERRED not in rig.types()


async def test_the_user_refuses_and_the_cli_is_told_to_try_another_way(rig: Rig) -> None:
    task = asyncio.create_task(rig.broker.ask_claude(CLAUDE, *PUSH))
    approval = await rig.until_card()
    await rig.answer(approval, approved=False)
    answer = await task
    assert not answer.allow and answer.message == REFUSED_MESSAGE
    assert "不要因此停下其他工作" in answer.message


async def test_the_user_answering_in_the_chat_also_ends_the_wait(rig: Rig) -> None:
    task = asyncio.create_task(rig.broker.ask_claude(CLAUDE, *PUSH))
    approval = await rig.until_card()
    asked = rig.kernel.state.approvals[approval].question
    chat = UserConsent(channel=ConsentChannel.CHAT, question=asked, answer="推吧")
    # The brain records the user's words (the command layer checks them against the chat; the
    # reducer's own rule is what is used here, through the event).
    resolved = ApprovalResolved(approval=approval, approved=True, consent=chat)
    await rig.kernel.emit(typed_draft(resolved, actor=CLAUDE))
    assert (await task).allow


async def test_when_the_user_does_not_answer_the_cli_is_told_to_carry_on_and_the_card_stays(
    tmp_path: Path, clock: ManualClock
) -> None:
    async with Kernel.open(tmp_path, clock=clock) as kernel:
        started = BrainSessionStarted(
            member=ChatMember.CLAUDE, session_id="s-claude", model="m", effort="e"
        )
        await kernel.emit(typed_draft(started, actor=KernelActor()))
        policy = PermissionPolicy(project=str(tmp_path), state_dir=str(tmp_path / "state"))
        quick = BrainPermissionsConfig(wait_minutes=0.0005)  # 30 ms
        broker = PermissionBroker(Commands(kernel), quick, policy)
        answer = await broker.ask_claude(CLAUDE, *PUSH)
        assert not answer.allow and answer.message == TIMEOUT_MESSAGE
        (approval,) = kernel.state.approvals
        card = kernel.state.approvals[approval]
        assert card.status is ApprovalStatus.PENDING and card.deferred == "timeout"


async def test_a_card_that_timed_out_can_still_be_allowed_and_the_brain_is_to_be_told(
    rig: Rig,
) -> None:
    quick = PermissionBroker(
        rig.commands,
        BrainPermissionsConfig(wait_minutes=0.0005),
        rig.broker.policy,
    )
    await quick.ask_claude(CLAUDE, *PUSH)
    (approval,) = rig.kernel.state.approvals
    await rig.answer(approval, approved=True)
    card = rig.kernel.state.approvals[approval]
    assert card.status is ApprovalStatus.APPROVED and card.deferred == "timeout"
    assert not card.notified
    text = permission_notice(approval, card)
    assert "用户批准了你之前被搁置的操作" in text and "git push origin topic" in text
    assert "由你判断" in text
    await rig.commands.note_tool_permission(approval)
    assert rig.kernel.state.approvals[approval].notified


async def test_a_refusal_after_the_timeout_tells_the_brain_to_leave_it(rig: Rig) -> None:
    quick = PermissionBroker(
        rig.commands, BrainPermissionsConfig(wait_minutes=0.0005), rig.broker.policy
    )
    await quick.ask_claude(CLAUDE, *PUSH)
    (approval,) = rig.kernel.state.approvals
    await rig.answer(approval, approved=False)
    text = permission_notice(approval, rig.kernel.state.approvals[approval])
    assert "用户拒绝了你之前被搁置的操作" in text and "不要执行" in text


async def test_stopping_the_turn_answers_no_and_closes_the_card(rig: Rig) -> None:
    task = asyncio.create_task(rig.broker.ask_claude(CLAUDE, *PUSH))
    approval = await rig.until_card()
    assert rig.broker.cancel(Vendor.AGY, "thread-1") == 0  # another brain's turn is not touched
    assert rig.broker.cancel(Vendor.CLAUDE, "thread-2") == 0  # nor another conversation's
    assert rig.broker.cancel(Vendor.CLAUDE, "thread-1") == 1
    answer = await task
    assert not answer.allow and answer.message == STOPPED_MESSAGE
    card = rig.kernel.state.approvals[approval]
    assert card.status is ApprovalStatus.REJECTED and card.deferred == "stopped"


async def test_when_the_user_is_away_nobody_waits_and_the_card_goes_on_the_list(rig: Rig) -> None:
    await rig.commands.set_presence(away=True, actor=CONSOLE)
    answer = await asyncio.wait_for(rig.broker.ask_claude(CLAUDE, *PUSH), timeout=5)
    assert not answer.allow and answer.message == AWAY_MESSAGE
    assert "继续做其他不依赖它的工作" in answer.message and "待确认" in answer.message
    (approval,) = rig.kernel.state.approvals
    card = rig.kernel.state.approvals[approval]
    assert card.status is ApprovalStatus.PENDING and card.deferred == "away"
    assert card.tool_permission is not None and card.tool_permission.summary.startswith("git push")
    await rig.answer(approval, approved=True)  # back later: allow, and the brain is told
    assert rig.kernel.state.approvals[approval].status is ApprovalStatus.APPROVED


async def test_gemini_is_judged_by_the_same_rules_and_asked_the_same_way(rig: Rig) -> None:
    run = {"toolCall": {"name": "run_command", "rawInput": {"CommandLine": "git push origin x"}}}
    task = asyncio.create_task(rig.broker.ask_agy(GEMINI, run))
    approval = await rig.until_card()
    card = rig.kernel.state.approvals[approval].tool_permission
    assert card is not None and card.brain is Vendor.AGY
    await rig.answer(approval, approved=True)
    assert (await task).allow
    ordinary = {"toolCall": {"name": "run_command", "rawInput": {"CommandLine": "git status"}}}
    assert (await rig.broker.ask_agy(GEMINI, ordinary)).allow
    ours = {"toolCall": {"name": "call_mcp_tool", "rawInput": {"ServerName": "orchestra"}}}
    assert (await rig.broker.ask_agy(GEMINI, ours)).allow


async def test_a_claude_call_the_cli_asked_about_stays_a_question_unless_a_finer_rule_allows(
    rig: Rig,
) -> None:
    """Claude Code asks for its own reasons too (a protected file): only the merge rule, which it
    cannot express, may overrule it."""
    merge = await rig.broker.ask_claude(CLAUDE, "Bash", {"command": "git merge topic"})
    assert merge.allow  # the checked-out branch is "feature": not the mainline
    task = asyncio.create_task(rig.broker.ask_claude(CLAUDE, "Read", {"file_path": "x.txt"}))
    approval = await rig.until_card()
    assert "CLI" in (rig.kernel.state.approvals[approval].tool_permission.reason or "")  # type: ignore[union-attr]
    await rig.answer(approval, approved=True)
    assert (await task).allow


async def test_a_restart_marks_the_open_questions_so_a_late_answer_reaches_the_brain(
    rig: Rig,
) -> None:
    task = asyncio.create_task(rig.broker.ask_claude(CLAUDE, *PUSH))
    approval = await rig.until_card()
    fresh = PermissionBroker(rig.commands, BrainPermissionsConfig(), rig.broker.policy)
    assert await fresh.recover() == 1  # nobody waits for it in the new process
    assert rig.kernel.state.approvals[approval].deferred == "timeout"
    assert await fresh.recover() == 0
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
