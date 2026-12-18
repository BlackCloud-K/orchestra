"""T-075: a brain that reopens or activates a mission nobody commands becomes its commander."""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.brain_wake import plan_wake, wake_text
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.identity import thread_mission
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SESSION,
    HEADER_VENDOR,
    ApprovalCreated,
    LifecycleReceipt,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    BrainSessionStarted,
    ChatMember,
    ChatThreadCreated,
    typed_draft,
)

from support import TOKEN, mission_spec

PORT = 51278
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSOLE = {**AUTH, "X-Orchestra-Entry": "console"}


def brain(session: str) -> dict[str, str]:
    return {
        **AUTH,
        HEADER_ENTRY: "mcp",
        HEADER_VENDOR: "claude",
        HEADER_SESSION: session,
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


async def host(kernel: Kernel, session: str, thread: str) -> None:
    if thread not in kernel.state.chat.threads:
        draft = typed_draft(
            ChatThreadCreated(thread=thread, title=thread), actor=UserActor(entry="console")
        )
        await kernel.emit(draft)
    started = BrainSessionStarted(
        member=ChatMember.CLAUDE, session_id=session, model="m", effort="high", thread=thread
    )
    await kernel.emit(typed_draft(started, actor=KernelActor()))


async def completed(client: httpx.AsyncClient, number: str) -> None:
    body = mission_spec(number).model_dump(mode="json")
    await client.post("/missions", json=body, params={"activate": "true"})
    await client.post(f"/missions/{number}/branches", json={"id": "B-01", "title": "m"})
    done = await client.post(f"/missions/{number}:complete", headers=CONSOLE)
    assert done.status_code == 200, done.text


async def test_reopening_a_mission_nobody_commands_makes_the_brain_its_commander(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await host(kernel, "claude-1", "thread-1")
    await completed(client, "M-0001")
    r = await client.post("/missions/M-0001:reopen", headers=brain("claude-1"))
    assert r.status_code == 200, r.text
    got = LifecycleReceipt.model_validate(r.json())
    assert got.seat_held and got.seat_token and got.note and "M-0001" in got.note
    assert thread_mission(kernel.state, "thread-1") == "M-0001"
    types = [e.type for e in kernel.events()]
    assert types[-2:] == [EventType.MISSION_REOPENED, EventType.SEAT_CLAIMED]  # two commands


async def test_activating_a_mission_the_brain_already_commands_says_so(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await host(kernel, "claude-1", "thread-1")
    body = mission_spec("M-0001").model_dump(mode="json")
    await client.post("/missions", json=body)  # created, never activated
    await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "m"})
    await client.post("/missions/M-0001/seat:claim", headers=brain("claude-1"))
    r = await client.post("/missions/M-0001:activate", headers=brain("claude-1"))
    assert r.status_code == 200, r.text
    got = LifecycleReceipt.model_validate(r.json())
    assert got.seat_held and got.seat_token is None and got.note
    assert [e.type for e in kernel.events()].count(EventType.SEAT_CLAIMED) == 1


async def test_a_mission_that_has_a_commander_is_left_alone_and_the_reason_is_given(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await host(kernel, "claude-1", "thread-1")
    await host(kernel, "claude-2", "thread-2")
    await completed(client, "M-0001")
    assert (
        await client.post("/missions/M-0001:reopen", headers=brain("claude-2"))
    ).status_code == 200
    again = await client.post("/missions/M-0001:activate", headers=brain("claude-1"))
    got = LifecycleReceipt.model_validate(again.json()) if again.status_code == 200 else None
    # activating an active mission may be refused; what matters is no second commander
    assert thread_mission(kernel.state, "thread-1") is None
    assert got is None or (not got.seat_held and got.note)


async def test_a_conversation_that_commands_another_mission_is_not_given_a_second(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await host(kernel, "claude-1", "thread-1")
    await completed(client, "M-0001")
    await completed(client, "M-0002")
    first = await client.post("/missions/M-0001:reopen", headers=brain("claude-1"))
    assert LifecycleReceipt.model_validate(first.json()).seat_held
    second = await client.post("/missions/M-0002:reopen", headers=brain("claude-1"))
    assert second.status_code == 200, second.text
    got = LifecycleReceipt.model_validate(second.json())
    assert not got.seat_held and got.seat_token is None
    assert got.note and "本对话已在指挥 M-0001" in got.note and "M-0002" in got.note
    assert kernel.state.missions["M-0002"].seat is None


async def test_the_user_reopening_claims_nothing(kernel: Kernel, client: httpx.AsyncClient) -> None:
    await completed(client, "M-0001")
    r = await client.post("/missions/M-0001:reopen", headers=CONSOLE)
    got = LifecycleReceipt.model_validate(r.json())
    assert not got.seat_held and got.note is None
    assert kernel.state.missions["M-0001"].seat is None


async def test_in_ask_mode_the_approved_reopening_makes_the_asker_commander_and_wakes_it(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await host(kernel, "claude-1", "thread-1")
    await completed(client, "M-0001")
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE)
    asked = await client.post("/missions/M-0001:reopen", headers=brain("claude-1"))
    assert asked.status_code == 202, asked.text
    approval = ApprovalCreated.model_validate(asked.json()).approval
    assert kernel.state.missions["M-0001"].seat is None  # nothing happens before the answer
    seq = kernel.state.seq
    ok = await client.post(
        f"/approvals/{approval}:resolve",
        json={"approved": True, "consent": {"channel": "console"}},
        headers=CONSOLE,
    )
    assert ok.status_code == 200, ok.text
    types = [e.type for e in kernel.events() if e.seq > seq]
    assert EventType.MISSION_REOPENED in types and EventType.SEAT_TRANSFERRED in types
    assert thread_mission(kernel.state, "thread-1") == "M-0001"
    # the grant is what wakes the brain: it is told that it commands now
    batch, _ = plan_wake(
        kernel.state,
        list(kernel.events()),
        vendor=Vendor.CLAUDE,
        session_id="claude-1",
        now=kernel.clock.now() + timedelta(minutes=5),
        settle=timedelta(seconds=5),
        max_hold=timedelta(seconds=30),
        cursors={},
        floor=seq,
    )
    assert batch is not None and "M-0001" in wake_text(batch)


async def test_in_ask_mode_a_busy_conversation_is_not_given_the_seat_on_approval(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await host(kernel, "claude-1", "thread-1")
    await completed(client, "M-0001")
    await completed(client, "M-0002")
    await client.post("/missions/M-0001:reopen", headers=brain("claude-1"))
    await client.put("/project/autonomy", json={"autonomy": "ask"}, headers=CONSOLE)
    asked = await client.post("/missions/M-0002:reopen", headers=brain("claude-1"))
    approval = ApprovalCreated.model_validate(asked.json()).approval
    ok = await client.post(
        f"/approvals/{approval}:resolve",
        json={"approved": True, "consent": {"channel": "console"}},
        headers=CONSOLE,
    )
    assert ok.status_code == 200, ok.text
    assert kernel.state.missions["M-0002"].seat is None
    assert thread_mission(kernel.state, "thread-1") == "M-0001"
