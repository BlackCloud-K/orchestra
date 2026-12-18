"""T-080: a call the user allowed may run once more, identically, without a new card."""

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.permissions import PermissionPolicy
from orchestra.kernel.reducers import replay
from orchestra.kernel.tool_permissions import PermissionBroker
from orchestra.schemas.api import ApprovalResolveBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import BrainPermissionsConfig
from orchestra.schemas.events import BrainActor, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BrainSessionStarted,
    ChatMember,
    ChatThreadCreated,
    ConsentChannel,
    UserConsent,
    typed_draft,
)

CLAUDE = BrainActor(vendor=Vendor.CLAUDE, session="s-claude")
CLAUDE_2 = BrainActor(vendor=Vendor.CLAUDE, session="s-claude-2")
GEMINI = BrainActor(vendor=Vendor.AGY, session="s-gemini")
PUSH = ("Bash", {"command": "git push origin topic"})
PUSH_PADDED = ("Bash", {"command": "  git push origin topic \n"})
OTHER = ("Bash", {"command": "git push origin other"})


class Rig:
    def __init__(self, kernel: Kernel, commands: Commands, broker: PermissionBroker) -> None:
        self.kernel = kernel
        self.commands = commands
        self.broker = broker

    async def answer(self, approval: str, *, approved: bool) -> None:
        body = ApprovalResolveBody(
            approved=approved, consent=UserConsent(channel=ConsentChannel.CONSOLE)
        )
        await self.commands.resolve_approval(approval, body, actor=UserActor(entry="console"))

    async def until_cards(self, count: int) -> None:
        for _ in range(500):
            if len(self.kernel.state.approvals) >= count:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("no card was made")

    async def allowed_on_the_spot(self) -> str:
        """The first call: a card, the user says yes, the CLI is told yes."""
        task = asyncio.create_task(self.broker.ask_claude(CLAUDE, *PUSH))
        await self.until_cards(1)
        approval = next(iter(self.kernel.state.approvals))
        await self.answer(approval, approved=True)
        assert (await task).allow
        return approval

    def count(self, event_type: EventType) -> int:
        return sum(e.type is event_type for e in self.kernel.events())


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Rig]:
    async with Kernel.open(tmp_path, clock=clock) as kernel:
        sessions = (
            (ChatMember.CLAUDE, "s-claude", "thread-1"),
            (ChatMember.GEMINI, "s-gemini", "thread-1"),
        )
        for member, session, thread in sessions:
            started = BrainSessionStarted(
                member=member, session_id=session, model="m", effort="e", thread=thread
            )
            await kernel.emit(typed_draft(started, actor=KernelActor()))
        commands = Commands(kernel)
        policy = PermissionPolicy(project=str(tmp_path), state_dir=str(tmp_path / "state"))
        broker = PermissionBroker(commands, BrainPermissionsConfig(), policy)
        kernel.subscribe(broker.on_event)
        yield Rig(kernel, commands, broker)


async def test_an_allowed_call_runs_once_more_without_a_card(rig: Rig) -> None:
    approval = await rig.allowed_on_the_spot()
    again = await rig.broker.ask_claude(CLAUDE, *PUSH_PADDED)  # ends trimmed: the same call
    assert again.allow
    assert list(rig.kernel.state.approvals) == [approval]  # no new card
    assert rig.kernel.state.approvals[approval].reused
    assert rig.count(EventType.TOOL_PERMISSION_REUSED) == 1


async def test_the_second_repeat_asks_as_usual(rig: Rig) -> None:
    await rig.allowed_on_the_spot()
    assert (await rig.broker.ask_claude(CLAUDE, *PUSH)).allow
    third = asyncio.create_task(rig.broker.ask_claude(CLAUDE, *PUSH))
    await rig.until_cards(2)
    assert not third.done()
    second = list(rig.kernel.state.approvals)[1]
    await rig.answer(second, approved=False)
    assert not (await third).allow


async def test_after_thirty_minutes_it_asks_again(rig: Rig, clock: ManualClock) -> None:
    await rig.allowed_on_the_spot()
    clock.advance(timedelta(minutes=30, seconds=1))
    task = asyncio.create_task(rig.broker.ask_claude(CLAUDE, *PUSH))
    await rig.until_cards(2)
    assert not task.done()
    await rig.answer(list(rig.kernel.state.approvals)[1], approved=False)
    await task


async def test_just_inside_the_time_it_is_still_allowed(rig: Rig, clock: ManualClock) -> None:
    await rig.allowed_on_the_spot()
    clock.advance(timedelta(minutes=29, seconds=59))
    assert (await rig.broker.ask_claude(CLAUDE, *PUSH)).allow


@pytest.mark.parametrize("who", ["other call", "other thread", "other brain"])
async def test_a_different_call_thread_or_brain_asks_as_usual(rig: Rig, who: str) -> None:
    await rig.allowed_on_the_spot()
    if who == "other thread":
        made = ChatThreadCreated(thread="thread-2", title="second")
        await rig.kernel.emit(typed_draft(made, actor=UserActor(entry="console")))
        started = BrainSessionStarted(
            member=ChatMember.CLAUDE,
            session_id="s-claude-2",
            model="m",
            effort="e",
            thread="thread-2",
        )
        await rig.kernel.emit(typed_draft(started, actor=KernelActor()))
    actor, call = {
        "other call": (CLAUDE, OTHER),
        "other thread": (CLAUDE_2, PUSH),
        "other brain": (GEMINI, PUSH),
    }[who]
    task = asyncio.create_task(rig.broker.ask_claude(actor, *call))
    await rig.until_cards(2)
    assert not task.done()
    await rig.answer(list(rig.kernel.state.approvals)[1], approved=False)
    assert not (await task).allow


async def test_a_card_allowed_late_after_a_timeout_allows_the_retry(rig: Rig) -> None:
    quick = PermissionBroker(
        rig.commands, BrainPermissionsConfig(wait_minutes=0.0005), rig.broker.policy
    )
    assert not (await quick.ask_claude(CLAUDE, *PUSH)).allow
    (approval,) = rig.kernel.state.approvals
    await rig.answer(approval, approved=True)  # the listener of ``rig.broker`` grants the repeat
    assert (await rig.broker.ask_claude(CLAUDE, *PUSH)).allow
    assert list(rig.kernel.state.approvals) == [approval]


async def test_a_refused_card_allows_nothing(rig: Rig) -> None:
    task = asyncio.create_task(rig.broker.ask_claude(CLAUDE, *PUSH))
    await rig.until_cards(1)
    await rig.answer(next(iter(rig.kernel.state.approvals)), approved=False)
    await task
    assert rig.count(EventType.TOOL_PERMISSION_REUSE_GRANTED) == 0


async def test_the_minutes_come_from_the_configuration(rig: Rig, clock: ManualClock) -> None:
    short = PermissionBroker(
        rig.commands, BrainPermissionsConfig(reuse_minutes=1), rig.broker.policy
    )
    rig.kernel.subscribe(short.on_event)
    assert BrainPermissionsConfig().reuse_minutes == 30
    # ``rig.broker`` (30 minutes) listens first and grants; ``short`` finds a grant in place.
    approval = await rig.allowed_on_the_spot()
    until = rig.kernel.state.approvals[approval].reuse_until
    assert until is not None and until - clock.now() == timedelta(minutes=30)


async def test_replaying_the_log_gives_the_same_state(rig: Rig) -> None:
    await rig.allowed_on_the_spot()
    await rig.broker.ask_claude(CLAUDE, *PUSH)
    replayed = replay(list(rig.kernel.events()))
    assert replayed.approvals == rig.kernel.state.approvals
    assert rig.count(EventType.TOOL_PERMISSION_REUSE_GRANTED) == 1
