"""Multiple chat threads and command seat transfer approvals (CHT-11, CHT-12)."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from brain_support import BrainRig, ControlledDriver, make_rig
from orchestra.kernel.api import create_app
from orchestra.kernel.chat import ChatReporter
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.reducers.state import ApprovalStatus, BrainRecord
from orchestra.schemas.api import CHAT_BRAIN_ENTRY, ApprovalResolveBody, StatusView
from orchestra.schemas.chat import ChatMessageBody, ChatThreadBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import ApprovalKind, ChatMember, ConsentChannel, UserConsent

from support import TOKEN, mission_spec, poll_until, task_spec

PORT = 51235
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = {**AUTH, "X-Orchestra-Entry": "console"}


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock) -> AsyncIterator[BrainRig]:
    claude = ControlledDriver(Vendor.CLAUDE)
    hydrogen = ControlledDriver(Vendor.AGY)
    built = await make_rig(
        tmp_path, clock, {ChatMember.CLAUDE: claude, ChatMember.GEMINI: hydrogen}
    )
    try:
        yield built
    finally:
        await built.close()


async def _drive_turn(driver: ControlledDriver, expected_count: int, reply: str) -> str:
    await poll_until(lambda: len(driver.sent) >= expected_count)
    session_id = next(c.session for c in reversed(driver.calls) if c.session is not None)
    driver.complete(reply)
    return session_id


def _mcp_headers(session_id: str) -> dict[str, str]:
    return {
        **AUTH,
        "X-Orchestra-Entry": "mcp",
        "X-Orchestra-Vendor": "claude",
        "X-Orchestra-Session": session_id,
        "X-Orchestra-Brain-Entry": CHAT_BRAIN_ENTRY,
    }


async def _setup_two_threads(
    rig: BrainRig, client: httpx.AsyncClient, claude: ControlledDriver
) -> tuple[str, str, str]:
    await rig.chat.send_user_message(
        ChatMessageBody(text="hello in thread 1", mentions=(ChatMember.CLAUDE,))
    )
    s1 = await _drive_turn(claude, 1, "reply 1")
    await poll_until(
        lambda: (
            1 in rig.kernel.state.chat.thread("thread-1").rounds
            and ChatMember.CLAUDE in rig.kernel.state.chat.thread("thread-1").rounds[1].done
        )
    )
    await client.post("/missions", json=mission_spec("M-0001").model_dump(mode="json"))
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
    await client.post("/missions/M-0001:activate")

    r_claim1 = await client.post("/missions/M-0001/seat:claim", headers=_mcp_headers(s1))
    assert r_claim1.status_code == 200, r_claim1.text
    s1_token = r_claim1.json()["token"]

    r_t2 = await client.post(
        "/chat/threads", json=ChatThreadBody(title="讨论分支").model_dump(mode="json")
    )
    assert r_t2.status_code == 201 and r_t2.json()["id"] == "thread-2"
    await rig.chat.send_user_message(
        ChatMessageBody(text="hello in thread 2", thread="thread-2", mentions=(ChatMember.CLAUDE,))
    )
    s2 = await _drive_turn(claude, 2, "reply 2")
    await poll_until(
        lambda: (
            1 in rig.kernel.state.chat.thread("thread-2").rounds
            and ChatMember.CLAUDE in rig.kernel.state.chat.thread("thread-2").rounds[1].done
        )
    )
    return s1, s1_token, s2


async def test_threads_isolate_sessions_and_history_and_transfer_seat(rig: BrainRig) -> None:
    claude = rig.drivers[ChatMember.CLAUDE]
    assert isinstance(claude, ControlledDriver)

    reporter = ChatReporter(rig.chat)
    rig.kernel.subscribe(reporter.on_event)
    app = create_app(rig.kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)

    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as client:
        s1, s1_token, s2 = await _setup_two_threads(rig, client, claude)
        assert s2 != s1
        assert "hello in thread 1" not in claude.sent[-1].text

        # New thread's session did NOT steal M-0001's seat
        seat_after = rig.kernel.state.missions["M-0001"].seat
        assert seat_after is not None and seat_after.holder.session_key == s1

        # History is isolated per thread
        h1 = (await client.get("/chat", params={"thread": "thread-1"})).json()
        h2 = (await client.get("/chat", params={"thread": "thread-2"})).json()
        assert [m["text"] for m in h1["messages"]] == ["hello in thread 1", "reply 1"]
        assert [m["text"] for m in h2["messages"]] == ["hello in thread 2", "reply 2"]

        # Switching back to thread-1 uses S1
        await rig.chat.send_user_message(
            ChatMessageBody(
                text="back in thread 1", thread="thread-1", mentions=(ChatMember.CLAUDE,)
            )
        )
        assert await _drive_turn(claude, 3, "reply 1 again") == s1

        # Seat transfer blocked while a non-terminal task exists
        s1_headers = _mcp_headers(s1)
        r_task = await client.post(
            "/tasks",
            json=task_spec("T-0001", mission="M-0001", branch="B-01").model_dump(mode="json"),
            headers={**s1_headers, "X-Orchestra-Seat-Token": s1_token},
        )
        assert r_task.status_code == 201, r_task.text

        s2_headers = _mcp_headers(s2)
        r_blocked = await client.post("/missions/M-0001/seat:claim", headers=s2_headers)
        assert r_blocked.status_code == 409 and "T-0001" in r_blocked.json()["reason"]

        # Cancel T-0001 -> seat_claim from thread-2 generates a seat_transfer approval card
        assert (
            await client.post(
                "/tasks/T-0001:cancel",
                json={"reason": "done"},
                headers={**s1_headers, "X-Orchestra-Seat-Token": s1_token},
            )
        ).status_code == 200

        r_req = await client.post("/missions/M-0001/seat:claim", headers=s2_headers)
        assert r_req.status_code == 200, r_req.text
        approval_id = r_req.json()["pending_approval"]
        assert approval_id is not None
        assert rig.kernel.state.approvals[approval_id].kind is ApprovalKind.SEAT_TRANSFER
        status = StatusView.model_validate((await client.get("/status")).json())
        assert any(
            a.id == approval_id and a.seat_transfer is not None for a in status.pending_approvals
        )

        # Approve transfer in console -> seat moves to s2, and BOTH threads get a system report
        r_ok = await client.post(
            f"/approvals/{approval_id}:resolve",
            json=ApprovalResolveBody(
                approved=True, consent=UserConsent(channel=ConsentChannel.CONSOLE)
            ).model_dump(mode="json"),
            headers=CONSOLE,
        )
        assert r_ok.status_code == 200, r_ok.text
        assert rig.kernel.state.approvals[approval_id].status is ApprovalStatus.APPROVED
        seat_moved = rig.kernel.state.missions["M-0001"].seat
        assert seat_moved is not None and seat_moved.holder.session_key == s2

        await poll_until(
            lambda: any(
                e.payload.get("kind") == "report"
                and "指挥权" in str(e.payload.get("text", ""))
                and e.payload.get("thread") == "thread-2"
                for e in rig.kernel.events()
            )
        )
        h1_after = (await client.get("/chat", params={"thread": "thread-1"})).json()
        h2_after = (await client.get("/chat", params={"thread": "thread-2"})).json()
        assert any(m["kind"] == "report" and "指挥权" in m["text"] for m in h1_after["messages"])
        assert any(m["kind"] == "report" and "指挥权" in m["text"] for m in h2_after["messages"])

        rec = rig.kernel.state.chat.brains.get(ChatMember.CLAUDE, BrainRecord())
        assert rec.session_for("thread-1").session_id == s1
        assert rec.session_for("thread-2").session_id == s2
