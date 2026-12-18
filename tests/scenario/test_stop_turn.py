"""T-050: the user stops the turn a brain is answering; the session and the chat carry on."""

from datetime import timedelta
from pathlib import Path

import httpx

from brain_support import CLAUDE, GEMINI, BrainRig, ControlledDriver, make_rig
from orchestra.kernel.api import create_app
from orchestra.kernel.brains import STOPPED_MARK
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.reducers import RejectCode
from orchestra.schemas.chat import ChatMessageBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.payloads import BrainTurnStopped, ChatProgress

from support import TOKEN, Run, poll_until

THREAD = "thread-1"


async def say(rig: BrainRig, text: str, *mentions: object) -> int:
    body = ChatMessageBody.model_validate({"text": text, "mentions": list(mentions)})
    return (await rig.chat.send_user_message(body)).round


def done(rig: BrainRig, round_: int, member: object) -> bool:
    current = rig.kernel.state.chat.rounds.get(round_)
    return current is not None and member in current.done


async def test_stopping_ends_the_turn_keeps_the_text_and_the_session(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude = ControlledDriver(Vendor.CLAUDE, prefix="c")
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: ControlledDriver(Vendor.AGY, prefix="h")}
    )
    try:
        first = await say(rig, "write a long thing", "claude")
        await poll_until(lambda: claude.active() is not None)
        claude.say("<progress>Working on it</progress>")
        claude.say("The first half of the answer")
        await poll_until(
            lambda: any(e.type is EventType.CHAT_PROGRESS for e in rig.kernel.events())
        )

        stopped = await rig.host.stop_turns(THREAD)
        assert stopped == (CLAUDE,)
        await poll_until(lambda: done(rig, first, CLAUDE))

        events = [e for e in rig.kernel.events() if e.type is EventType.BRAIN_TURN_STOPPED]
        assert len(events) == 1 and events[0].actor == UserActor(entry="console")
        answers = rig.texts("claude", "message")
        assert answers[-1].startswith("The first half of the answer")
        assert answers[-1].endswith(STOPPED_MARK)
        progress = [
            ChatProgress.model_validate(e.payload).text
            for e in rig.kernel.events()
            if e.type is EventType.CHAT_PROGRESS
        ]
        assert progress == ["Working on it"]
        assert "interrupt" in claude.methods()
        assert rig.kernel.state.chat.busy_round(CLAUDE) is None

        # the session is kept: the next message continues in it, nothing is opened again
        second = await say(rig, "go on", "claude")
        await poll_until(lambda: claude.active() is not None)
        claude.complete("and the second half")
        await poll_until(lambda: done(rig, second, CLAUDE))
        assert claude.methods().count("open") == 1 and "resume" not in claude.methods()
        assert rig.texts("claude", "message")[-1] == "and the second half"
    finally:
        await rig.close()


async def test_stopping_with_nobody_answering_writes_nothing(
    tmp_path: Path, clock: ManualClock
) -> None:
    rig = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: ControlledDriver(Vendor.CLAUDE), GEMINI: ControlledDriver(Vendor.AGY)},
    )
    try:
        assert await rig.host.stop_turns(THREAD) == ()
        assert not any(e.type is EventType.BRAIN_TURN_STOPPED for e in rig.kernel.events())
    finally:
        await rig.close()


async def test_both_brains_answering_are_stopped_with_one_event(
    tmp_path: Path, clock: ManualClock
) -> None:
    claude, hydrogen = ControlledDriver(Vendor.CLAUDE), ControlledDriver(Vendor.AGY, prefix="h")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    try:
        first = await say(rig, "both of you", "claude", "gemini")
        await poll_until(lambda: claude.active() is not None and hydrogen.active() is not None)
        assert set(await rig.host.stop_turns(THREAD)) == {CLAUDE, GEMINI}
        await poll_until(lambda: done(rig, first, CLAUDE) and done(rig, first, GEMINI))
        stops = [e for e in rig.kernel.events() if e.type is EventType.BRAIN_TURN_STOPPED]
        assert len(stops) == 1
        assert set(BrainTurnStopped.model_validate(stops[0].payload).members) == {CLAUDE, GEMINI}
        assert "interrupt" in claude.methods() and "interrupt" in hydrogen.methods()
    finally:
        await rig.close()


async def test_only_the_named_brain_is_stopped(tmp_path: Path, clock: ManualClock) -> None:
    claude, hydrogen = ControlledDriver(Vendor.CLAUDE), ControlledDriver(Vendor.AGY, prefix="h")
    rig = await make_rig(tmp_path, clock, {CLAUDE: claude, GEMINI: hydrogen})
    try:
        first = await say(rig, "both of you", "claude", "gemini")
        await poll_until(lambda: claude.active() is not None and hydrogen.active() is not None)
        assert await rig.host.stop_turns(THREAD, (GEMINI,)) == (GEMINI,)
        await poll_until(lambda: done(rig, first, GEMINI))
        assert not done(rig, first, CLAUDE) and "interrupt" not in claude.methods()
        claude.complete("still going")
        await poll_until(lambda: done(rig, first, CLAUDE))
    finally:
        await rig.close()


async def test_a_wake_that_was_waiting_is_handled_after_a_stopped_turn(
    tmp_path: Path, clock: ManualClock
) -> None:
    """A stopped turn does not block the brain: the next package (here, the user's next
    message, queued while it answered) is delivered and answered."""
    claude = ControlledDriver(Vendor.CLAUDE)
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: ControlledDriver(Vendor.AGY, prefix="h")}
    )
    try:
        first = await say(rig, "first", "claude")
        await poll_until(lambda: claude.active() is not None)
        queued = await say(rig, "and one more thing", "claude")  # joins while it answers
        await rig.host.stop_turns(THREAD)
        await poll_until(lambda: done(rig, first, CLAUDE))
        clock.advance(timedelta(seconds=10))
        await poll_until(lambda: claude.active() is not None)
        claude.complete("handled the queued message")
        await poll_until(lambda: "handled the queued message" in rig.texts("claude", "message"))
        assert rig.kernel.state.chat.busy_round(CLAUDE) is None
        assert done(rig, queued, CLAUDE)
    finally:
        await rig.close()


def test_only_the_user_can_stop_a_turn() -> None:
    stop = BrainTurnStopped(thread=THREAD, members=(CLAUDE,))
    Run().do(stop, actor=UserActor(entry="console"), mission=None)
    error = Run().reject(stop, actor=KernelActor(), mission=None)
    assert error.code is RejectCode.NOT_AUTHORIZED


async def test_the_stop_route_and_client_end_the_turn(tmp_path: Path, clock: ManualClock) -> None:
    claude = ControlledDriver(Vendor.CLAUDE)
    rig = await make_rig(
        tmp_path, clock, {CLAUDE: claude, GEMINI: ControlledDriver(Vendor.AGY, prefix="h")}
    )
    try:
        app = create_app(rig.kernel, TOKEN, 51299, chat_commands=rig.chat, brains=rig.host)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        headers = {"Authorization": f"Bearer {TOKEN}", "X-Orchestra-Entry": "console"}
        base = "http://127.0.0.1:51299/api/v1"
        async with httpx.AsyncClient(transport=transport, base_url=base, headers=headers) as http:
            nothing = await http.post(f"/chat/threads/{THREAD}:stop")
            assert nothing.status_code == 200 and nothing.json()["stopped"] == []
            first = await say(rig, "go", "claude")
            await poll_until(lambda: claude.active() is not None)
            ok = await http.post(f"/chat/threads/{THREAD}:stop", json={"members": ["claude"]})
            assert ok.status_code == 200 and ok.json()["stopped"] == ["claude"]
            await poll_until(lambda: done(rig, first, CLAUDE))
            assert (await http.post("/chat/threads/thread-99:stop")).status_code == 404
            bad = await http.post(f"/chat/threads/{THREAD}:stop", json={"members": ["user"]})
            assert bad.status_code in (409, 422)
    finally:
        await rig.close()
