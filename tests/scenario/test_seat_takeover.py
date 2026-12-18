"""A hosted brain takes the command seat with the user's yes and is registered as the brain of
its conversation (T-080)."""

from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from brain_support import BrainRig, ControlledDriver, make_rig
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.identity import hosted_brain_thread, thread_mission
from orchestra.kernel.reducers.chat import hosted_seats
from orchestra.schemas.api import CHAT_BRAIN_ENTRY
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.payloads import ChatMember, SessionIdentity

from support import TOKEN, mission_spec, poll_until

PORT = 51236
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
CONSENT = {"channel": "native", "question": "转给你吗?", "answer": "好的"}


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


def _headers(vendor: str, session: str, *, hosted: bool) -> dict[str, str]:
    headers = {
        **AUTH,
        "X-Orchestra-Entry": "mcp",
        "X-Orchestra-Vendor": vendor,
        "X-Orchestra-Session": session,
    }
    if hosted:
        headers["X-Orchestra-Brain-Entry"] = CHAT_BRAIN_ENTRY
    return headers


async def _hosted_session(rig: BrainRig, member: ChatMember) -> str:
    driver = rig.drivers[member]
    assert isinstance(driver, ControlledDriver)
    await rig.chat.send_user_message(ChatMessageBody(text="hi", mentions=(member,)))
    await poll_until(lambda: len(driver.sent) >= 1)
    session = next(c.session for c in reversed(driver.calls) if c.session is not None)
    driver.complete("ok")
    return session


@asynccontextmanager
async def _client(rig: BrainRig) -> AsyncGenerator[httpx.AsyncClient]:
    app = create_app(rig.kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as client:
        await client.post("/missions", json=mission_spec("M-0001").model_dump(mode="json"))
        await client.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
        await client.post("/missions/M-0001:activate")
        yield client


def _holder(rig: BrainRig) -> SessionIdentity:
    seat = rig.kernel.state.missions["M-0001"].seat
    assert seat is not None
    return seat.holder


@pytest.mark.parametrize(
    ("member", "vendor"), [(ChatMember.CLAUDE, "claude"), (ChatMember.GEMINI, "agy")]
)
async def test_a_hosted_brain_takes_the_seat_without_naming_itself(
    rig: BrainRig, member: ChatMember, vendor: str
) -> None:
    session = await _hosted_session(rig, member)
    async with _client(rig) as client:
        r = await client.post(
            "/missions/M-0001/seat:transfer",
            json={"consent": CONSENT},
            headers=_headers(vendor, session, hosted=True),
        )
        assert r.status_code == 200, r.text
    holder = _holder(rig)
    assert (holder.entry, holder.harness.value, holder.session_key) == (
        CHAT_BRAIN_ENTRY,
        vendor,
        session,
    )
    thread = hosted_brain_thread(rig.kernel.state, holder)
    assert thread is not None
    assert thread_mission(rig.kernel.state, thread) == "M-0001"
    assert [(m, t) for m, t, _ in hosted_seats(rig.kernel.state)] == [("M-0001", thread)]


async def test_a_hosted_brain_naming_itself_under_a_native_entry_is_still_a_chat_session(
    rig: BrainRig,
) -> None:
    session = await _hosted_session(rig, ChatMember.GEMINI)
    own: dict[str, Any] = {"entry": "agy", "harness": "agy", "session_key": session}
    async with _client(rig) as client:
        r = await client.post(
            "/missions/M-0001/seat:transfer",
            json={"to": own, "consent": CONSENT},
            headers=_headers("agy", session, hosted=True),
        )
        assert r.status_code == 200, r.text
    assert _holder(rig).entry == CHAT_BRAIN_ENTRY


async def test_a_seat_registered_under_a_native_entry_in_an_old_log_still_finds_its_chat(
    rig: BrainRig,
) -> None:
    session = await _hosted_session(rig, ChatMember.GEMINI)
    own: dict[str, Any] = {"entry": "agy", "harness": "agy", "session_key": session}
    async with _client(rig) as client:
        # a native session gives the seat away with an explicit ``to``: taken as written
        r = await client.post(
            "/missions/M-0001/seat:transfer",
            json={"to": own, "consent": CONSENT},
            headers=_headers("codex", "native-1", hosted=False),
        )
        assert r.status_code == 200, r.text
    holder = _holder(rig)
    assert holder.entry == "agy"
    state = rig.kernel.state
    thread = hosted_brain_thread(state, holder)
    assert thread is not None
    assert thread_mission(state, thread) == "M-0001"
    assert [(m, t) for m, t, _ in hosted_seats(state)] == [("M-0001", thread)]


async def test_a_native_session_without_to_takes_the_seat_under_its_own_entry(
    rig: BrainRig,
) -> None:
    async with _client(rig) as client:
        r = await client.post(
            "/missions/M-0001/seat:transfer",
            json={"consent": CONSENT},
            headers=_headers("codex", "native-1", hosted=False),
        )
        assert r.status_code == 200, r.text
    holder = _holder(rig)
    assert (holder.entry, holder.harness, holder.session_key) == ("codex", Vendor.CODEX, "native-1")


async def test_the_user_cannot_leave_to_out(rig: BrainRig) -> None:
    async with _client(rig) as client:
        r = await client.post(
            "/missions/M-0001/seat:transfer",
            json={"consent": {"channel": "console"}},
            headers={**AUTH, "X-Orchestra-Entry": "console"},
        )
    assert r.status_code == 409
    assert "'to'" in r.json()["hint"]


async def test_a_refused_claim_tells_the_next_step(rig: BrainRig) -> None:
    async with _client(rig) as client:
        first = await client.post(
            "/missions/M-0001/seat:claim", headers=_headers("codex", "native-1", hosted=False)
        )
        assert first.status_code == 200, first.text
        r = await client.post(
            "/missions/M-0001/seat:claim", headers=_headers("agy", "native-2", hosted=False)
        )
    assert r.status_code == 409
    assert "seat_transfer(mission_id, question, answer)" in r.json()["hint"]
