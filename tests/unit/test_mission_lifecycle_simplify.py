"""T-049: missions are active or completed, several run at once, a conversation commands one,
the model ends a mission only after the user saw the impact, and the commander is woken when the
last order ends."""

# ruff: noqa: E501

import json
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from effects_support import load_policy, runnable
from orchestra.cli.main import app as cli_app
from orchestra.client import KernelClient
from orchestra.kernel.api import create_app
from orchestra.kernel.brain_wake import plan_wake, wake_text
from orchestra.kernel.brains import INSTRUCTIONS
from orchestra.kernel.chat import ChatCommands, resolve_recipients
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.core import Kernel
from orchestra.kernel.identity import conversation_of, thread_mission
from orchestra.kernel.pending import ORDINARY_TYPES, WAKE_TYPES, describe_event
from orchestra.kernel.reducers import RejectCode, reduce, replay
from orchestra.kernel.reducers.missions import unfinished_orders, work_just_finished
from orchestra.kernel.reducers.state import (
    STATE_VERSION,
    ApprovalStatus,
    KernelState,
    MissionStatus,
    TaskRecord,
    TaskStatus,
)
from orchestra.kernel.scheduler import fair_pick, schedule
from orchestra.mcp.tools import TOOLS_BY_NAME, format_completion_preview
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SESSION,
    HEADER_VENDOR,
    ApprovalCreated,
    CompletionPreview,
    MissionProposalResponse,
    PreviewApproval,
    PreviewTask,
    SeatGrant,
    StatusView,
)
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ChatConfig
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.mission import Budget, Commander, MissionProposalSpec, Mode
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BrainSessionStarted,
    ChatMember,
    ChatThreadCreated,
    ConsentChannel,
    IntegrationMerged,
    IntegrationRequested,
    MissionActivated,
    MissionCompleted,
    MissionCreated,
    MissionLifecycleProposal,
    MissionPaused,
    MissionReopened,
    MissionWorkFinished,
    TaskCancelled,
    TaskDispatched,
    UserConsent,
    typed_draft,
)

from support import COMMANDER, TOKEN, Run, mission_spec, task_spec

CONSOLE_DIR = (
    Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static" / "js"
)
PORT = 51277
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = {**AUTH, "X-Orchestra-Entry": "console"}
CONSOLE_USER = UserActor(entry="console")
KERNEL_ACTOR = KernelActor()


def brain(session: str, *, vendor: str = "claude", chat: bool = False) -> dict[str, str]:
    found = {**AUTH, HEADER_ENTRY: "mcp", HEADER_VENDOR: vendor, HEADER_SESSION: session}
    if chat:
        found[HEADER_BRAIN_ENTRY] = "chat"
    return found


def proposal(title: str = "Build feature X", claude_pct: float = 10.0) -> dict[str, Any]:
    return MissionProposalSpec(
        title=title,
        mode=Mode.COLLAB,
        commander=Commander(brain=Vendor.CLAUDE, model="opus"),
        goal="Implement feature X",
        success_criteria=("All tests pass",),
        budget=Budget(claude_weekly_pct=claude_pct, codex_weekly_pct=10.0, agy_weekly_pct=5.0),
    ).model_dump(mode="json")


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


# ---------------------------------------------------------------------------- part 1: two states


def test_the_state_shape_changed_so_the_version_moved() -> None:
    assert STATE_VERSION >= 31


def _proposal_spec() -> MissionProposalSpec:
    return MissionProposalSpec.model_validate(proposal())


def test_an_old_log_with_paused_drafts_and_the_old_resolution_modes_replays_unchanged() -> None:
    """Logs written before T-049: ``mission.created`` makes a draft, a pause makes room for
    another mission, ``pause_and_activate`` / ``draft`` resolve a proposal, reopening goes to
    ``paused``. The reducer still takes all of it."""
    run = Run()
    run.mission("M-0001")
    consent = UserConsent(channel=ConsentChannel.CONSOLE)
    # a proposal approved with pause_and_activate: M-0001 pauses, M-0002 starts
    run.do(
        ApprovalRequested(
            approval="A-0001",
            kind=ApprovalKind.MISSION_PROPOSAL,
            question="propose",
            proposed_mission=_proposal_spec(),
        ),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        ApprovalResolved(
            approval="A-0001", approved=True, consent=consent, resolution_mode="pause_and_activate"
        ),
        actor=CONSOLE_USER,
        mission=None,
    )
    run.do(MissionPaused(reason="paused to activate M-0002"), mission="M-0001")
    run.do(MissionCreated(spec=mission_spec("M-0002")), mission="M-0002")
    run.do(MissionActivated(), mission="M-0002")
    assert run.state.missions["M-0001"].status is MissionStatus.PAUSED
    assert run.state.active_missions == ("M-0002",)
    # a proposal approved as a draft: M-0003 stays a draft next to the active M-0002
    run.do(
        ApprovalRequested(
            approval="A-0002",
            kind=ApprovalKind.MISSION_PROPOSAL,
            question="propose",
            proposed_mission=_proposal_spec(),
        ),
        actor=COMMANDER,
        mission=None,
    )
    run.do(
        ApprovalResolved(
            approval="A-0002", approved=True, consent=consent, resolution_mode="draft"
        ),
        actor=CONSOLE_USER,
        mission=None,
    )
    run.do(MissionCreated(spec=mission_spec("M-0003")), mission="M-0003")
    assert run.state.missions["M-0003"].status is MissionStatus.DRAFT
    # a paused or draft mission is started again with mission.activated
    run.do(MissionActivated(), mission="M-0001")
    run.do(MissionActivated(), mission="M-0003")
    assert run.state.active_missions == ("M-0002", "M-0001", "M-0003")
    # old reopening goes to paused; a new one (activate) goes to active
    run.do(MissionCompleted(), mission="M-0002")
    run.do(MissionReopened(), mission="M-0002")
    assert run.state.missions["M-0002"].status is MissionStatus.PAUSED
    run.do(MissionActivated(), mission="M-0002")
    run.do(MissionCompleted(), mission="M-0002")
    run.do(MissionReopened(activate=True), mission="M-0002")
    assert run.state.missions["M-0002"].status is MissionStatus.ACTIVE
    # the whole log replays to the same state
    assert replay(run.events) == run.state


# ---------------------------------------------------------------------------- the surface


def test_there_is_no_pause_tool_command_or_client_call() -> None:
    assert "mission_pause" not in TOOLS_BY_NAME
    assert not hasattr(KernelClient, "pause_mission")
    result = CliRunner().invoke(cli_app, ["mission", "pause", "M-0001", "--reason", "x"])
    assert result.exit_code != 0
    assert "pause" in result.output.lower()  # "No such command 'pause'"


def test_the_cli_refuses_the_old_proposal_modes_and_explains() -> None:
    result = CliRunner().invoke(
        cli_app, ["mission", "approve-proposal", "A-0001", "--mode", "draft"]
    )
    assert result.exit_code == 1
    assert "草稿" in result.output


async def test_a_proposal_in_auto_creates_an_active_mission_in_one_event_with_no_draft(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    r = await client.post("/mission-proposals", json=proposal(), headers=brain("a"))
    assert r.status_code == 201, r.text
    types = [e.type for e in kernel.events()]
    assert EventType.MISSION_ACTIVATED not in types  # created active, never a draft
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE
    assert MissionProposalResponse.model_validate(r.json()).seat_held is True
    assert not any(
        m.status in (MissionStatus.DRAFT, MissionStatus.PAUSED)
        for m in kernel.state.missions.values()
    )


# ---------------------------------------------------------------------------- part 2: many missions


def test_a_mission_with_nothing_running_is_picked_before_one_with_orders_in_flight() -> None:
    order = ("M-0001", "M-0002")
    queues = {"M-0001": ["a"], "M-0002": ["b"]}
    assert fair_pick(order, queues, {}) == "M-0001"  # a tie goes to the one activated first
    assert fair_pick(order, queues, {"M-0001": 1}) == "M-0002"
    assert fair_pick(order, queues, {"M-0001": 1, "M-0002": 1}) == "M-0001"
    assert fair_pick(order, {"M-0001": [], "M-0002": ["b"]}, {}) == "M-0002"
    assert fair_pick(order, {"M-0001": [], "M-0002": []}, {}) is None


def _two_missions(tmp_path: Path, *, total: int) -> tuple[KernelState, Any]:
    run = Run()
    run.mission("M-0001")
    run.mission("M-0002", seat=False)
    records: dict[str, TaskRecord] = {}
    ready = {"T-0001": "M-0001", "T-0002": "M-0001", "T-0003": "M-0001", "T-0004": "M-0002"}
    for seq, (task, mission) in enumerate(ready.items(), start=10):
        spec = runnable(task).model_copy(update={"mission": mission})
        records[task] = TaskRecord(spec=spec, status=TaskStatus.READY, submitted_seq=seq)
    state = run.state.model_copy(update={"tasks": records})
    configs = load_policy(tmp_path)
    limits = configs.global_config.concurrency.model_copy(
        update={"claude": 9, "codex": 9, "agy": 9, "total": total}
    )
    configs = configs.model_copy(
        update={"global_config": configs.global_config.model_copy(update={"concurrency": limits})}
    )
    return state, configs


def _dispatched(state: KernelState, configs: Any) -> list[str]:
    return [
        TaskDispatched.model_validate(d.payload).task
        for d in schedule(state, configs)
        if d.type is EventType.TASK_DISPATCHED
    ]


def test_two_active_missions_both_get_orders_dispatched(tmp_path: Path) -> None:
    state, configs = _two_missions(tmp_path, total=9)
    assert sorted(_dispatched(state, configs)) == ["T-0001", "T-0002", "T-0003", "T-0004"]
    drafts = schedule(state, configs)
    assert {d.mission for d in drafts} == {"M-0001", "M-0002"}


def test_a_long_queue_cannot_starve_the_other_mission_of_the_shared_slots(tmp_path: Path) -> None:
    """Two slots, three orders waiting in M-0001 (older), one in M-0002: each mission gets one;
    served oldest first, M-0001 would take both."""
    state, configs = _two_missions(tmp_path, total=2)
    assert sorted(_dispatched(state, configs)) == ["T-0001", "T-0004"]


def test_orders_already_running_count_against_their_mission(tmp_path: Path) -> None:
    state, configs = _two_missions(tmp_path, total=3)
    running = state.tasks["T-0001"].model_copy(
        update={"status": TaskStatus.RUNNING, "vendor": Vendor.CODEX}
    )
    state = state.model_copy(update={"tasks": {**state.tasks, "T-0001": running}})
    # 1 running (M-0001), 2 free slots: M-0002 first, then M-0001's oldest
    assert sorted(_dispatched(state, configs)) == ["T-0002", "T-0004"]


def test_the_digest_of_each_mission_is_used_for_its_own_review_gate(tmp_path: Path) -> None:
    state, configs = _two_missions(tmp_path, total=9)
    assert schedule(state, configs, requirements_sha256={"M-0001": "x", "M-0002": "y"})
    assert schedule(state, configs, requirements_sha256="same for both")


async def test_without_a_mission_id_the_kernel_lists_the_active_missions(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    for number in ("M-0001", "M-0002"):
        body = mission_spec(number).model_dump(mode="json")
        assert (
            await client.post("/missions", json=body, params={"activate": "true"})
        ).status_code == 201
    only = await client.get("/status", params={"mission": "M-0002"})
    assert only.status_code == 200
    assert StatusView.model_validate(only.json()).active_missions == ("M-0001", "M-0002")
    assert (await client.get("/status", params={"scope": "all"})).status_code == 200  # the console
    refused = await client.get("/status")
    assert refused.status_code == 409
    body = refused.json()
    assert body["code"] == "ambiguous_mission"
    assert "M-0001" in body["reason"] and "M-0002" in body["reason"]
    assert "mission" in body["hint"]
    # a user's words need a mission too: say which, or record them under the session's own
    utterance = {"harness": "claude", "session_key": "s-1", "text": "hello"}
    refused = await client.post("/utterances", json=utterance, headers=CONSOLE)
    assert refused.status_code == 409 and refused.json()["code"] == "ambiguous_mission"
    named = await client.post(
        "/utterances", json={**utterance, "mission": "M-0002"}, headers=CONSOLE
    )
    assert named.status_code == 201


async def test_with_one_active_mission_nothing_changes_and_the_session_own_mission_wins(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    body = mission_spec("M-0001").model_dump(mode="json")
    await client.post("/missions", json=body, params={"activate": "true"})
    ok = await client.get("/status")
    assert ok.status_code == 200
    assert StatusView.model_validate(ok.json()).active_missions == ("M-0001",)
    # two active missions, but the session commands one: its words belong to it
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "m"})
    assert (
        await client.post("/missions/M-0001/seat:claim", headers=brain("s-1"))
    ).status_code == 200
    body2 = mission_spec("M-0002").model_dump(mode="json")
    await client.post("/missions", json=body2, params={"activate": "true"})
    utterance = {"harness": "claude", "session_key": "s-1", "text": "hello"}
    r = await client.post("/utterances", json=utterance, headers=CONSOLE)
    assert r.status_code == 201, r.text
    saved = [e for e in kernel.events() if e.type is EventType.USER_UTTERANCE]
    assert saved[-1].mission == "M-0001"


# ---------------------------------------------------------------------------- part 3: one conversation


async def test_a_conversation_that_commands_a_mission_cannot_claim_a_second_active_one(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    for number in ("M-0001", "M-0002", "M-0003"):
        body = mission_spec(number).model_dump(mode="json")
        await client.post("/missions", json=body, params={"activate": "true"})
        await client.post(f"/missions/{number}/branches", json={"id": "B-01", "title": "m"})
    first = await client.post("/missions/M-0001/seat:claim", headers=brain("s-1"))
    assert first.status_code == 200
    refused = await client.post("/missions/M-0002/seat:claim", headers=brain("s-1"))
    assert refused.status_code == 409
    body = refused.json()
    assert body["code"] == RejectCode.CONFLICT.value
    assert "本对话已在指挥 M-0001" in body["reason"]
    assert kernel.state.missions["M-0002"].seat is None
    # the refusal is recorded like any other rejected command
    assert [e.type for e in kernel.events()][-1] is EventType.COMMAND_REJECTED
    # another conversation is free to take it
    assert (
        await client.post("/missions/M-0002/seat:claim", headers=brain("s-2"))
    ).status_code == 200
    # the same mission again is not a conflict (the holder gets its token back)
    again = SeatGrant.model_validate(
        (await client.post("/missions/M-0001/seat:claim", headers=brain("s-1"))).json()
    )
    assert again.token
    # a completed mission does not count: once the user ends M-0001 the conversation is free
    assert (await client.post("/missions/M-0001:complete", headers=CONSOLE)).status_code == 200
    freed = await client.post("/missions/M-0003/seat:claim", headers=brain("s-1"))
    assert freed.status_code == 200, freed.text
    assert kernel.state.missions["M-0003"].seat is not None


async def test_a_second_seat_is_refused_through_a_transfer_too(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    for number in ("M-0001", "M-0002"):
        body = mission_spec(number).model_dump(mode="json")
        await client.post("/missions", json=body, params={"activate": "true"})
    await client.post("/missions/M-0001/seat:claim", headers=brain("s-1"))
    to = {"entry": "claude-code", "harness": "claude", "session_key": "s-1"}
    refused = await client.post(
        "/missions/M-0002/seat:transfer",
        json={"to": to, "consent": {"channel": "console"}},
        headers=CONSOLE,
    )
    assert refused.status_code == 409
    assert "本对话已在指挥 M-0001" in refused.json()["reason"]
    assert kernel.state.missions["M-0002"].seat is None


async def _host(kernel: Kernel, member: ChatMember, session: str, thread: str) -> None:
    if thread not in kernel.state.chat.threads:
        await kernel.emit(
            typed_draft(
                ChatThreadCreated(thread=thread, title=thread), actor=UserActor(entry="console")
            )
        )
    started = BrainSessionStarted(
        member=member, session_id=session, model="m", effort="high", thread=thread
    )
    await kernel.emit(typed_draft(started, actor=KernelActor()))


async def test_hosted_brains_count_by_thread_not_by_session(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await _host(kernel, ChatMember.CLAUDE, "claude-1", "thread-1")
    await _host(kernel, ChatMember.GEMINI, "agy-1", "thread-1")
    await _host(kernel, ChatMember.CLAUDE, "claude-2", "thread-2")
    for number in ("M-0001", "M-0002"):
        body = mission_spec(number).model_dump(mode="json")
        await client.post("/missions", json=body, params={"activate": "true"})
    first = await client.post("/missions/M-0001/seat:claim", headers=brain("claude-1", chat=True))
    assert first.status_code == 200
    state = kernel.state
    assert thread_mission(state, "thread-1") == "M-0001"
    assert thread_mission(state, "thread-2") is None
    holder = state.missions["M-0001"].seat
    assert holder is not None and conversation_of(state, holder.holder) == "thread:thread-1"
    # Hydrogen speaks in the same thread: the same conversation, so no second mission for it
    refused = await client.post(
        "/missions/M-0002/seat:claim", headers=brain("agy-1", vendor="agy", chat=True)
    )
    assert refused.status_code == 409
    assert "本对话已在指挥 M-0001" in refused.json()["reason"]
    # a session in another thread is another conversation
    ok = await client.post("/missions/M-0002/seat:claim", headers=brain("claude-2", chat=True))
    assert ok.status_code == 200
    assert thread_mission(kernel.state, "thread-2") == "M-0002"


async def test_chat_follows_the_mission_each_conversation_commands(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await _host(kernel, ChatMember.CLAUDE, "claude-1", "thread-1")
    await _host(kernel, ChatMember.GEMINI, "agy-2", "thread-2")
    for number in ("M-0001", "M-0002"):
        body = mission_spec(number).model_dump(mode="json")
        await client.post("/missions", json=body, params={"activate": "true"})
    await client.post("/missions/M-0001/seat:claim", headers=brain("claude-1", chat=True))
    await client.post(
        "/missions/M-0002/seat:claim", headers=brain("agy-2", vendor="agy", chat=True)
    )
    await _host(kernel, ChatMember.CLAUDE, "claude-3", "thread-3")  # commands nothing
    state = kernel.state
    assert [thread_mission(state, t) for t in ("thread-1", "thread-2", "thread-3")] == [
        "M-0001",
        "M-0002",
        None,
    ]
    # who answers: each conversation's own commander; a conversation with none, the default
    config = ChatConfig()
    assert resolve_recipients(state, (), None, config, thread="thread-1") == (ChatMember.CLAUDE,)
    assert resolve_recipients(state, (), None, config, thread="thread-2") == (ChatMember.GEMINI,)
    assert resolve_recipients(state, (), None, config, thread="thread-3") == (
        config.default_member,
    )
    # what the log records: the message belongs to the mission its conversation commands
    chat = ChatCommands(Commands(kernel))
    for thread, mission in (("thread-1", "M-0001"), ("thread-2", "M-0002"), ("thread-3", None)):
        sent = await chat.send_user_message(ChatMessageBody(text="hi", thread=thread))
        written = next(e for e in kernel.events() if e.seq == sent.seq)
        assert written.mission == mission, thread


async def test_a_mission_proposed_by_a_commander_has_no_commander_and_says_how_to_take_it(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    first = await client.post("/mission-proposals", json=proposal("First"), headers=brain("s-1"))
    assert MissionProposalResponse.model_validate(first.json()).seat_held is True
    second = await client.post("/mission-proposals", json=proposal("Second"), headers=brain("s-1"))
    assert second.status_code == 201, second.text
    res = MissionProposalResponse.model_validate(second.json())
    assert res.mission == "M-0002" and res.activated is True
    assert res.seat_held is False and res.seat_token is None
    assert res.note is not None and "M-0002" in res.note and "没有总指挥" in res.note
    assert "接手 M-0002" in res.note
    assert kernel.state.missions["M-0002"].seat is None
    assert kernel.state.missions["M-0002"].status is MissionStatus.ACTIVE
    # another session proposing gets the seat of its own mission
    third = await client.post("/mission-proposals", json=proposal("Third"), headers=brain("s-2"))
    assert MissionProposalResponse.model_validate(third.json()).seat_held is True
    # and a new conversation takes the orphan over
    taken = await client.post("/missions/M-0002/seat:claim", headers=brain("s-3"))
    assert taken.status_code == 200


async def test_in_ask_mode_the_proposer_that_already_commands_is_told_in_its_next_wake(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await _host(kernel, ChatMember.CLAUDE, "claude-1", "thread-1")
    chat = brain("claude-1", chat=True)
    mission_body = mission_spec("M-0001").model_dump(mode="json")
    await client.post("/missions", json=mission_body, params={"activate": "true"})
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "m"})
    assert (await client.post("/missions/M-0001/seat:claim", headers=chat)).status_code == 200
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE)
    approval = (await client.post("/mission-proposals", json=proposal(), headers=chat)).json()[
        "approval"
    ]
    seq = kernel.state.seq
    ok = await client.post(
        f"/approvals/{approval}:resolve",
        json={"approved": True, "consent": {"channel": "console"}},
        headers=CONSOLE,
    )
    assert ok.status_code == 200, ok.text
    assert kernel.state.missions["M-0002"].status is MissionStatus.ACTIVE
    assert kernel.state.missions["M-0002"].seat is None  # no commander: its proposer has one
    batch, _ = plan_wake(
        kernel.state,
        list(kernel.events()),
        vendor=Vendor.CLAUDE,
        session_id="claude-1",
        now=kernel.clock.now() + timedelta(minutes=5),
        settle=timedelta(seconds=5),
        max_hold=timedelta(seconds=30),
        cursors={"M-0001": seq},
        floor=0,
    )
    assert batch is not None
    text = wake_text(batch)
    assert "M-0002" in text and "没有总指挥" in text and "接手 M-0002" in text


# ---------------------------------------------------------------------------- part 4: completing


async def _commanded(client: httpx.AsyncClient, session: str = "s-1") -> dict[str, str]:
    await client.post("/mission-proposals", json=proposal(), headers=brain(session))
    granted = await client.post("/missions/M-0001/seat:claim", headers=brain(session))
    return {**brain(session), "X-Orchestra-Seat-Token": granted.json()["token"] or ""}


async def test_the_refusal_without_expected_impact_lists_the_impact_and_what_to_do(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    mine = await _commanded(client)
    submitted = await client.post(
        "/tasks",
        json=task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"}),
        headers=mine,
    )
    assert submitted.status_code == 201
    refused = await client.post("/missions/M-0001:complete", json={}, headers=mine)
    assert refused.status_code == 409
    body = refused.json()
    assert body["code"] == "stale_state"
    assert "T-0001" in body["reason"] and "expected_impact" in body["reason"]
    assert "告诉用户" in body["hint"] or "Tell the user" in body["hint"]
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE
    # a different impact than the one the model was told is refused as well
    wrong = await client.post(
        "/missions/M-0001:complete",
        json={"expected_impact": {"withdrawn_tasks": [], "closed_approvals": []}},
        headers=mine,
    )
    assert wrong.status_code == 409 and "T-0001" in wrong.json()["reason"]
    # the user at the console is not bound by this
    assert (await client.post("/missions/M-0001:complete", headers=CONSOLE)).status_code == 200


async def test_the_commander_in_auto_completes_directly_with_the_impact_it_was_shown(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    mine = await _commanded(client)
    await client.post(
        "/tasks",
        json=task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"}),
        headers=mine,
    )
    preview = CompletionPreview.model_validate(
        (await client.get("/missions/M-0001/completion-preview", headers=mine)).json()
    )
    text = format_completion_preview(preview)
    assert "T-0001" in text and '"withdrawn_tasks":["T-0001"]' in text
    done = await client.post(
        "/missions/M-0001:complete",
        json={"expected_impact": {"withdrawn_tasks": ["T-0001"], "closed_approvals": []}},
        headers=mine,
    )
    assert done.status_code == 200, done.text
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED
    assert kernel.state.tasks["T-0001"].status is TaskStatus.CANCELLED


async def test_a_brain_that_is_not_the_commander_asks_with_a_card_that_lists_the_impact(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    mine = await _commanded(client)
    await client.post(
        "/tasks",
        json=task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"}),
        headers=mine,
    )
    other = brain("other")
    # without expected_impact it is refused with the impact, like the commander
    assert (
        await client.post("/missions/M-0001:complete", json={}, headers=other)
    ).status_code == 409
    asked = await client.post(
        "/missions/M-0001:complete",
        json={"expected_impact": {"withdrawn_tasks": ["T-0001"], "closed_approvals": []}},
        headers=other,
    )
    assert asked.status_code == 202, asked.text
    card = ApprovalCreated.model_validate(asked.json()).approval
    approval = kernel.state.approvals[card]
    assert approval.kind is ApprovalKind.MISSION_LIFECYCLE
    assert "T-0001" in approval.question and "撤回" in approval.question
    assert approval.mission_lifecycle is not None
    assert approval.mission_lifecycle.expected_impact is not None
    assert approval.mission_lifecycle.expected_impact.withdrawn_tasks == ("T-0001",)
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE
    # approved with the impact unchanged: the mission is completed
    ok = await client.post(
        f"/approvals/{card}:resolve",
        json={"approved": True, "consent": {"channel": "console"}},
        headers=CONSOLE,
    )
    assert ok.status_code == 200, ok.text
    assert kernel.state.missions["M-0001"].status is MissionStatus.COMPLETED


async def test_an_approval_whose_impact_changed_does_not_end_the_mission_behind_the_users_back(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    mine = await _commanded(client)
    asked = await client.post(
        "/missions/M-0001:complete",
        json={"expected_impact": {"withdrawn_tasks": [], "closed_approvals": []}},
        headers=brain("other"),
    )
    card = ApprovalCreated.model_validate(asked.json()).approval
    # while the card waits, the commander queues a new order: completing would now withdraw it
    sent = await client.post(
        "/tasks",
        json=task_spec("T-0001").model_dump(mode="json", exclude={"id", "branch"}),
        headers=mine,
    )
    assert sent.status_code == 201
    seq = kernel.state.seq
    refused = await client.post(
        f"/approvals/{card}:resolve",
        json={"approved": True, "consent": {"channel": "console"}},
        headers=CONSOLE,
    )
    assert refused.status_code == 409
    body = refused.json()
    assert body["code"] == RejectCode.STALE_STATE.value
    assert "T-0001" in body["reason"] and card in body["reason"]  # the latest impact is shown
    assert card in body["hint"]
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE
    assert kernel.state.tasks["T-0001"].status is not TaskStatus.CANCELLED
    assert kernel.state.approvals[card].status is ApprovalStatus.PENDING
    assert kernel.state.seq == seq + 1  # only the rejection record was written
    # the user may still say no, and the commander can ask again with what it saw
    no = await client.post(
        f"/approvals/{card}:resolve",
        json={"approved": False, "consent": {"channel": "console"}},
        headers=CONSOLE,
    )
    assert no.status_code == 200
    assert kernel.state.approvals[card].status is ApprovalStatus.REJECTED


async def test_an_old_pause_approval_cannot_be_approved_any_more(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    mine = await _commanded(client)
    await kernel.emit(
        typed_draft(
            ApprovalRequested(
                approval="A-0900",
                kind=ApprovalKind.MISSION_LIFECYCLE,
                question="暂停任务 M-0001",
                mission_lifecycle=MissionLifecycleProposal(action="pause", reason="x"),
            ),
            actor=KernelActor(),
            mission="M-0001",
        )
    )
    assert mine  # the commander exists; nothing else is needed from it
    refused = await client.post(
        "/approvals/A-0900:resolve",
        json={"approved": True, "consent": {"channel": "console"}},
        headers=CONSOLE,
    )
    assert refused.status_code == 409
    assert "A-0900" in refused.json()["hint"]
    assert kernel.state.missions["M-0001"].status is MissionStatus.ACTIVE


def test_the_preview_text_names_the_orders_and_hands_back_the_expected_impact() -> None:
    preview = CompletionPreview(
        mission="M-0001",
        blocking=(PreviewTask(id="T-0003", title="build", status="running"),),
        withdrawn=(PreviewTask(id="T-0001", title="parse", status="ready"),),
        closed_approvals=(PreviewApproval(id="A-0002", kind="other", question="ok?"),),
    )
    text = format_completion_preview(preview)
    assert "REFUSED" in text and "T-0003" in text
    assert "T-0001" in text and "A-0002" in text
    line = next(row for row in text.splitlines() if row.startswith("expected_impact: "))
    impact = json.loads(line.removeprefix("expected_impact: "))
    assert impact == {"withdrawn_tasks": ["T-0001"], "closed_approvals": ["A-0002"]}
    empty = format_completion_preview(CompletionPreview(mission="M-0001"))
    assert "no work orders" in empty


# ---------------------------------------------------------------------------- part 5: all orders ended


def _steps(run: Run) -> list[tuple[KernelState, KernelState]]:
    """Every step of ``run`` as (state before the event, state after it)."""
    steps: list[tuple[KernelState, KernelState]] = []
    state = replay([])
    for event in run.events:
        after = reduce(state, event)
        steps.append((state, after))
        state = after
    return steps


def test_work_is_finished_when_the_last_unfinished_order_ends() -> None:
    run = Run()
    run.mission()
    run.submit(runnable("T-0001"))
    run.submit(runnable("T-0002"))
    run.drive("T-0001", TaskStatus.VERIFIED)  # verified, nothing to merge: finished
    assert unfinished_orders(run.state, "M-0001") == ("T-0002",)
    run.drive("T-0002", TaskStatus.FAILED)  # failed is an end too
    assert unfinished_orders(run.state, "M-0001") == ()
    finished = [
        after.seq for before, after in _steps(run) if work_just_finished(before, after, "M-0001")
    ]
    assert finished == [run.state.seq]  # exactly once, at the step that ended the last order


def test_a_verified_order_with_a_requested_merge_is_not_finished_until_merged() -> None:
    run = Run()
    run.mission()
    run.submit(runnable("T-0001"))
    run.drive("T-0001", TaskStatus.VERIFIED)
    assert unfinished_orders(run.state, "M-0001") == ()
    run.do(IntegrationRequested(task="T-0001"), actor=COMMANDER)
    assert unfinished_orders(run.state, "M-0001") == ("T-0001",)
    before = run.state
    run.do(IntegrationMerged(task="T-0001", commit="a" * 40), actor=KERNEL_ACTOR)
    assert work_just_finished(before, run.state, "M-0001")


def test_more_orders_and_a_second_finish_notify_again_but_a_completed_mission_does_not() -> None:
    run = Run()
    run.mission()
    run.submit(runnable("T-0001"))
    run.do(TaskCancelled(task="T-0001", reason="x"), actor=KERNEL_ACTOR)
    run.submit(runnable("T-0002"))
    run.do(TaskCancelled(task="T-0002", reason="x"), actor=KERNEL_ACTOR)
    finished = [
        after.seq for before, after in _steps(run) if work_just_finished(before, after, "M-0001")
    ]
    assert len(finished) == 2  # once per run of work
    assert not work_just_finished(run.state, run.state, "M-0001")  # nothing was unfinished
    run.submit(runnable("T-0003"))
    before = run.state
    run.do(MissionCompleted())  # withdraws T-0003, but the mission is no longer active
    assert not work_just_finished(before, run.state, "M-0001")


def test_the_wake_line_names_the_mission_and_the_notice_changes_nothing() -> None:
    assert EventType.MISSION_WORK_FINISHED in ORDINARY_TYPES
    assert EventType.MISSION_WORK_FINISHED in WAKE_TYPES
    run = Run()
    run.mission()
    before = run.state
    run.do(MissionWorkFinished(tasks=("T-0001",)), actor=KERNEL_ACTOR)
    line = describe_event(run.events[-1])
    assert "M-0001 的工单全部结束" in line and "向用户汇报结果" in line and "标记完成" not in line
    assert run.state.model_copy(update={"seq": before.seq}) == before
    assert replay(run.events) == run.state


# ---------------------------------------------------------------------------- part 6: prompts


def test_the_prompt_and_tool_texts_carry_the_new_concepts() -> None:
    skill = (
        Path(__file__).resolve().parents[2]
        / "src/orchestra/defaults/skills/orchestra-commander/SKILL.md"
    )
    skill_text = skill.read_text(encoding="utf-8")
    for text in (INSTRUCTIONS, skill_text):
        assert "mission_completion_preview" in text
        assert "expected_impact" in text
        assert "接手 M-" in text
    assert "separate matter" in INSTRUCTIONS and "never judge" in INSTRUCTIONS
    assert "cannot be paused" in INSTRUCTIONS
    assert "mission_pause" not in skill_text and "mission_pause" not in INSTRUCTIONS
    complete = TOOLS_BY_NAME["mission_complete"]
    assert "expected_impact" in complete.input_schema["required"]
    assert TOOLS_BY_NAME["mission_completion_preview"].http_method == "GET"
    assert "paused or draft" in TOOLS_BY_NAME["mission_activate"].description


# ---------------------------------------------------------------------------- T-050: proposal card


def test_a_proposal_needs_no_commander_and_an_old_one_still_loads() -> None:
    body = proposal()
    body.pop("commander")
    fresh = MissionProposalSpec.model_validate(body)
    assert fresh.commander is None
    old = MissionProposalSpec.model_validate(
        {**body, "commander": {"brain": "agy", "model": "sol"}}
    )
    assert old.commander is not None  # kept so that old logs replay; never used
    spec = old.to_spec("M-0001")
    assert spec.commander == Commander()  # the proposal's commander is ignored


async def test_the_proposal_card_says_whether_the_proposer_will_command(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await _host(kernel, ChatMember.CLAUDE, "claude-1", "thread-1")
    await _host(kernel, ChatMember.CLAUDE, "claude-2", "thread-2")
    chat1 = brain("claude-1", chat=True)
    chat2 = brain("claude-2", chat=True)
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE)
    body = proposal()
    body.pop("commander")
    free = (await client.post("/mission-proposals", json=body, headers=chat1)).json()["approval"]
    await client.post(
        "/missions",
        json=mission_spec("M-0009").model_dump(mode="json"),
        params={"activate": "true"},
    )
    await client.post("/missions/M-0009/branches", json={"id": "B-01", "title": "m"})
    assert (await client.post("/missions/M-0009/seat:claim", headers=chat2)).status_code == 200
    busy = (await client.post("/mission-proposals", json=body, headers=chat2)).json()["approval"]
    status = StatusView.model_validate(
        (await client.get("/status", params={"scope": "all"})).json()
    )
    cards = {a.id: a for a in status.pending_approvals}
    assert cards[free].proposer_commands is True
    assert cards[busy].proposer_commands is False
    proposed = cards[free].proposed_mission
    assert proposed is not None and proposed.commander is None
    assert "总指挥" not in cards[free].question
    page = (CONSOLE_DIR / "cards.js").read_text(encoding="utf-8")
    assert "proposer_commands" in page and "proposalSpec.commander" not in page
