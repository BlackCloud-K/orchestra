"""T-075: a brain's model and effort are remembered per conversation; the project default is
what a conversation without a choice of its own uses."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from brain_support import CLAUDE, GEMINI, BrainRig, ControlledDriver, make_rig
from orchestra.kernel.brains_api import register_brain_routes
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.reducers import replay
from orchestra.schemas.api import ApiError
from orchestra.schemas.brains import BrainChanged, BrainsView
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType

from support import poll_until

BASE = "http://127.0.0.1:51239/api/v1"
THREAD_1 = "thread-1"


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock) -> AsyncIterator[BrainRig]:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    hydrogen = ControlledDriver(Vendor.AGY, prefix="h")
    made = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    yield made
    await made.close()


@pytest.fixture
async def client(rig: BrainRig) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    register_brain_routes(app, rig.host)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        yield c


async def second_thread(rig: BrainRig) -> str:
    _, made = await rig.chat.create_thread()
    return made.id


def claude_of(view: BrainsView) -> tuple[str, str, bool]:
    brain = view.brains[0]
    return brain.model, brain.effort, brain.overridden


async def test_a_choice_for_one_conversation_leaves_the_others_on_the_default(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    other = await second_thread(rig)
    r = await client.post(
        "/brains/claude", json={"model": "sonnet", "effort": "low", "thread": other}
    )
    assert r.status_code == 200
    changed = BrainChanged.model_validate(r.json())
    assert changed.changed and changed.brain.overridden
    assert (changed.brain.default_model, changed.brain.default_effort) == ("opus", "high")

    mine = BrainsView.model_validate((await client.get(f"/brains?thread={other}")).json())
    assert mine.thread == other and claude_of(mine) == ("sonnet", "low", True)
    first = BrainsView.model_validate((await client.get(f"/brains?thread={THREAD_1}")).json())
    assert claude_of(first) == ("opus", "high", False)
    default = BrainsView.model_validate((await client.get("/brains")).json())
    assert default.thread is None and claude_of(default) == ("opus", "high", False)
    event = next(e for e in rig.kernel.events() if e.type is EventType.BRAIN_CONFIGURED)
    assert event.payload["thread"] == other


async def test_the_default_applies_to_conversations_without_a_choice_of_their_own(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    other = await second_thread(rig)
    await client.post("/brains/claude", json={"model": "sonnet", "effort": "low", "thread": other})
    await client.post("/brains/claude", json={"model": "haiku", "effort": "medium"})
    mine = BrainsView.model_validate((await client.get(f"/brains?thread={other}")).json())
    first = BrainsView.model_validate((await client.get(f"/brains?thread={THREAD_1}")).json())
    assert claude_of(mine) == ("sonnet", "low", True)  # its own choice wins
    assert claude_of(first) == ("haiku", "medium", False)
    assert (mine.brains[0].default_model, mine.brains[0].default_effort) == ("haiku", "medium")


async def test_restoring_the_default_drops_the_conversations_own_choice(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    other = await second_thread(rig)
    await client.post("/brains/claude", json={"model": "sonnet", "effort": "low", "thread": other})
    r = await client.delete(f"/brains/claude?thread={other}")
    assert r.status_code == 200
    changed = BrainChanged.model_validate(r.json())
    assert changed.changed and not changed.brain.overridden
    assert (changed.brain.model, changed.brain.effort) == ("opus", "high")
    assert rig.kernel.state.chat.brains[CLAUDE].overrides == {}
    again = BrainChanged.model_validate(
        (await client.delete(f"/brains/claude?thread={other}")).json()
    )
    assert again.changed is False  # nothing left to drop, nothing written


async def test_a_thread_that_does_not_exist_or_a_missing_thread_is_refused(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    body = {"model": "sonnet", "effort": "low", "thread": "thread-9"}
    for r in (
        await client.post("/brains/claude", json=body),
        await client.get("/brains?thread=thread-9"),
        await client.delete("/brains/claude?thread=thread-9"),
    ):
        assert r.status_code == 404
        assert "thread-9" in ApiError.model_validate(r.json()).reason
    missing = await client.delete("/brains/claude")
    assert missing.status_code == 422
    assert EventType.BRAIN_CONFIGURED not in [e.type for e in rig.kernel.events()]
    bad = await client.post(
        "/brains/claude", json={"model": "gpt-9", "effort": "low", "thread": THREAD_1}
    )
    assert bad.status_code == 422  # the whitelist is checked when the choice is made


async def test_only_the_conversation_that_changed_gets_a_new_session(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    claude = rig.drivers[CLAUDE]
    assert isinstance(claude, ControlledDriver)
    other = await second_thread(rig)
    one = await rig.chat.send_user_message(ChatMessageBody(text="first", mentions=(CLAUDE,)))
    await poll_until(lambda: len(claude.sent) >= 1)
    claude.complete("done 1")
    two = await rig.chat.send_user_message(
        ChatMessageBody(text="second", thread=other, mentions=(CLAUDE,))
    )
    await poll_until(lambda: len(claude.sent) >= 2)
    claude.complete("done 2")
    await poll_until(
        lambda: (
            CLAUDE in rig.kernel.state.chat.thread(other).rounds[two.round].done
            and CLAUDE in rig.kernel.state.chat.thread(THREAD_1).rounds[one.round].done
        )
    )
    sessions = rig.kernel.state.chat.brains[CLAUDE].sessions
    assert sessions[THREAD_1].session_model == sessions[other].session_model == "opus"

    await client.post("/brains/claude", json={"model": "haiku", "effort": "low", "thread": other})
    # the other conversation's session is not touched
    third = await rig.chat.send_user_message(ChatMessageBody(text="again", mentions=(CLAUDE,)))
    await poll_until(lambda: len(claude.sent) >= 3)
    claude.complete("done 3")
    await poll_until(
        lambda: CLAUDE in rig.kernel.state.chat.thread(THREAD_1).rounds[third.round].done
    )
    assert rig.kernel.state.chat.brains[CLAUDE].sessions[THREAD_1].session_model == "opus"
    used = {c.spec.model for c in claude.calls if c.spec is not None}
    assert "claude-haiku-5-5" not in used  # no session of this conversation took the new model

    # the changed conversation's next turn runs on the new model
    await rig.chat.send_user_message(
        ChatMessageBody(text="and here", thread=other, mentions=(CLAUDE,))
    )
    await poll_until(lambda: len(claude.sent) >= 4)
    spec = next(c.spec for c in reversed(claude.calls) if c.spec is not None)
    assert spec.model == "claude-haiku-5-5" and spec.effort == "low"
    claude.complete("done 4")
    await poll_until(
        lambda: rig.kernel.state.chat.brains[CLAUDE].sessions[other].session_model == "haiku"
    )
    assert rig.kernel.state.chat.brains[CLAUDE].sessions[THREAD_1].session_model == "opus"


async def test_a_log_from_before_conversations_had_choices_replays_as_the_default(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    # An old ``brain.configured`` has no thread; it is the project default, as it always was.
    await client.post("/brains/claude", json={"model": "sonnet", "effort": "low"})
    event = next(e for e in rig.kernel.events() if e.type is EventType.BRAIN_CONFIGURED)
    old = event.model_copy(
        update={"payload": {k: v for k, v in event.payload.items() if k not in ("thread", "reset")}}
    )
    assert "thread" not in old.payload
    events = [old if e.seq == event.seq else e for e in rig.kernel.events()]
    state = replay(events)
    record = state.chat.brains[CLAUDE]
    assert (record.model, record.effort) == ("sonnet", "low") and record.overrides == {}
