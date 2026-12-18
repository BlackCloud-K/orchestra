"""Choosing the brains' model and effort (CON-06) and the chat identity of a hosted brain
(CHT-05), through the HTTP routes."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from brain_support import CLAUDE, GEMINI, BrainRig, ControlledDriver, fake_brain, make_rig
from orchestra.drivers.fake import FakeDriver
from orchestra.kernel.api import create_app
from orchestra.kernel.brains_api import register_brain_routes
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.server import TOKEN_FILE, run_kernel
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    ApiError,
    KernelInfo,
)
from orchestra.schemas.brains import BrainChanged, BrainStatus, BrainsView
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import BrainConfigured, BrainSessionStarted, ChatMember

from support import TOKEN, mission_spec, poll_until, write_default_configs

PORT = 51234
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def error_of(response: httpx.Response) -> ApiError:
    error = ApiError.model_validate(response.json())
    assert error.reason and error.hint
    return error


async def ask(rig: BrainRig, text: str, *mentions: Any) -> int:
    sent = await rig.chat.send_user_message(ChatMessageBody(text=text, mentions=tuple(mentions)))
    return sent.round


def answered(rig: BrainRig, round_: int, member: Any) -> bool:
    return member in rig.kernel.state.chat.rounds[round_].done


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock) -> AsyncIterator[BrainRig]:
    drivers = {
        CLAUDE: fake_brain(Vendor.CLAUDE, default_text="claude says"),
        GEMINI: fake_brain(Vendor.AGY, default_text="hydrogen says"),
    }
    made = await make_rig(tmp_path, clock, drivers)
    yield made
    await made.close()


@pytest.fixture
async def client(rig: BrainRig) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    register_brain_routes(app, rig.host)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        yield c


# ---------------------------------------------------------------------------- the list


async def test_the_list_shows_both_brains_with_their_whitelists(
    client: httpx.AsyncClient,
) -> None:
    r = await client.get("/brains")
    assert r.status_code == 200
    view = BrainsView.model_validate(r.json())
    claude, gemini = view.brains
    assert (claude.member, claude.vendor) == (CLAUDE, Vendor.CLAUDE)
    assert (claude.model, claude.effort) == ("opus", "high")
    assert claude.models == ("opus", "sonnet", "haiku", "fable") and claude.efforts == (
        "low",
        "medium",
        "high",
    )
    assert (gemini.member, gemini.vendor) == (GEMINI, Vendor.AGY)
    assert (gemini.model, gemini.effort) == ("hydrogen", "medium")
    assert gemini.models == ("hydrogen",)
    for brain in view.brains:
        assert brain.status is BrainStatus.IDLE and brain.session_id is None
        assert brain.running is None and brain.error is None


# ---------------------------------------------------------------------------- choosing


@pytest.mark.parametrize(
    ("member", "body", "status", "word"),
    [
        ("claude", {"model": "gpt-9", "effort": "high"}, 422, "not offered"),
        ("claude", {"model": "opus", "effort": "turbo"}, 422, "effort"),
        ("gemini", {"model": "sonnet", "effort": "low"}, 422, "not offered"),
        ("claude", {"model": "opus"}, 422, "not valid"),
        ("claude", {"model": "", "effort": "high"}, 422, "not valid"),
        ("user", {"model": "opus", "effort": "high"}, 404, "no brain"),
        ("nobody", {"model": "sol", "effort": "high"}, 404, "no brain"),
    ],
)
async def test_a_choice_outside_the_whitelist_is_refused_with_a_reason_and_a_hint(
    client: httpx.AsyncClient,
    rig: BrainRig,
    *,
    member: str,
    body: dict[str, str],
    status: int,
    word: str,
) -> None:
    r = await client.post(f"/brains/{member}", json=body)
    assert r.status_code == status
    assert word in error_of(r).reason
    assert EventType.BRAIN_CONFIGURED not in rig.types()


async def test_choosing_before_a_session_exists_loses_no_cache(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    r = await client.post("/brains/claude", json={"model": "sonnet", "effort": "low"})
    assert r.status_code == 200
    changed = BrainChanged.model_validate(r.json())
    assert changed.changed and changed.cache_warning is False and changed.applies == "next_turn"
    assert (changed.brain.model, changed.brain.effort) == ("sonnet", "low")
    event = next(e for e in rig.kernel.events() if e.type is EventType.BRAIN_CONFIGURED)
    assert changed.seq == event.seq
    assert BrainConfigured.model_validate(event.payload).model == "sonnet"
    assert event.actor.kind == "user"


async def test_choosing_what_is_already_chosen_writes_nothing(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    r = await client.post("/brains/claude", json={"model": "opus", "effort": "high"})
    changed = BrainChanged.model_validate(r.json())
    assert changed.changed is False and changed.applies == "unchanged" and changed.seq is None
    assert EventType.BRAIN_CONFIGURED not in rig.types()


async def test_a_new_model_takes_effect_on_the_next_turn_and_warns_about_the_cache(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, FakeDriver)
    first = await ask(rig, "one")
    await poll_until(lambda: answered(rig, first, CLAUDE))
    session = rig.kernel.state.chat.brains[CLAUDE].session_id

    r = await client.post("/brains/claude", json={"model": "sonnet", "effort": "medium"})
    changed = BrainChanged.model_validate(r.json())
    assert changed.cache_warning is True  # the process restarts, the prompt cache may be lost
    running = changed.brain.running
    assert running is not None and (running.model, running.effort) == ("opus", "high")
    assert "close" not in [c.method for c in claude.calls]  # nothing restarts before the turn

    second = await ask(rig, "two")
    await poll_until(lambda: answered(rig, second, CLAUDE))
    record = rig.kernel.state.chat.brains[CLAUDE]
    assert (record.session_id, record.session_model, record.session_effort) == (
        session,
        "sonnet",
        "medium",
    )
    methods = [c.method for c in claude.calls]
    restart = methods.index("close")
    assert methods[restart + 1] == "resume"  # the process restarts and resumes the same session
    resumed = claude.calls[restart + 1]
    assert resumed.session == session and resumed.spec is not None
    assert (resumed.spec.model, resumed.spec.effort) == ("claude-sonnet-5-5", "medium")
    assert rig.host.view_of(CLAUDE).running is None
    started = [
        BrainSessionStarted.model_validate(e.payload)
        for e in rig.kernel.events()
        if e.type is EventType.BRAIN_SESSION_STARTED
    ]
    assert [(s.model, s.effort) for s in started] == [("opus", "high"), ("sonnet", "medium")]


async def test_a_change_made_while_the_brain_answers_waits_for_the_end_of_the_turn(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        first = await ask(rig, "long")
        await poll_until(lambda: rig.kernel.state.chat.busy_round(CLAUDE) is not None)
        assert rig.host.view_of(CLAUDE).status is BrainStatus.ANSWERING
        changed = await rig.host.configure(
            CLAUDE, rig.host.choice(CLAUDE).model_copy(update={"model": "haiku"})
        )
        assert changed.cache_warning  # a session exists
        assert "close" not in claude.methods()  # the running turn is not disturbed
        claude.complete("done")
        await poll_until(lambda: answered(rig, first, CLAUDE))
        assert "close" not in claude.methods()  # restarted only when the next turn needs it

        second = await ask(rig, "next")
        await poll_until(lambda: claude.active() is not None)
        methods = claude.methods()
        assert methods.index("close") < methods.index("resume")
        resumed = next(c for c in claude.calls if c.method == "resume")
        assert resumed.spec is not None and resumed.spec.model == "claude-haiku-5-5"
        claude.complete("again")
        await poll_until(lambda: answered(rig, second, CLAUDE))
    finally:
        await rig.close()


async def test_geminis_effort_can_change_while_the_listed_model_stays(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    hydrogen = rig.drivers[GEMINI]
    assert isinstance(hydrogen, FakeDriver)
    first = await ask(rig, "hi", GEMINI)
    await poll_until(lambda: answered(rig, first, GEMINI))
    r = await client.post("/brains/gemini", json={"model": "hydrogen", "effort": "high"})
    changed = BrainChanged.model_validate(r.json())
    assert changed.changed and changed.cache_warning is False
    second = await ask(rig, "again", GEMINI)
    await poll_until(lambda: answered(rig, second, GEMINI))
    resumed = next(c for c in hydrogen.calls if c.method == "resume")
    assert resumed.spec is not None
    assert (resumed.spec.model, resumed.spec.effort) == ("gemini-4-hydrogen", "high")


async def test_an_error_shows_in_the_list_until_the_next_good_turn(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c", fail_open=RuntimeError("no CLI"))
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: fake_brain(Vendor.AGY, default_text="h")}
    )
    try:
        await ask(rig, "hi")
        await poll_until(lambda: rig.host.view_of(CLAUDE).status is BrainStatus.ERROR)
        view = rig.host.view_of(CLAUDE)
        assert view.error is not None and "no CLI" in view.error
        assert rig.host.view_of(GEMINI).status is BrainStatus.IDLE
    finally:
        await rig.close()


# ---------------------------------------------------------------------------- chat identity


async def test_a_hosted_brain_claims_the_seat_as_a_chat_session(
    rig: BrainRig,
) -> None:
    app = create_app(
        rig.kernel,
        TOKEN,
        PORT,
        chat_commands=rig.chat,
        brains=rig.host,
        chat_config=rig.config.chat,
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as api:
        round_ = await ask(rig, "hello")
        await poll_until(lambda: answered(rig, round_, CLAUDE))
        session = rig.kernel.state.chat.brains[CLAUDE].session_id
        assert session is not None
        assert (
            await api.post("/missions", json=mission_spec().model_dump(mode="json"))
        ).status_code == 201
        assert (
            await api.post("/missions/M-0001/branches", json={"id": "B-01", "title": "main"})
        ).status_code == 201
        assert (await api.post("/missions/M-0001:activate")).status_code == 200

        def headers(session_id: str, *, chat: bool) -> dict[str, str]:
            found = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: session_id}
            if chat:
                found[HEADER_BRAIN_ENTRY] = "chat"
            return found

        async def claim(session_id: str, *, chat: bool) -> str:
            """Claim and then release the seat as this session; the holder's entry."""
            r = await api.post(
                "/missions/M-0001/seat:claim", headers=headers(session_id, chat=chat)
            )
            assert r.status_code == 200, r.text
            seat = rig.kernel.state.missions["M-0001"].seat
            assert seat is not None
            entry = seat.holder.entry
            proof = {**headers(session_id, chat=chat), HEADER_SEAT_TOKEN: r.json()["token"]}
            released = await api.post(
                "/missions/M-0001/seat:release", json={"reason": "test"}, headers=proof
            )
            assert released.status_code == 200, released.text
            return entry

        # A session cannot pretend to be a hosted brain: the kernel knows the sessions it started.
        assert await claim("other-session", chat=True) == "claude-code"
        assert await claim(session, chat=False) == "claude-code"  # it did not say chat
        assert await claim(session, chat=True) == "chat"
        seat = rig.kernel.state.missions["M-0001"].seat
        assert seat is None
        # holding it as a chat session makes it the commander a plain message goes to
        r = await api.post("/missions/M-0001/seat:claim", headers=headers(session, chat=True))
        assert r.status_code == 200
        sent = await rig.chat.send_user_message(ChatMessageBody(text="status?"))
        assert sent.to == (CLAUDE,)


async def test_a_served_kernel_hosts_scripted_brains_end_to_end(tmp_path: Path) -> None:
    """``run_kernel`` with scripted drivers: the routes are mounted, the host runs, a message
    gets an answer, and stopping the kernel stops the host."""
    project = tmp_path / "project"
    project.mkdir()
    config_dir = tmp_path / "cfg"
    write_default_configs(config_dir)
    stop = asyncio.Event()
    ready: asyncio.Future[KernelInfo] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(
        run_kernel(
            project,
            config_dir=config_dir,
            clock=ManualClock(),
            stop=stop,
            on_ready=ready.set_result,
            fake_drivers=True,
        )
    )
    try:
        info = await asyncio.wait_for(ready, 20)
        token = (config_dir / TOKEN_FILE).read_text(encoding="utf-8").strip()
        base = f"http://127.0.0.1:{info.port}/api/v1"
        async with httpx.AsyncClient(
            base_url=base, trust_env=False, headers={"Authorization": f"Bearer {token}"}
        ) as client:
            brains = BrainsView.model_validate((await client.get("/brains")).json())
            assert [b.member for b in brains.brains] == [CLAUDE, GEMINI, ChatMember.CODEX]
            sent = await client.post("/chat/messages", json={"text": "hello there"})
            assert sent.status_code == 201
            async with asyncio.timeout(20):
                while True:
                    history = (await client.get("/chat")).json()
                    texts = [m["text"] for m in history["messages"] if m["author"] == "claude"]
                    if "Fake brain: heard you." in texts:
                        break
                    await asyncio.sleep(0.05)
            record = BrainsView.model_validate((await client.get("/brains")).json()).brains[0]
            assert record.session_id is not None
    finally:
        stop.set()
        await asyncio.wait_for(task, 20)
