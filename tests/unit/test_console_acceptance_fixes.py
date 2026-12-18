"""T-069: what the console acceptance run of ACC-01 and ACC-06 showed.

Consent given in the conversation is told apart from a native session, the chat tells how an
approval ended, the commander can look up which model a tier names, and the mission records the
model its commander really runs on.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from effects_support import load_policy
from orchestra.kernel.api import create_app
from orchestra.kernel.chat import describe_source
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.model_catalog import model_catalog
from orchestra.kernel.reducers import replay
from orchestra.mcp.tools import TOOLS_BY_NAME, format_model_catalog
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    ModelCatalog,
    SeatGrant,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.mission import Budget, Mode
from orchestra.schemas.payloads import (
    ApprovalResolved,
    BrainSessionStarted,
    ChatAuthor,
    ChatMember,
    ChatMessage,
    ConsentChannel,
    UserConsent,
    typed_draft,
)

from support import TOKEN, mission_spec

PORT = 51298
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = {HEADER_ENTRY: "console"}
NATIVE_BRAIN = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: "sess-a"}
HOSTED = {**NATIVE_BRAIN, HEADER_SESSION: "hosted-1", HEADER_BRAIN_ENTRY: "chat"}


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT, configs=load_policy(tmp_path / "cfg"))
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


async def hosted_session(kernel: Kernel, model: str = "sonnet") -> None:
    started = BrainSessionStarted(
        member=ChatMember.CLAUDE, session_id="hosted-1", model=model, effort="medium"
    )
    await kernel.emit(typed_draft(started, actor=KernelActor()))


async def user_says(kernel: Kernel, text: str) -> None:
    message = ChatMessage(
        id=f"C-{kernel.state.chat.messages + 1:04d}",
        thread="thread-1",
        author=ChatAuthor.USER,
        text=text,
        round=kernel.state.chat.threads["thread-1"].last_round + 1,
        to=(ChatMember.CLAUDE,),
    )
    await kernel.emit(typed_draft(message, actor=UserActor(entry="console")))


async def open_mission(
    client: httpx.AsyncClient, headers: dict[str, str]
) -> tuple[str, dict[str, str]]:
    body: Any = mission_spec().model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001:activate")
    claimed = await client.post("/missions/M-0001/seat:claim", headers=headers)
    assert claimed.status_code == 200, claimed.text
    held = {**headers, HEADER_SEAT_TOKEN: SeatGrant.model_validate(claimed.json()).token}
    body = {"kind": "other", "question": "Go ahead with the plan?"}
    r = await client.post("/missions/M-0001/approvals", json=body, headers=held)
    assert r.status_code == 201, r.text
    return r.json()["approval"], held


def reports(kernel: Kernel) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    for event in kernel.events():
        if event.type is EventType.CHAT_MESSAGE and event.payload.get("kind") == "report":
            found.append(event.payload)
    return found


def consent_of(kernel: Kernel, approval: str) -> dict[str, Any]:
    for event in kernel.events():
        if event.type is EventType.APPROVAL_RESOLVED and event.payload["approval"] == approval:
            consent: Any = event.payload["consent"]
            return dict(consent)
    raise AssertionError("the approval was not resolved")


def spoken(question: str, answer: str) -> dict[str, Any]:
    return {
        "approved": True,
        "consent": {"channel": "native", "question": question, "answer": answer},
    }


# ---------------------------------------------------------------------------- 2: the channel


async def test_consent_recorded_by_a_hosted_brain_is_marked_as_chat(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await hosted_session(kernel)
    approval, held = await open_mission(client, HOSTED)
    await user_says(kernel, "同意")
    r = await client.post(
        f"/approvals/{approval}:resolve",
        json=spoken("Go ahead with the plan?", "同意"),
        headers=held,
    )
    assert r.status_code == 200, r.text
    consent = consent_of(kernel, approval)
    assert consent["channel"] == "chat"
    assert consent["question"] == "Go ahead with the plan?" and consent["answer"] == "同意"
    stored = kernel.state.approvals[approval].consent
    assert stored is not None and stored.channel is ConsentChannel.CHAT


async def test_consent_recorded_by_a_native_session_stays_native(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    approval, held = await open_mission(client, NATIVE_BRAIN)
    r = await client.post(
        f"/approvals/{approval}:resolve",
        json=spoken("Go ahead with the plan?", "yes"),
        headers=held,
    )
    assert r.status_code == 200, r.text
    assert consent_of(kernel, approval)["channel"] == "native"


async def test_a_click_in_the_console_stays_console(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    approval, _ = await open_mission(client, NATIVE_BRAIN)
    body = {"approved": True, "consent": {"channel": "console"}}
    r = await client.post(f"/approvals/{approval}:resolve", json=body, headers=CONSOLE)
    assert r.status_code == 200
    assert consent_of(kernel, approval)["channel"] == "console"


def test_the_chat_channel_needs_the_words_like_the_native_one() -> None:
    with pytest.raises(ValueError, match="verbatim"):
        UserConsent(channel=ConsentChannel.CHAT)
    assert UserConsent(channel=ConsentChannel.CHAT, question="q", answer="a").answer == "a"
    # What older logs hold (the conversation was recorded as native) still loads.
    old = ApprovalResolved.model_validate(
        {
            "approval": "A-0003",
            "approved": True,
            "consent": {"channel": "native", "question": "q", "answer": "同意"},
        }
    )
    assert old.consent.channel is ConsentChannel.NATIVE


# ---------------------------------------------------------------------------- 3: the chat tells


async def test_the_chat_says_how_an_approval_ended_in_the_conversation(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await hosted_session(kernel)
    approval, held = await open_mission(client, HOSTED)
    assert [r["report"]["status"] for r in reports(kernel)] == ["pending"]
    await user_says(kernel, "同意")
    r = await client.post(
        f"/approvals/{approval}:resolve",
        json=spoken("Go ahead with the plan?", "同意"),
        headers=held,
    )
    assert r.status_code == 200, r.text
    last = reports(kernel)[-1]
    assert last["report"]["status"] == "approved"
    assert last["text"].startswith(f"审批 {approval} 已批准(对话中同意)")
    assert "Go ahead with the plan?" in last["text"]


async def test_the_chat_says_how_an_approval_ended_on_a_card(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    approval, held = await open_mission(client, NATIVE_BRAIN)
    body = {"approved": False, "consent": {"channel": "console", "answer": "later"}}
    assert (
        await client.post(f"/approvals/{approval}:resolve", json=body, headers=CONSOLE)
    ).status_code == 200
    last = reports(kernel)[-1]
    assert last["report"]["status"] == "rejected"
    assert last["text"].startswith(f"审批 {approval} 已拒绝(点卡片)")

    second = await client.post(
        "/missions/M-0001/approvals",
        json={"kind": "other", "question": "Again?"},
        headers=held,
    )
    approval = second.json()["approval"]
    yes = {"approved": True, "consent": {"channel": "console"}}
    await client.post(f"/approvals/{approval}:resolve", json=yes, headers=CONSOLE)
    assert reports(kernel)[-1]["text"].startswith(f"审批 {approval} 已批准(点卡片)")


async def test_approvals_shelved_with_a_completed_mission_are_reported(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    approval, _ = await open_mission(client, NATIVE_BRAIN)
    impact = {"withdrawn_tasks": [], "closed_approvals": [approval]}
    done = await client.post(
        "/missions/M-0001:complete", json={"expected_impact": impact}, headers=CONSOLE
    )
    assert done.status_code == 200, done.text
    last = reports(kernel)[-1]
    assert approval in last["text"] and "搁置" in last["text"]
    assert last["report"]["status"] == "rejected"


async def test_describe_source_still_leaves_unrelated_events_unreported(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await open_mission(client, NATIVE_BRAIN)
    created = next(e for e in kernel.events() if e.type is EventType.MISSION_CREATED)
    assert describe_source(created, kernel.state) is None


# ---------------------------------------------------------------------------- 5: models of tiers


def test_the_catalog_names_the_model_each_tier_selects(tmp_path: Path) -> None:
    catalog = model_catalog(load_policy(tmp_path))
    by_vendor = {item.vendor: item for item in catalog.vendors}
    codex = by_vendor[Vendor.CODEX]
    assert {m.alias: m.id for m in codex.models} == {"sol": "gpt-6.2-sol", "luna": "gpt-6-luna"}
    assert {t.tier: (t.rung, t.model) for t in codex.tiers} == {
        "low": ("luna/low", "gpt-6-luna"),
        "mid": ("sol/low", "gpt-6.2-sol"),
        "high": ("sol/high", "gpt-6.2-sol"),
    }
    claude = by_vendor[Vendor.CLAUDE]
    assert [(t.tier, t.rung) for t in claude.tiers] == [
        ("low", "haiku/medium"),
        ("mid", "sonnet/medium"),
        ("high", "opus/high"),
    ]
    assert "opus" in claude.note  # executors stop below the brain's own model
    assert [m.alias for m in by_vendor[Vendor.AGY].models] == ["hydrogen"]
    assert catalog.roles["execute"].startswith("codex/sol")
    assert catalog.start_rungs["foundation"] == "top"


def test_the_catalog_reads_as_lines_the_commander_can_quote(tmp_path: Path) -> None:
    text = format_model_catalog(model_catalog(load_policy(tmp_path)))
    assert "luna=gpt-6-luna(tier 1)" in text
    assert "low=luna/low (gpt-6-luna)" in text
    assert "execute=codex/sol" in text
    assert format_model_catalog(ModelCatalog()) == "models: not known to the kernel"


async def test_project_settings_get_lists_the_models(
    client: httpx.AsyncClient, kernel: Kernel, tmp_path: Path
) -> None:
    served = ModelCatalog.model_validate((await client.get("/project/models")).json())
    assert {v.vendor for v in served.vendors} == set(Vendor)

    class Stub:
        def get_reserve(self) -> Any:
            class Reserve:
                is_default = True
                five_hour = 10.0
                weekly = 10.0

            return Reserve()

        def get_autonomy(self) -> Any:
            class Level:
                autonomy = type("A", (), {"value": "auto"})()

            return Level()

        def get_models(self) -> ModelCatalog:
            return served

    handler = TOOLS_BY_NAME["project_settings"].handler
    text = str(handler(Stub(), {"op": "get"}, None, None))  # type: ignore[arg-type]  # stub client
    assert "autonomy=auto" in text and "luna=gpt-6-luna" in text


# ---------------------------------------------------------------------------- 6: the commander


async def test_a_mission_records_the_model_its_commander_really_runs_on(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await hosted_session(kernel, model="sonnet")
    body = {
        "title": "Build it",
        "mode": Mode.COLLAB.value,
        "goal": "g",
        "success_criteria": ["done"],
        "budget": Budget(claude_weekly_pct=5, codex_weekly_pct=5, agy_weekly_pct=0).model_dump(
            mode="json"
        ),
    }
    r = await client.post("/mission-proposals", json=body, headers=HOSTED)
    assert r.status_code == 201, r.text
    created = next(e for e in kernel.events() if e.type is EventType.MISSION_CREATED)
    spec: Any = created.payload["spec"]
    assert spec["commander"] == {"brain": "claude", "model": "sonnet"}
    assert kernel.state.missions["M-0001"].spec.commander.model == "sonnet"


async def test_an_approved_proposal_records_it_too(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await hosted_session(kernel, model="sonnet")
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE)
    body = {
        "title": "Build it",
        "mode": Mode.COLLAB.value,
        "goal": "g",
        "success_criteria": ["done"],
        "budget": {"claude_weekly_pct": 5, "codex_weekly_pct": 5, "agy_weekly_pct": 0},
    }
    r = await client.post("/mission-proposals", json=body, headers=HOSTED)
    approval = r.json()["approval"]
    yes = {"approved": True, "consent": {"channel": "console"}}
    await client.post(f"/approvals/{approval}:resolve", json=yes, headers=CONSOLE)
    assert kernel.state.missions["M-0001"].spec.commander.model == "sonnet"


async def test_a_native_proposer_keeps_the_default_commander(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    body = {
        "title": "Build it",
        "mode": Mode.COLLAB.value,
        "goal": "g",
        "success_criteria": ["done"],
        "budget": {"claude_weekly_pct": 5, "codex_weekly_pct": 5, "agy_weekly_pct": 0},
    }
    r = await client.post("/mission-proposals", json=body, headers=NATIVE_BRAIN)
    assert r.status_code == 201, r.text
    assert replay(kernel.events()).missions["M-0001"].spec.commander.model == "opus"
