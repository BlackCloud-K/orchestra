"""T-079: the brain host and the questions a CLI asks about a tool.

The package says whether the user is here; a question left open is answered no when the user
stops the turn; an answer that comes late is told to the brain as a turn of its own; and Gemini's
CLI is wired to the same broker.
"""

import asyncio
from collections.abc import Callable
from pathlib import Path

from pydantic import JsonValue

from brain_support import CLAUDE, GEMINI, BrainRig, ControlledDriver, make_rig
from orchestra.drivers.agy.proc import PermissionHandler
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.permissions import PermissionPolicy
from orchestra.kernel.reducers import replay
from orchestra.kernel.reducers.state import ApprovalStatus
from orchestra.kernel.tool_permissions import PermissionBroker
from orchestra.schemas.api import ApprovalResolveBody
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig
from orchestra.schemas.events import BrainActor, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BrainSessionStarted,
    ConsentChannel,
    UserConsent,
    typed_draft,
)

from support import poll_until

CONSOLE = UserActor(entry="console")
PUSH = ("Bash", {"command": "git push origin topic"})


def make_broker(project: Path) -> Callable[[Commands, GlobalConfig], PermissionBroker]:
    def build(commands: Commands, config: GlobalConfig) -> PermissionBroker:
        policy = PermissionPolicy(project=str(project), state_dir=str(project / "state"))
        return PermissionBroker(commands, config.chat.permissions, policy)

    return build


class AgyLike(ControlledDriver):
    """A scripted Gemini whose driver takes a permission handler, as the real one does."""

    def __init__(self) -> None:
        super().__init__(Vendor.AGY, prefix="g")
        self.handler: PermissionHandler | None = None

    def set_permission_handler(self, handler: PermissionHandler | None) -> None:
        self.handler = handler


async def user_says(rig: BrainRig, text: str) -> int:
    body = ChatMessageBody.model_validate({"text": text, "mentions": ["claude"]})
    return (await rig.chat.send_user_message(body)).round


async def claude_session(rig: BrainRig, claude: ControlledDriver) -> BrainActor:
    """Let Claude answer once so the kernel records its session; return that session's actor."""
    round_ = await user_says(rig, "hello")
    await poll_until(lambda: claude.active() is not None)
    claude.complete("hi")
    await poll_until(
        lambda: (r := rig.kernel.state.chat.rounds.get(round_)) is not None and CLAUDE in r.done
    )
    session = rig.kernel.state.chat.brains[CLAUDE].session_id
    assert session is not None
    return BrainActor(vendor=Vendor.CLAUDE, session=session)


async def test_every_package_says_whether_the_user_is_here(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: ControlledDriver(Vendor.AGY)})
    try:
        await claude_session(rig, claude)
        first = claude.sent[0].text.splitlines()[0]
        assert first.startswith("[本对话的总指挥:") and first.endswith("[用户: 在场]")
        assert rig.host.presence() == "[用户: 在场]"
        await Commands(rig.kernel).set_presence(away=True, actor=CONSOLE)
        assert rig.host.presence() == "[用户: 不在 (我先离开)]"
    finally:
        await rig.close()


async def test_stopping_the_turn_answers_the_open_question_no(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: claude, GEMINI: ControlledDriver(Vendor.AGY)},
        permissions=make_broker(tmp_path),
    )
    try:
        actor = await claude_session(rig, claude)
        assert rig.broker is not None
        broker = rig.broker
        await user_says(rig, "now push")
        await poll_until(lambda: claude.active() is not None)
        question = asyncio.create_task(broker.ask_claude(actor, *PUSH))
        await poll_until(lambda: bool(rig.kernel.state.approvals))
        await rig.host.stop_turns("thread-1")
        answer = await question
        assert not answer.allow and "停止" in answer.message
        (approval,) = rig.kernel.state.approvals
        assert rig.kernel.state.approvals[approval].status is ApprovalStatus.REJECTED
    finally:
        await rig.close()


async def test_a_late_answer_is_told_to_the_brain_once_it_is_idle(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: claude, GEMINI: ControlledDriver(Vendor.AGY)},
        permissions=make_broker(tmp_path),
    )
    try:
        actor = await claude_session(rig, claude)
        assert rig.broker is not None
        commands = Commands(rig.kernel)
        await commands.set_presence(away=True, actor=CONSOLE)
        refused = await rig.broker.ask_claude(actor, *PUSH)  # the user is away: no wait
        assert not refused.allow
        (approval,) = rig.kernel.state.approvals
        sent_before = len(claude.sent)

        body = ApprovalResolveBody(
            approved=True, consent=UserConsent(channel=ConsentChannel.CONSOLE)
        )
        await commands.resolve_approval(approval, body, actor=CONSOLE)
        await poll_until(lambda: len(claude.sent) > sent_before)
        notice = claude.sent[-1].text
        assert notice.startswith(("[用户: 不在", "[用户: 在场]"))
        assert "用户批准了你之前被搁置的操作" in notice and "git push origin topic" in notice
        claude.complete("I will push after the current step.")
        await poll_until(lambda: rig.kernel.state.approvals[approval].notified)
        assert sum(e.type is EventType.TOOL_PERMISSION_NOTIFIED for e in rig.kernel.events()) == 1
    finally:
        await rig.close()


async def test_geminis_driver_gets_the_same_broker_and_it_answers_by_the_rules(
    tmp_path: Path, clock: ManualClock
) -> None:
    gemini = AgyLike()
    rig = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: ControlledDriver(Vendor.CLAUDE), GEMINI: gemini},
        permissions=make_broker(tmp_path),
    )
    try:
        handler = gemini.handler
        assert handler is not None
        started = BrainSessionStarted(
            member=GEMINI, session_id="g-1", model="hydrogen", effort="medium", thread="thread-1"
        )
        await rig.kernel.emit(typed_draft(started, actor=KernelActor()))
        status: dict[str, JsonValue] = {
            "sessionId": "g-1",
            "toolCall": {"name": "run_command", "rawInput": {"CommandLine": "git status"}},
        }
        assert await handler(status) is True
        await Commands(rig.kernel).set_presence(away=True, actor=CONSOLE)  # nobody to ask
        push: dict[str, JsonValue] = {
            "sessionId": "g-1",
            "toolCall": {"name": "run_command", "rawInput": {"CommandLine": "git push"}},
        }
        assert await handler(push) is False
        assert any(
            c.tool_permission is not None and c.tool_permission.brain is Vendor.AGY
            for c in rig.kernel.state.approvals.values()
        )
        assert await handler({"toolCall": {"name": "x"}}) is False  # no session id: refused
    finally:
        await rig.close()


async def test_the_brain_shows_waiting_while_a_question_is_on_the_users_table(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: claude, GEMINI: ControlledDriver(Vendor.AGY)},
        permissions=make_broker(tmp_path),
    )
    try:
        actor = await claude_session(rig, claude)
        assert rig.broker is not None
        await user_says(rig, "now push")
        await poll_until(lambda: claude.active() is not None)
        assert not rig.host.view_of(CLAUDE, "thread-1").waiting
        question = asyncio.create_task(rig.broker.ask_claude(actor, *PUSH))
        await poll_until(lambda: bool(rig.kernel.state.approvals))
        view = rig.host.view_of(CLAUDE, "thread-1")
        assert view.status.value == "answering" and view.waiting
        (approval,) = rig.kernel.state.approvals
        body = ApprovalResolveBody(
            approved=False, consent=UserConsent(channel=ConsentChannel.CONSOLE)
        )
        await Commands(rig.kernel).resolve_approval(approval, body, actor=CONSOLE)
        assert not (await question).allow
        assert not rig.host.view_of(CLAUDE, "thread-1").waiting
    finally:
        await rig.close()


# ---------------------------------------------------------------------------- agy follow-up (T-079)

AGY_PUSH: dict[str, JsonValue] = {
    "sessionId": "g-1",
    "toolCall": {"name": "run_command", "rawInput": {"CommandLine": "git push origin x"}},
}


async def gemini_rig(
    tmp_path: Path, clock: ManualClock
) -> tuple[BrainRig, AgyLike, ControlledDriver]:
    gemini = AgyLike()
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: gemini}, permissions=make_broker(tmp_path)
    )
    return rig, gemini, claude


async def ask_gemini(rig: BrainRig, text: str) -> int:
    body = ChatMessageBody.model_validate({"text": text, "mentions": ["gemini"]})
    return (await rig.chat.send_user_message(body)).round


async def gemini_turn(rig: BrainRig, gemini: AgyLike, *, refuse: bool) -> None:
    """Wait for a turn of Gemini; it asks for a push (refused: the user is away) if told to."""
    await poll_until(lambda: gemini.active() is not None)
    if refuse:
        handler = gemini.handler
        assert handler is not None
        await Commands(rig.kernel).set_presence(away=True, actor=CONSOLE)  # refused at once
        started = rig.kernel.state.chat.brains[GEMINI].session_id
        params: dict[str, JsonValue] = {**AGY_PUSH, "sessionId": started or ""}
        assert await handler(params) is False
    gemini.complete("ended")


def reports(rig: BrainRig) -> list[str]:
    return [t for t in rig.texts("system") if "上一轮这些操作没有执行" in t]


async def test_a_refused_call_ends_the_turn_and_the_kernel_sends_one_follow_up(
    tmp_path: Path, clock: ManualClock
) -> None:
    rig, gemini, _ = await gemini_rig(tmp_path, clock)
    try:
        round_ = await ask_gemini(rig, "push it")
        await gemini_turn(rig, gemini, refuse=True)
        await poll_until(lambda: len(gemini.sent) == 2)
        note = gemini.sent[1].text
        assert note.startswith("[内核] 上一轮这些操作没有执行")
        assert "git push origin x — 用户不在" in note and "继续做剩下不依赖它们的工作" in note
        await gemini_turn(rig, gemini, refuse=False)
        await poll_until(
            lambda: (r := rig.kernel.state.chat.rounds.get(round_)) is not None and GEMINI in r.done
        )
        assert len(gemini.sent) == 2  # a clean turn needs no further follow-up
        assert len(reports(rig)) == 1  # shown in the chat as a kernel note, not a user message
        assert replay(list(rig.kernel.events())) == rig.kernel.state
    finally:
        await rig.close()


async def test_the_follow_ups_stop_after_two_in_a_row(tmp_path: Path, clock: ManualClock) -> None:
    rig, gemini, _ = await gemini_rig(tmp_path, clock)
    try:
        round_ = await ask_gemini(rig, "push it")
        for turns in (1, 2, 3):
            await gemini_turn(rig, gemini, refuse=True)
            if turns < 3:
                await poll_until(lambda n=turns: len(gemini.sent) == n + 1)
        await poll_until(
            lambda: (r := rig.kernel.state.chat.rounds.get(round_)) is not None and GEMINI in r.done
        )
        assert len(gemini.sent) == 3  # the user's message and two follow-ups, no more
        assert len(reports(rig)) == 2
    finally:
        await rig.close()


async def test_no_follow_up_after_a_stop_or_for_claude(tmp_path: Path, clock: ManualClock) -> None:
    rig, gemini, claude = await gemini_rig(tmp_path, clock)
    try:
        round_ = await ask_gemini(rig, "push it")
        await poll_until(lambda: gemini.active() is not None)
        handler = gemini.handler
        assert handler is not None
        await Commands(rig.kernel).set_presence(away=True, actor=CONSOLE)
        session = rig.kernel.state.chat.brains[GEMINI].session_id or ""
        assert await handler({**AGY_PUSH, "sessionId": session}) is False
        await rig.host.stop_turns("thread-1")
        await poll_until(
            lambda: (r := rig.kernel.state.chat.rounds.get(round_)) is not None and GEMINI in r.done
        )
        assert len(gemini.sent) == 1 and not reports(rig)

        actor = await claude_session(rig, claude)  # Claude is refused too, and is not nudged
        assert rig.broker is not None
        sent = len(claude.sent)
        await user_says(rig, "push")
        await poll_until(lambda: claude.active() is not None)
        await Commands(rig.kernel).set_presence(away=True, actor=CONSOLE)
        assert not (await rig.broker.ask_claude(actor, *PUSH)).allow
        claude.complete("skipped")
        await poll_until(lambda: rig.host.view_of(CLAUDE, "thread-1").status.value != "answering")
        assert len(claude.sent) == sent + 1
    finally:
        await rig.close()
