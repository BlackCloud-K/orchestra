# ruff: noqa: RUF001
"""Renaming, deleting and naming conversations (T-044 part 1), and the tokens of brain turns."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from brain_support import BrainRig, ControlledDriver, make_rig
from orchestra.drivers.base import TokenUsage
from orchestra.kernel.api import create_app
from orchestra.kernel.brains import BRAIN_TASK, clean_title
from orchestra.kernel.clock import ManualClock
from orchestra.schemas.chat import ChatMessageBody, ChatThreadBody
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import BrainTurnUsage, ChatMember

from support import TOKEN, mission_spec, poll_until

PORT = 51241
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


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


def _client(rig: BrainRig) -> httpx.AsyncClient:
    app = create_app(rig.kernel, TOKEN, PORT, brains=rig.host, chat_commands=rig.chat)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH)


async def _answered(rig: BrainRig, thread: str, text: str) -> None:
    """The user says ``text`` to Claude in ``thread`` and the (controlled) brain answers it."""
    claude = rig.drivers[ChatMember.CLAUDE]
    assert isinstance(claude, ControlledDriver)
    before = len(claude.sent)
    await rig.chat.send_user_message(
        ChatMessageBody(text=text, thread=thread, mentions=(ChatMember.CLAUDE,))
    )
    await poll_until(lambda: len(claude.sent) > before)
    claude.complete("ok", TokenUsage(input_tokens=100, cached_input_tokens=40, output_tokens=7))
    await poll_until(lambda: rig.kernel.state.chat.busy_round(ChatMember.CLAUDE, thread) is None)
    await poll_until(lambda: not rig.host.generating_in(thread))


def test_clean_title_keeps_one_short_line() -> None:
    assert clean_title('"整理登录页的布局。"\n第二行') == "整理登录页的布局"
    assert clean_title("  \n  ") == ""
    assert clean_title("Login page dark theme") == "Login page dark theme"


@pytest.mark.parametrize(
    "reply",
    [
        "你好！我是 Claude Code，已在",  # the real answers of the live test (T-046)
        "我没能接管任务，也没能创建审批。",
        "好的，这个对话是关于登录页的",
        "I'm Claude, an AI assistant",
        "Sure, here is a title",
        "这个对话在做什么？",
        "整理登录页。然后改配色",
        "x" * 80,
    ],
)
def test_clean_title_rejects_what_reads_like_a_reply(reply: str) -> None:
    assert clean_title(reply) == ""


async def test_rename_and_delete_hide_a_conversation_and_keep_its_messages(
    rig: BrainRig,
) -> None:
    async with _client(rig) as client:
        created = await client.post("/chat/threads", json={"title": "草稿"})
        assert created.status_code == 201
        thread = created.json()["id"]
        renamed = await client.post(f"/chat/threads/{thread}:rename", json={"title": "新名字"})
        assert renamed.status_code == 200 and renamed.json()["title"] == "新名字"
        assert (
            await client.post(f"/chat/threads/{thread}:rename", json={"title": " "})
        ).status_code == 422
        assert (
            await client.post("/chat/threads/nope:rename", json={"title": "x"})
        ).status_code == 404

        await _answered(rig, thread, "hello")
        deleted = await client.post(f"/chat/threads/{thread}:hide")
        assert deleted.status_code == 200, deleted.text
        listed = (await client.get("/chat/threads")).json()["threads"]
        assert [t["id"] for t in listed] == ["thread-1"]
        # the log still has what was said
        history = (await client.get("/chat", params={"thread": thread})).json()
        assert history["messages"][0]["text"] == "hello"
        # a deleted conversation takes no message and cannot be renamed or deleted again
        again = await client.post("/chat/messages", json={"text": "more", "thread": thread})
        assert again.status_code == 409 and "deleted" in again.json()["reason"]
        assert (await client.post(f"/chat/threads/{thread}:hide")).status_code == 409
        assert (
            await client.post(f"/chat/threads/{thread}:rename", json={"title": "z"})
        ).status_code == 409
    assert rig.kernel.state.chat.threads[thread].hidden


async def test_delete_refuses_a_conversation_that_is_generating(rig: BrainRig) -> None:
    claude = rig.drivers[ChatMember.CLAUDE]
    assert isinstance(claude, ControlledDriver)
    async with _client(rig) as client:
        await rig.chat.send_user_message(
            ChatMessageBody(text="think", mentions=(ChatMember.CLAUDE,))
        )
        await poll_until(lambda: bool(claude.sent))
        await poll_until(lambda: rig.host.generating_in("thread-1") == (ChatMember.CLAUDE,))
        view = (await client.get("/brains")).json()["brains"][0]
        assert view["status"] == "answering" and view["thread"] == "thread-1"
        refused = await client.post("/chat/threads/thread-1:hide")
        assert refused.status_code == 409 and "generating" in refused.json()["reason"]
        claude.complete("done")
        await poll_until(lambda: not rig.host.generating_in("thread-1"))
        assert (await client.post("/chat/threads/thread-1:hide")).status_code == 200


async def test_delete_refuses_a_conversation_that_commands_a_mission(rig: BrainRig) -> None:
    claude = rig.drivers[ChatMember.CLAUDE]
    assert isinstance(claude, ControlledDriver)
    async with _client(rig) as client:
        await _answered(rig, "thread-1", "hi")
        session = next(c.session for c in reversed(claude.calls) if c.session is not None)
        headers = {
            "X-Orchestra-Entry": "mcp",
            "X-Orchestra-Vendor": "claude",
            "X-Orchestra-Session": session,
            "X-Orchestra-Brain-Entry": "chat",
        }
        await client.post("/missions", json=mission_spec("M-0001").model_dump(mode="json"))
        claimed = await client.post("/missions/M-0001/seat:claim", headers=headers)
        assert claimed.status_code == 200, claimed.text
        listed = (await client.get("/chat/threads")).json()["threads"]
        assert listed[0]["commanding"] == ["M-0001"] and listed[0]["seat_member"] == "claude"
        refused = await client.post("/chat/threads/thread-1:hide")
        assert refused.status_code == 409
        assert "M-0001" in refused.json()["reason"] and "Transfer" in refused.json()["hint"]


async def test_deleting_a_conversation_ends_its_brain_session(rig: BrainRig) -> None:
    claude = rig.drivers[ChatMember.CLAUDE]
    assert isinstance(claude, ControlledDriver)
    async with _client(rig) as client:
        await _answered(rig, "thread-1", "hi")
        assert "close" not in claude.methods()
        assert (await client.post("/chat/threads/thread-1:hide")).status_code == 200
        await poll_until(lambda: "close" in claude.methods())


async def test_suggest_title_asks_the_cheapest_model_once(rig: BrainRig) -> None:
    claude = rig.drivers[ChatMember.CLAUDE]
    assert isinstance(claude, ControlledDriver)
    async with _client(rig) as client:
        await _answered(rig, "thread-1", "帮我把登录页改成深色主题")
        calls_before = len(claude.sent)
        request = asyncio.create_task(client.post("/chat/threads/thread-1:suggest_title"))
        await poll_until(lambda: len(claude.sent) > calls_before)
        claude.complete("「深色登录页」\n多余的话", TokenUsage(input_tokens=50, output_tokens=5))
        response = await request
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["thread"]["title"] == "深色登录页"
        assert (body["by"], body["model"]) == ("claude", "haiku")
        opened = [c for c in claude.calls if c.method == "open"][-1]
        assert opened.spec is not None and opened.spec.model == "claude-haiku-5-5"
        assert opened.spec.effort == "low"
        # a bare session in an empty directory of its own: no tools, no kernel MCP server (it
        # once claimed a seat and asked for an approval), no project rules, no chat task
        assert opened.spec.bare is True
        assert opened.spec.task != BRAIN_TASK
        assert opened.spec.worktree != rig.project
        assert rig.project not in opened.spec.worktree.parents
        assert "do not answer" in opened.spec.instructions.lower()
        assert "深色主题" in claude.sent[-1].text
        assert sum(1 for c in claude.calls if c.method == "send") == calls_before + 1
    usage = [
        BrainTurnUsage.model_validate(e.payload)
        for e in rig.kernel.events()
        if e.type is EventType.BRAIN_TURN_USAGE
    ]
    assert [u.input_tokens for u in usage] == [100, 50]  # the answer, then the naming call
    assert [u.purpose for u in usage] == ["chat", "title"]


async def test_suggest_title_failures_keep_the_old_name_and_say_why(rig: BrainRig) -> None:
    claude = rig.drivers[ChatMember.CLAUDE]
    assert isinstance(claude, ControlledDriver)
    async with _client(rig) as client:
        empty = await client.post("/chat/threads", json=ChatThreadBody(title="空").model_dump())
        thread = empty.json()["id"]
        none_said = await client.post(f"/chat/threads/{thread}:suggest_title")
        assert none_said.status_code == 422 and "no message" in none_said.json()["reason"]

        await _answered(rig, "thread-1", "hello")
        before = len(claude.sent)
        request = asyncio.create_task(client.post("/chat/threads/thread-1:suggest_title"))
        await poll_until(lambda: len(claude.sent) > before)
        claude.fail("no quota")
        failed = await request
        assert failed.status_code == 502
        assert "no quota" in failed.json()["reason"] and "old name" in failed.json()["hint"]
        listed = (await client.get("/chat/threads")).json()["threads"]
        assert listed[0]["title"] == "对话 1"

        assert (await client.post("/chat/threads/nope:suggest_title")).status_code == 404


async def test_a_finished_turn_records_its_tokens_and_the_seats_it_held(rig: BrainRig) -> None:
    await _answered(rig, "thread-1", "first")
    entries = [e for e in rig.kernel.events() if e.type is EventType.BRAIN_TURN_USAGE]
    assert len(entries) == 1
    usage = BrainTurnUsage.model_validate(entries[0].payload)
    assert (usage.member, usage.thread, usage.round) == (ChatMember.CLAUDE, "thread-1", 1)
    assert (usage.input_tokens, usage.cached_tokens, usage.output_tokens) == (100, 40, 7)
    assert usage.missions == () and usage.at is not None
    # a turn whose driver reported nothing writes nothing
    claude = rig.drivers[ChatMember.CLAUDE]
    assert isinstance(claude, ControlledDriver)
    await rig.chat.send_user_message(ChatMessageBody(text="second", mentions=(ChatMember.CLAUDE,)))
    await poll_until(lambda: len(claude.sent) == 2)
    claude.complete("quiet")
    await poll_until(lambda: rig.kernel.state.chat.busy_round(ChatMember.CLAUDE) is None)
    assert len([e for e in rig.kernel.events() if e.type is EventType.BRAIN_TURN_USAGE]) == 1


async def test_suggest_title_refuses_an_answer_that_reads_like_a_reply(rig: BrainRig) -> None:
    claude = rig.drivers[ChatMember.CLAUDE]
    assert isinstance(claude, ControlledDriver)
    async with _client(rig) as client:
        await _answered(rig, "thread-1", "hello")
        before = len(claude.sent)
        request = asyncio.create_task(client.post("/chat/threads/thread-1:suggest_title"))
        await poll_until(lambda: len(claude.sent) > before)
        claude.complete("你好！我是 Claude Code，已在", TokenUsage(input_tokens=9, output_tokens=3))
        refused = await request
        assert refused.status_code == 502
        assert "no usable title" in refused.json()["reason"]
        assert (await client.get("/chat/threads")).json()["threads"][0]["title"] == "对话 1"
    # the tokens were spent all the same, and are recorded as a naming call
    spent = [
        BrainTurnUsage.model_validate(e.payload)
        for e in rig.kernel.events()
        if e.type is EventType.BRAIN_TURN_USAGE
    ]
    assert spent[-1].purpose == "title" and spent[-1].input_tokens == 9


async def test_a_hydrogen_turn_records_its_tokens_under_hydrogen(rig: BrainRig) -> None:
    """The usage page showed only Claude (T-046): every brain turn, Hydrogen's too, writes a
    ``brain.turn_usage`` with the member and the driver's numbers."""
    hydrogen = rig.drivers[ChatMember.GEMINI]
    assert isinstance(hydrogen, ControlledDriver)
    await rig.chat.send_user_message(
        ChatMessageBody(text="hi", thread="thread-1", mentions=(ChatMember.GEMINI,))
    )
    await poll_until(lambda: len(hydrogen.sent) == 1)
    hydrogen.complete(
        "ok", TokenUsage(input_tokens=11_000, cached_input_tokens=9_000, output_tokens=91)
    )
    await poll_until(lambda: any(e.type is EventType.BRAIN_TURN_USAGE for e in rig.kernel.events()))
    turns = [
        BrainTurnUsage.model_validate(e.payload)
        for e in rig.kernel.events()
        if e.type is EventType.BRAIN_TURN_USAGE
    ]
    assert [(t.member, t.input_tokens, t.cached_tokens, t.output_tokens) for t in turns] == [
        (ChatMember.GEMINI, 11_000, 9_000, 91)
    ]
    assert turns[0].purpose == "chat"
