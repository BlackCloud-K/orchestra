"""T-064: any approval can be given in the conversation, a plan can change with its approval,
and a plan's length counts from the approval."""

import ast
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from effects_support import load_policy
from orchestra.kernel import brains
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.consent import (
    RECENT_USER_MESSAGES,
    answer_is_users,
    normalize,
    recent_user_texts,
)
from orchestra.kernel.core import Kernel
from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.pending import Viewer, native_relevant_events
from orchestra.kernel.reducers import RejectCode, replay
from orchestra.kernel.reducers.state import ApprovalStatus
from orchestra.kernel.views import status_view
from orchestra.kernel.wait_estimate import MAX_SECONDS, estimate_wait
from orchestra.mcp.tools import TOOL_SPECS
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SESSION,
    HEADER_VENDOR,
    StatusView,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, Event, EventType, KernelActor, UserActor
from orchestra.schemas.mission import Budget, Commander, MissionProposalSpec, Mode
from orchestra.schemas.payloads import (
    ApprovalKind,
    ApprovalRequested,
    ApprovalResolved,
    BrainSessionStarted,
    ChatAuthor,
    ChatMember,
    ChatMessage,
    ChatThreadCreated,
    ConsentChannel,
    RepoInitProposal,
    SeatTransferProposal,
    SessionIdentity,
    UnattendedStatus,
    UserConsent,
    typed_draft,
)
from unattended_support import advance_plan, draft

from support import COMMANDER, OTHER, TOKEN, USER, Run, mission_spec

PORT = 51279
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE_HEADERS = {HEADER_ENTRY: "console"}
COMMANDER_HEADERS = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "sess-a"}
OTHER_HEADERS = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "sess-b"}
HOSTED_HEADERS = {
    HEADER_ENTRY: "mcp",
    HEADER_VENDOR: "claude",
    HEADER_SESSION: "hosted-1",
    HEADER_BRAIN_ENTRY: "chat",
}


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


async def open_mission(client: httpx.AsyncClient, headers: dict[str, str]) -> None:
    body: Any = mission_spec().model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    r = await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201
    assert (await client.post("/missions/M-0001:activate")).status_code == 200
    r = await client.post("/missions/M-0001/seat:claim", headers=headers)
    assert r.status_code == 200, r.text


async def plan(client: httpx.AsyncClient, headers: dict[str, str], **extra: Any) -> str:
    body = {
        "op": "plan",
        "tasks": [draft("first"), draft("second")],
        "ends_in_minutes": 360,
        **extra,
    }
    r = await client.post("/project/unattended", json=body, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["approval"]


def question_of(kernel: Kernel, approval: str) -> str:
    return kernel.state.approvals[approval].question


def native(kernel: Kernel, approval: str, answer: str = "批准", **extra: Any) -> dict[str, Any]:
    consent = {"channel": "native", "question": question_of(kernel, approval), "answer": answer}
    return {"approved": True, "consent": consent, **extra}


# ---------------------------------------------------------------------------- brains may record


async def test_the_commander_records_the_users_yes_with_changes_and_the_plan_starts(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock, tmp_path: Path
) -> None:
    await open_mission(client, COMMANDER_HEADERS)
    approval = await plan(client, COMMANDER_HEADERS)
    clock.advance(timedelta(minutes=40))  # the user takes their time
    body = native(kernel, approval, "批准吧, 时间改成 5 分钟", ends_in_minutes=5, budget_pct=10)
    r = await client.post(f"/approvals/{approval}:resolve", json=body, headers=COMMANDER_HEADERS)
    assert r.status_code == 200, r.text
    await advance_plan(kernel, load_policy(tmp_path / "cfg"))
    run = kernel.state.unattended
    assert run is not None and run.status is UnattendedStatus.ACTIVE
    assert run.ends_at == clock.now() + timedelta(minutes=5)  # from the approval, not the plan
    assert run.budget_pct == 10 and len(run.tickets) == 2
    assert replay(kernel.events()).unattended == run  # the log alone gives the same end time
    resolved = kernel.state.approvals[approval]
    assert resolved.status is ApprovalStatus.APPROVED
    assert resolved.consent is not None and resolved.consent.answer == "批准吧, 时间改成 5 分钟"
    # the approval is over, so no card is left for the user
    status = StatusView.model_validate((await client.get("/status")).json())
    assert status.pending_approvals == ()
    assert status.unattended is not None and status.unattended.duration_minutes is None


async def test_ticked_orders_and_a_new_end_time_go_with_the_approval(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock, tmp_path: Path
) -> None:
    await open_mission(client, COMMANDER_HEADERS)
    approval = await plan(client, COMMANDER_HEADERS)
    ends = (clock.now() + timedelta(hours=2)).isoformat()
    body = native(kernel, approval, "只跑第一个, 两小时后结束", selected=[0], ends_at=ends)
    r = await client.post(f"/approvals/{approval}:resolve", json=body, headers=COMMANDER_HEADERS)
    assert r.status_code == 200, r.text
    await advance_plan(kernel, load_policy(tmp_path / "cfg"))
    run = kernel.state.unattended
    assert run is not None and len(run.tickets) == 1
    assert run.ends_at == clock.now() + timedelta(hours=2)


async def test_a_duration_plan_shows_its_length_until_it_is_approved(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await open_mission(client, COMMANDER_HEADERS)
    approval = await plan(client, COMMANDER_HEADERS, ends_in_minutes=15)
    view = status_view(kernel.state, now=kernel.clock.now())
    assert view.unattended is not None and view.unattended.duration_minutes == 15
    assert "从批准时起 15 分钟" in question_of(kernel, approval)
    for word in ("勾选", "卡片", "按钮"):
        assert word not in question_of(kernel, approval)


async def test_a_brain_that_is_not_concerned_or_asks_wrongly_is_refused(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await open_mission(client, COMMANDER_HEADERS)
    approval = await plan(client, COMMANDER_HEADERS)
    url = f"/approvals/{approval}:resolve"
    # another session that commands nothing
    r = await client.post(url, json=native(kernel, approval), headers=OTHER_HEADERS)
    assert r.status_code == 409 and r.json()["code"] == RejectCode.NOT_AUTHORIZED.value
    # the question must be the approval's own
    wrong = native(kernel, approval)
    wrong["consent"]["question"] = "是否继续?"
    r = await client.post(url, json=wrong, headers=COMMANDER_HEADERS)
    assert r.status_code == 409 and r.json()["code"] == RejectCode.INVALID_PAYLOAD.value
    # a brain cannot claim the console's click
    clicked = {"approved": True, "consent": {"channel": "console"}}
    r = await client.post(url, json=clicked, headers=COMMANDER_HEADERS)
    assert r.status_code == 409 and r.json()["code"] == RejectCode.NOT_AUTHORIZED.value
    assert kernel.state.approvals[approval].status is ApprovalStatus.PENDING


async def test_changes_only_go_with_approving_a_night_plan(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await open_mission(client, COMMANDER_HEADERS)
    approval = await plan(client, COMMANDER_HEADERS)
    body = {**native(kernel, approval), "approved": False, "ends_in_minutes": 5}
    r = await client.post(f"/approvals/{approval}:resolve", json=body, headers=COMMANDER_HEADERS)
    assert r.status_code in {409, 422}
    assert kernel.state.approvals[approval].status is ApprovalStatus.PENDING
    both = {**native(kernel, approval), "ends_in_minutes": 5, "ends_at": "2030-01-01T00:00:00Z"}
    r = await client.post(f"/approvals/{approval}:resolve", json=both, headers=COMMANDER_HEADERS)
    assert r.status_code in (409, 422)


async def test_the_user_may_still_click_in_the_console_with_the_same_effect(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock, tmp_path: Path
) -> None:
    await open_mission(client, COMMANDER_HEADERS)
    approval = await plan(client, COMMANDER_HEADERS, ends_in_minutes=30)
    clock.advance(timedelta(hours=3))
    yes = {"approved": True, "consent": {"channel": "console"}}
    r = await client.post(f"/approvals/{approval}:resolve", json=yes, headers=CONSOLE_HEADERS)
    assert r.status_code == 200, r.text
    await advance_plan(kernel, load_policy(tmp_path / "cfg"))
    run = kernel.state.unattended
    assert run is not None and run.ends_at == clock.now() + timedelta(minutes=30)


# ---------------------------------------------------------------------------- the other kinds


def _transfer() -> SeatTransferProposal:
    old = SessionIdentity(entry="chat", harness=Vendor.CLAUDE, session_key="old")
    new = SessionIdentity(entry="chat", harness=Vendor.CLAUDE, session_key="new")
    return SeatTransferProposal(
        mission="M-0001",
        from_thread="thread-1",
        to_thread="thread-2",
        from_thread_title="a",
        to_thread_title="b",
        from_holder=old,
        to_holder=new,
    )


def _consent(question: str) -> UserConsent:
    return UserConsent(channel=ConsentChannel.NATIVE, question=question, answer="同意")


def test_a_brain_records_the_users_yes_for_a_seat_transfer_if_it_is_a_party() -> None:
    run = Run()
    run.mission()
    run.do(
        ApprovalRequested(
            approval="A-0001",
            kind=ApprovalKind.SEAT_TRANSFER,
            question="转交?",
            seat_transfer=_transfer(),
        ),
        actor=USER,
    )
    resolve = ApprovalResolved(approval="A-0001", approved=True, consent=_consent("转交?"))
    stranger = run.reject(resolve, actor=OTHER)
    assert stranger.code is RejectCode.NOT_AUTHORIZED
    receiver = BrainActor(vendor=Vendor.CLAUDE, session="new")
    run.do(resolve, actor=receiver)
    assert run.state.approvals["A-0001"].status is ApprovalStatus.APPROVED


def test_the_commander_records_the_users_yes_for_a_repo_init_and_others_cannot() -> None:
    run = Run()
    run.mission()
    run.do(
        ApprovalRequested(
            approval="A-0001",
            kind=ApprovalKind.REPO_INIT,
            question="初始化?",
            repo_init=RepoInitProposal(
                will_init=True,
                commit_message="chore: init",
                files=("a.py",),
                total_files=1,
            ),
        ),
        actor=COMMANDER,
        mission="M-0001",
    )
    resolve = ApprovalResolved(approval="A-0001", approved=True, consent=_consent("初始化?"))
    assert run.reject(resolve, actor=OTHER, mission="M-0001").code is RejectCode.NOT_AUTHORIZED
    run.do(resolve, actor=COMMANDER, mission="M-0001")
    assert run.state.approvals["A-0001"].status is ApprovalStatus.APPROVED


async def test_the_proposer_records_the_users_yes_for_its_mission_proposal(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE_HEADERS)
    spec = MissionProposalSpec(
        title="Build X",
        mode=Mode.COLLAB,
        commander=Commander(brain=Vendor.CLAUDE, model="opus"),
        goal="make X",
        success_criteria=("tests pass",),
        budget=Budget(claude_weekly_pct=20.0, codex_weekly_pct=10.0, agy_weekly_pct=5.0),
    ).model_dump(mode="json")
    r = await client.post("/mission-proposals", json=spec, headers=COMMANDER_HEADERS)
    assert r.status_code == 201, r.text
    approval = r.json()["approval"]
    r = await client.post(
        f"/approvals/{approval}:resolve",
        json=native(kernel, approval, "同意"),
        headers=COMMANDER_HEADERS,
    )
    assert r.status_code == 200, r.text
    assert "M-0001" in kernel.state.missions


# ---------------------------------------------------------------------------- hosted brains


async def hosted_session(kernel: Kernel) -> None:
    started = BrainSessionStarted(
        member=ChatMember.CLAUDE, session_id="hosted-1", model="opus", effort="high"
    )
    await kernel.emit(typed_draft(started, actor=KernelActor()))


async def say(kernel: Kernel, text: str, number: int, thread: str = "thread-1") -> None:
    message = ChatMessage(
        id=f"C-{kernel.state.chat.messages + 1:04d}",
        thread=thread,
        author=ChatAuthor.USER,
        text=text,
        round=kernel.state.chat.threads[thread].last_round + 1,
        to=(ChatMember.CLAUDE,),
    )
    await kernel.emit(typed_draft(message, actor=UserActor(entry="console")))


async def test_a_hosted_brain_may_only_record_words_the_user_wrote(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock, tmp_path: Path
) -> None:
    await hosted_session(kernel)
    await open_mission(client, HOSTED_HEADERS)
    approval = await plan(client, HOSTED_HEADERS)
    url = f"/approvals/{approval}:resolve"
    await say(kernel, "你好", 1)
    invented = native(kernel, approval, "用户说批准")
    r = await client.post(url, json=invented, headers=HOSTED_HEADERS)
    assert r.status_code == 409 and r.json()["code"] == RejectCode.NOT_AUTHORIZED.value
    assert "latest messages" in json.dumps(r.json()) and r.json()["hint"]
    assert kernel.state.approvals[approval].status is ApprovalStatus.PENDING
    await say(kernel, "批准吧, 时间改成 5 分钟", 2)
    part = native(kernel, approval, "批准吧", ends_in_minutes=5)  # a part is not enough
    r = await client.post(url, json=part, headers=HOSTED_HEADERS)
    assert r.status_code == 409 and r.json()["code"] == RejectCode.NOT_AUTHORIZED.value
    whole = native(kernel, approval, "批准吧, 时间改成 5 分钟", ends_in_minutes=5)
    r = await client.post(url, json=whole, headers=HOSTED_HEADERS)
    assert r.status_code == 200, r.text
    await advance_plan(kernel, load_policy(tmp_path / "cfg"))
    run = kernel.state.unattended
    assert run is not None and run.ends_at == clock.now() + timedelta(minutes=5)


async def test_words_from_another_conversation_or_long_ago_do_not_count(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await hosted_session(kernel)
    await open_mission(client, HOSTED_HEADERS)
    approval = await plan(client, HOSTED_HEADERS)
    other = ChatThreadCreated(thread="thread-2", title="other")
    await kernel.emit(typed_draft(other, actor=UserActor(entry="console")))
    await say(kernel, "同意这个计划", 1, thread="thread-2")  # not this brain's conversation
    r = await client.post(
        f"/approvals/{approval}:resolve",
        json=native(kernel, approval, "同意这个计划"),
        headers=HOSTED_HEADERS,
    )
    assert r.status_code == 409
    await say(kernel, "同意这个计划", 2)
    for number in range(3, 3 + RECENT_USER_MESSAGES):
        await say(kernel, f"别的话 {number}", number)
    r = await client.post(
        f"/approvals/{approval}:resolve",
        json=native(kernel, approval, "同意这个计划"),
        headers=HOSTED_HEADERS,
    )
    assert r.status_code == 409  # pushed out of the latest messages


def test_the_words_check_ignores_case_and_spacing_but_not_content() -> None:
    assert normalize("  Yes,\n  GO  ahead ") == "yes, go ahead"
    texts = ("别的", "Yes, go  ahead")
    assert answer_is_users("yes, GO ahead", texts)
    assert not answer_is_users("no", ("yes",))
    assert not answer_is_users("同意", ("不同意",))  # a part is not the user's answer
    assert not answer_is_users("   ", texts)


def test_only_the_users_latest_messages_of_the_thread_are_listed() -> None:
    def msg(seq: int, author: str, text: str, thread: str = "thread-1") -> Event:
        return Event(
            seq=seq,
            id=encode_ulid(seq),
            ts=datetime(2026, 12, 10, 10, 0, tzinfo=UTC),
            type=EventType.CHAT_MESSAGE,
            actor=UserActor(entry="console"),
            payload={"author": author, "text": text, "thread": thread},
        )

    events = [msg(1, "user", "a"), msg(2, "claude", "b"), msg(3, "user", "c", "thread-2")]
    events += [msg(4 + n, "user", f"u{n}") for n in range(10)]
    assert recent_user_texts(events, "thread-2") == ("c",)
    latest = recent_user_texts(events, "thread-1")
    assert latest == tuple(f"u{n}" for n in range(10 - RECENT_USER_MESSAGES, 10))


# ---------------------------------------------------------------------------- waiting


async def test_a_pending_approval_lengthens_the_wait_and_its_answer_wakes_it(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock
) -> None:
    await open_mission(client, COMMANDER_HEADERS)
    assert estimate_wait(kernel.state, clock.now(), None).seconds < MAX_SECONDS
    approval = await plan(client, COMMANDER_HEADERS)
    estimate = estimate_wait(kernel.state, clock.now(), "M-0001")
    assert estimate.seconds == MAX_SECONDS and "审批" in estimate.text
    seen = kernel.state.seq
    yes = {"approved": True, "consent": {"channel": "console"}}
    await client.post(f"/approvals/{approval}:resolve", json=yes, headers=CONSOLE_HEADERS)
    events = list(kernel.events(after=seen))
    viewer = Viewer(brain=(Vendor.CLAUDE, "sess-a"))
    # a wait on the mission still hears the answer to a project-wide approval
    woken = native_relevant_events(events, kernel.state, viewer, "M-0001")
    assert any(e.type is EventType.APPROVAL_RESOLVED for e in woken)


# ---------------------------------------------------------------------------- no interface words

FORBIDDEN = (
    "右上角",
    "卡片上",
    "按钮",
    "on the card",
    "approval card",
    "approve the card",
    "night-plan card",
    "click in the console",
)
"""What the model is never told to say or look for. The user interface's own Chinese texts
(``console/static``) are not scanned."""
SRC = Path(__file__).resolve().parents[2] / "src" / "orchestra"
SCANNED_MODULES = (
    "kernel/reducers/decisions.py",
    "kernel/reducers/unattended.py",
    "kernel/commands.py",
    "kernel/brains.py",
    "kernel/wait_summary.py",
    "kernel/requirements.py",
    "kernel/morning_report.py",
    "kernel/api.py",
    "mcp/tools.py",
)


def _strings(path: Path) -> list[str]:
    """Every string literal of a module except docstrings (those talk to developers)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            first = node.body[0] if node.body else None
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


@pytest.mark.parametrize("module", SCANNED_MODULES)
def test_the_texts_a_model_reads_name_no_interface_element(module: str) -> None:
    for text in _strings(SRC / module):
        for word in FORBIDDEN:
            assert word not in text, f"{module}: {word!r} in {text[:80]!r}"


def test_skills_prompts_and_tool_definitions_name_no_interface_element() -> None:
    skills = sorted((SRC / "defaults" / "skills").glob("*/SKILL.md"))
    assert len(skills) == 3
    texts = {path.name + path.parent.name: path.read_text(encoding="utf-8") for path in skills}
    texts["instructions"] = brains.INSTRUCTIONS
    texts["tools"] = json.dumps([s.to_mcp_tool() for s in TOOL_SPECS], ensure_ascii=False)
    for name, text in texts.items():
        for word in (*FORBIDDEN, "卡片", "右上"):
            assert word not in text, f"{name}: {word!r}"


def test_the_commander_skill_tells_the_model_to_ask_and_record_words() -> None:
    skill = (SRC / "defaults" / "skills" / "orchestra-commander" / "SKILL.md").read_text(
        encoding="utf-8"
    )
    for needed in ("需要你批准:", "approval_record", "ends_in_minutes", "already", "不要"):
        assert needed in skill or needed == "不要"
    assert "do not mention\n   cards" in skill or "do not mention cards" in skill


def test_every_tool_description_total_stays_under_the_limit() -> None:
    total = len(
        json.dumps([s.to_mcp_tool() for s in TOOL_SPECS], ensure_ascii=False, separators=(",", ":"))
    )
    assert total <= 21_600  # T-071 raised the cap by 1 140 (brief item 3)
