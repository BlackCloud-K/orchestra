"""The group chat's HTTP routes, on an application built here (architecture.md 6.1)."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from orchestra.kernel.chat import ChatCommands, ChatError
from orchestra.kernel.chat_api import register_chat_routes
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import CommandRejectedError, Commands, NotFoundError
from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers import InvalidEventError, RejectCode
from orchestra.schemas.api import ApiError
from orchestra.schemas.chat import BrainTurnOutput, ChatHistory, ChatMessageBody, ChatSent
from orchestra.schemas.config import ChatConfig
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import ChatMember, CommandRejected, typed_draft

from support import USER, commit

BASE = "http://127.0.0.1:51234/api/v1"


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
def chat(kernel: Kernel) -> ChatCommands:
    return ChatCommands(
        Commands(kernel),
        ChatConfig(sequential_order=(ChatMember.CLAUDE, ChatMember.GEMINI)),
    )


@pytest.fixture
async def client(chat: ChatCommands) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    register_chat_routes(app, chat)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        yield c


def error_of(response: httpx.Response) -> ApiError:
    error = ApiError.model_validate(response.json())
    assert error.reason and error.hint
    return error


async def test_a_message_is_written_and_the_answer_says_where_it_went(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    r = await client.post("/chat/messages", json={"text": "hello", "mentions": ["hydrogen"]})
    assert r.status_code == 201, r.text
    sent = ChatSent.model_validate(r.json())
    assert (sent.message, sent.round, sent.to) == ("C-0001", 1, (ChatMember.GEMINI,))
    event = next(kernel.events())
    assert event.type is EventType.CHAT_MESSAGE and event.id == sent.id
    assert event.actor.kind == "user" and getattr(event.actor, "entry", "") == "console"
    assert event.payload["text"] == "hello"


async def test_both_and_attachments_are_passed_on(client: httpx.AsyncClient) -> None:
    r = await client.post(
        "/chat/messages",
        json={"text": "compare", "both": "blind", "attachments": ["uploads/a.png"]},
    )
    assert r.status_code == 201
    sent = ChatSent.model_validate(r.json())
    assert sent.to == (ChatMember.CLAUDE, ChatMember.GEMINI)
    history = ChatHistory.model_validate((await client.get("/chat")).json())
    assert history.messages[0].attachments == ("uploads/a.png",)
    assert history.messages[0].both is not None


@pytest.mark.parametrize(
    "body",
    [
        {"text": ""},
        {"text": "   "},
        {},
        {"text": "x", "mentions": ["nobody"]},
        {"text": "x", "both": "loud"},
        {"text": "x", "attachments": ["../outside.txt"]},
        {"text": "x", "attachments": ["/abs/path"]},
        {"text": "x", "surprise": 1},
    ],
)
async def test_an_invalid_message_is_422_with_a_reason_and_a_hint(
    client: httpx.AsyncClient, kernel: Kernel, body: dict[str, object]
) -> None:
    r = await client.post("/chat/messages", json=body)
    assert r.status_code == 422
    assert error_of(r).code == "invalid_request"
    assert kernel.state.seq == 0


async def test_malformed_json_is_422(client: httpx.AsyncClient) -> None:
    r = await client.post(
        "/chat/messages", content=b"{not json", headers={"Content-Type": "application/json"}
    )
    assert r.status_code == 422
    error_of(r)


async def test_the_history_follows_the_log(client: httpx.AsyncClient, chat: ChatCommands) -> None:
    await client.post("/chat/messages", json={"text": "one"})
    package = await chat.next_delivery(ChatMember.CLAUDE)
    assert package is not None
    await chat.confirm_delivery(package)
    await chat.submit_turn(
        BrainTurnOutput(
            member=ChatMember.CLAUDE,
            session="chat-c",
            round=1,
            notes="<progress>working</progress>",
            final_text="two",
        )
    )
    r = await client.get("/chat")
    assert r.status_code == 200
    history = ChatHistory.model_validate(r.json())
    assert [m.text for m in history.messages] == ["one", "two"]
    assert [p.text for p in history.progress] == ["working"]
    assert history.after == 0 and history.last_seq == chat.kernel.state.seq
    later = ChatHistory.model_validate(
        (await client.get(f"/chat?after={history.messages[0].seq}")).json()
    )
    assert [m.text for m in later.messages] == ["two"]
    empty = ChatHistory.model_validate((await client.get(f"/chat?after={history.last_seq}")).json())
    assert empty.messages == () and empty.last_seq == history.last_seq


async def test_the_history_can_be_paged(client: httpx.AsyncClient) -> None:
    for text in ("a", "b", "c"):
        await client.post("/chat/messages", json={"text": text})
    first = ChatHistory.model_validate((await client.get("/chat?limit=2")).json())
    assert [m.text for m in first.messages] == ["a", "b"] and first.more
    rest = ChatHistory.model_validate((await client.get(f"/chat?after={first.last_seq}")).json())
    assert [m.text for m in rest.messages] == ["c"] and not rest.more


@pytest.mark.parametrize("query", ["after=-1", "after=soon", "limit=0", "limit=100000", "limit=x"])
async def test_a_bad_query_is_422(client: httpx.AsyncClient, query: str) -> None:
    r = await client.get(f"/chat?{query}")
    assert r.status_code == 422
    assert error_of(r).code == "invalid_request"


async def test_command_failures_become_api_errors(
    client: httpx.AsyncClient, chat: ChatCommands, monkeypatch: pytest.MonkeyPatch
) -> None:
    rejection = commit(
        typed_draft(
            CommandRejected(command="chat.send", code="conflict", reason="busy", hint="retry"),
            actor=USER,
        ),
        1,
    )
    failures: list[Exception] = [
        CommandRejectedError(
            InvalidEventError(RejectCode.CONFLICT, "the chat moved", "retry"), rejection
        ),
        NotFoundError("no such thing", "look again"),
        ChatError("invalid_request", "bad", "fix it"),
    ]
    expected = [(409, "conflict"), (404, "not_found"), (409, "invalid_request")]
    for failure, (status, code) in zip(failures, expected, strict=True):

        async def refuse(_: ChatMessageBody, failure: Exception = failure) -> ChatSent:
            raise failure

        monkeypatch.setattr(chat, "send_user_message", refuse)
        r = await client.post("/chat/messages", json={"text": "x"})
        assert r.status_code == status
        error = error_of(r)
        assert error.code == code
