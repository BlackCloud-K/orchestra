"""T-083: Codex as the third chat brain, over the real Codex driver and a fake app-server.

The model's own words and tool calls are scripted by the fake; what is under test is the kernel's
side: who is asked, what the permission rules say, and what Codex is told in answer.
"""

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

from brain_support import CLAUDE, GEMINI, BrainRig, ControlledDriver, make_rig
from codex_support import THREAD, TURN, FakeCodex, fixture, note
from orchestra.drivers.codex import CodexDriver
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
from orchestra.schemas.events import BrainActor, EventType, UserActor
from orchestra.schemas.payloads import ChatMember, ConsentChannel, UserConsent
from process_support import force_kill

from support import mission_spec, poll_until

CODEX = ChatMember.CODEX
CONSOLE = UserActor(entry="console")
COMMAND = "item/commandExecution/requestApproval"
PATCH = "item/fileChange/requestApproval"


def ask_command(request_id: int, original: str) -> dict[str, Any]:
    exe = "C:\\\\Windows\\\\System32\\\\WindowsPowerShell\\\\v1.0\\\\powershell.exe"
    shell = f"\"{exe}\" -Command '{original}'"
    return {
        "id": request_id,
        "method": COMMAND,
        "params": {
            "threadId": THREAD,
            "turnId": TURN,
            "itemId": f"cmd-{request_id}",
            "command": shell,
            "commandActions": [{"type": "unknown", "command": original}],
        },
    }


def ask_patch(request_id: int, path: str) -> list[dict[str, Any]]:
    started = note(
        "item/started",
        threadId=THREAD,
        turnId=TURN,
        item={"type": "fileChange", "id": f"patch-{request_id}", "changes": [{"path": path}]},
    )
    request = {
        "id": request_id,
        "method": PATCH,
        "params": {"threadId": THREAD, "turnId": TURN, "itemId": f"patch-{request_id}"},
    }
    return [started, request]


def finished(text: str) -> list[dict[str, Any]]:
    item = {"type": "agentMessage", "id": "m1", "text": text}
    return [
        note("item/completed", threadId=THREAD, turnId=TURN, item=item),
        note(
            "thread/tokenUsage/updated",
            threadId=THREAD,
            turnId=TURN,
            tokenUsage={
                "last": {"inputTokens": 100, "cachedInputTokens": 40, "outputTokens": 7},
                "total": {"inputTokens": 100, "cachedInputTokens": 40, "outputTokens": 7},
            },
        ),
        note(
            "turn/completed",
            threadId=THREAD,
            turn={"id": TURN, "status": "completed", "items": [item]},
        ),
    ]


def broker_for(project: Path) -> Callable[[Commands, GlobalConfig], PermissionBroker]:
    def build(commands: Commands, config: GlobalConfig) -> PermissionBroker:
        policy = PermissionPolicy(project=str(project), state_dir=str(project / "state"))
        return PermissionBroker(commands, config.chat.permissions, policy)

    return build


async def codex_rig(
    tmp_path: Path, clock: ManualClock, fake: FakeCodex
) -> tuple[BrainRig, CodexDriver]:
    driver = CodexDriver(command=fake.command(), clock=clock, request_timeout=10.0, brain=True)
    drivers = {
        CLAUDE: ControlledDriver(Vendor.CLAUDE, prefix="c"),
        GEMINI: ControlledDriver(Vendor.AGY, prefix="g"),
        CODEX: driver,
    }
    project = tmp_path / "project"
    project.mkdir()
    rig = await make_rig(project, clock, drivers, permissions=broker_for(project))
    return rig, driver


async def shut(rig: BrainRig, driver: CodexDriver, fake: FakeCodex) -> None:
    try:
        await rig.close()
        await asyncio.wait_for(driver.aclose(), 20)
    finally:
        for pid in fake.pids():
            force_kill(pid)


async def ask_codex(rig: BrainRig, text: str = "do it") -> int:
    body = ChatMessageBody.model_validate({"text": text, "mentions": ["codex"]})
    return (await rig.chat.send_user_message(body)).round


def replies(fake: FakeCodex, request_id: int) -> list[dict[str, Any]]:
    return [m for m in fake.received() if m.get("id") == request_id and "method" not in m]


async def reply_of(fake: FakeCodex, request_id: int) -> dict[str, Any]:
    await poll_until(lambda: bool(replies(fake, request_id)))
    return replies(fake, request_id)[0]


def script(fake: FakeCodex, *, before: list[dict[str, Any]], after_steer: list[dict[str, Any]]):
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("thread/resume", result=data["thread_start_result"])
    fake.add("turn/start", result=data["turn_start_result"], before=before)
    fake.add("turn/steer", result={"turnId": TURN}, after=after_steer)


async def test_a_named_codex_answers_and_its_usage_is_booked(
    tmp_path: Path, clock: ManualClock
) -> None:
    fake = FakeCodex(tmp_path / "fake")
    (tmp_path / "fake").mkdir()
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("turn/start", result=data["turn_start_result"], after=finished("Codex here."))
    rig, driver = await codex_rig(tmp_path, clock, fake)
    try:
        round_ = await ask_codex(rig, "who are you?")
        await poll_until(
            lambda: (r := rig.kernel.state.chat.rounds.get(round_)) is not None and CODEX in r.done
        )
        assert "Codex here." in rig.texts("codex", "message")
        assert rig.kernel.state.chat.brains[CODEX].session_id == THREAD
        (start,) = fake.requests("thread/start")
        assert start["params"]["approvalPolicy"] == "untrusted"
        assert start["params"]["approvalsReviewer"] == "user"
        assert start["params"]["sandbox"] == "danger-full-access"
        usage = [e for e in rig.kernel.events() if e.type is EventType.BRAIN_TURN_USAGE]
        assert usage and usage[-1].payload["member"] == "codex"
        assert replay(list(rig.kernel.events())) == rig.kernel.state
    finally:
        await shut(rig, driver, fake)


async def test_codex_claims_the_seat_and_dispatches_like_the_other_brains(
    tmp_path: Path, clock: ManualClock
) -> None:
    fake = FakeCodex(tmp_path / "fake")
    (tmp_path / "fake").mkdir()
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("turn/start", result=data["turn_start_result"], after=finished("ok"))
    rig, driver = await codex_rig(tmp_path, clock, fake)
    try:
        round_ = await ask_codex(rig, "hello")
        await poll_until(
            lambda: (r := rig.kernel.state.chat.rounds.get(round_)) is not None and CODEX in r.done
        )
        from orchestra.schemas.payloads import (  # noqa: PLC0415
            BranchCreated,
            MissionActivated,
            MissionCreated,
            typed_draft,
        )

        kernel = rig.kernel
        user = UserActor(entry="console")
        for payload, branch in (
            (MissionCreated(spec=mission_spec()), None),
            (BranchCreated(title="main"), "B-01"),
            (MissionActivated(), None),
        ):
            await kernel.emit(typed_draft(payload, actor=user, mission="M-0001", branch=branch))
        actor = BrainActor(vendor=Vendor.CODEX, session=THREAD)
        await Commands(kernel).claim_seat("M-0001", actor=actor, entry="chat")
        seat = kernel.state.missions["M-0001"].seat
        assert seat is not None and seat.holder.harness is Vendor.CODEX
        assert seat.holder.entry == "chat" and seat.holder.session_key == THREAD
        # a message with nobody named now goes to the commander, Codex
        sent = await rig.chat.send_user_message(ChatMessageBody(text="status?"))
        assert sent.to == (CODEX,)
    finally:
        await shut(rig, driver, fake)


async def test_commands_patches_and_the_protected_folder_follow_the_rules(
    tmp_path: Path, clock: ManualClock
) -> None:
    fake = FakeCodex(tmp_path / "fake")
    (tmp_path / "fake").mkdir()
    outside = str(tmp_path / "elsewhere" / "x.txt")
    before = [
        ask_command(1, "git status"),
        ask_command(2, "git push origin topic"),
        ask_command(3, "Get-Content .orchestra/events.jsonl"),
        *ask_patch(4, outside),
        *ask_patch(5, str(tmp_path / "project" / "ok.txt")),
    ]
    script(fake, before=before, after_steer=finished("done"))
    rig, driver = await codex_rig(tmp_path, clock, fake)
    try:
        await Commands(rig.kernel).set_presence(away=True, actor=CONSOLE)  # nobody to ask
        await ask_codex(rig)
        assert (await reply_of(fake, 1))["result"] == {"decision": "accept"}  # git status
        assert (await reply_of(fake, 2))["result"] == {"decision": "decline"}  # git push: asks
        assert (await reply_of(fake, 3))["result"] == {"decision": "decline"}  # .orchestra: no
        assert (await reply_of(fake, 4))["result"] == {"decision": "decline"}  # outside: asks
        assert (await reply_of(fake, 5))["result"] == {"decision": "accept"}  # inside: fine
        cards = [
            c.tool_permission
            for c in rig.kernel.state.approvals.values()
            if c.tool_permission is not None
        ]
        summaries = sorted(c.summary for c in cards)
        assert len(cards) == 2 and all(c.brain is Vendor.CODEX for c in cards)
        assert any("git push origin topic" in s for s in summaries)
        assert any("elsewhere" in s for s in summaries)
        # the reasons go into the running turn, once per refusal, after the decisions
        await poll_until(lambda: len(fake.requests("turn/steer")) >= 3)
        notes = [m["params"]["input"][0]["text"] for m in fake.requests("turn/steer")]
        assert any("用户不在" in n for n in notes) and any("固定规则" in n for n in notes)
        assert all(n.startswith("[内核]") for n in notes)
    finally:
        await shut(rig, driver, fake)


async def test_a_push_goes_to_the_user_and_an_allowed_one_may_repeat_once(
    tmp_path: Path, clock: ManualClock
) -> None:
    fake = FakeCodex(tmp_path / "fake")
    (tmp_path / "fake").mkdir()
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    for number in (1, 2, 3):
        fake.add(
            "turn/start",
            result=data["turn_start_result"],
            before=[ask_command(number, "git push origin topic")],
            after=finished(f"turn {number}"),
            times=1,
        )
    fake.add("turn/steer", result={"turnId": TURN})
    rig, driver = await codex_rig(tmp_path, clock, fake)
    commands = Commands(rig.kernel)

    async def answer(*, approved: bool) -> None:
        await poll_until(
            lambda: any(
                c.status is ApprovalStatus.PENDING for c in rig.kernel.state.approvals.values()
            )
        )
        approval = next(
            a for a, c in rig.kernel.state.approvals.items() if c.status is ApprovalStatus.PENDING
        )
        body = ApprovalResolveBody(
            approved=approved, consent=UserConsent(channel=ConsentChannel.CONSOLE)
        )
        await commands.resolve_approval(approval, body, actor=CONSOLE)

    try:
        await ask_codex(rig, "push")
        await answer(approved=True)
        assert (await reply_of(fake, 1))["result"] == {"decision": "accept"}
        # the same call once more needs no new card
        round_ = await ask_codex(rig, "again")
        await poll_until(lambda: bool(replies(fake, 2)))
        assert replies(fake, 2)[0]["result"] == {"decision": "accept"}
        assert len(rig.kernel.state.approvals) == 1
        # a third time asks again, and a no reaches Codex as a decline plus the reason
        await ask_codex(rig, "and again")
        await answer(approved=False)
        assert (await reply_of(fake, 3))["result"] == {"decision": "decline"}
        await poll_until(lambda: bool(fake.requests("turn/steer")))
        assert "用户拒绝了这一步" in fake.requests("turn/steer")[-1]["params"]["input"][0]["text"]
        assert round_ >= 1
    finally:
        await shut(rig, driver, fake)


async def test_when_the_steer_fails_the_reason_comes_as_the_next_message(
    tmp_path: Path, clock: ManualClock
) -> None:
    fake = FakeCodex(tmp_path / "fake")
    (tmp_path / "fake").mkdir()
    data = fixture("normal_turn")
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("turn/steer", error={"code": -32600, "message": "no active turn"})
    fake.add(
        "turn/start",
        result=data["turn_start_result"],
        before=[ask_command(1, "git push origin topic")],
        after=finished("could not push"),
        times=1,
    )
    fake.add("turn/start", result=data["turn_start_result"], after=finished("carrying on"))
    rig, driver = await codex_rig(tmp_path, clock, fake)
    try:
        await Commands(rig.kernel).set_presence(away=True, actor=CONSOLE)
        await ask_codex(rig)
        await poll_until(lambda: len(fake.requests("turn/start")) == 2)
        follow_up = fake.requests("turn/start")[1]["params"]["input"][0]["text"]
        assert follow_up.startswith("[内核] 上一轮这些操作没有执行")
        assert "git push origin topic" in follow_up
    finally:
        await shut(rig, driver, fake)
