"""A session that already holds the command seat does not claim it again (T-045, part 2).

Why brains claimed every turn: the seat token lived only in the memory of the ``orchestra mcp``
process of the session. Whenever that process was replaced (kernel restart, the harness process
restarted and resumed the session, a seat moved to a new session) the log still said "this
session holds the seat" but the proxy had no token, so the next command was refused and the
model spent a turn on ``seat_claim`` (plus the failed call before it). A hosted chat brain's
identity is vouched for by the kernel itself, so it needs no token; a claim by a holder that
proves itself changes nothing and writes nothing.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SEAT_TOKEN,
    HEADER_SESSION,
    HEADER_VENDOR,
    SeatGrant,
)
from orchestra.schemas.events import EventType, KernelActor
from orchestra.schemas.payloads import BrainSessionStarted, ChatMember, typed_draft

from support import TOKEN, mission_spec, task_spec

PORT = 51236
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
M = "M-0001"
NATIVE = "native-sess"
HOSTED = "hosted-sess"


def headers(session: str, *, chat: bool = False, token: str | None = None) -> dict[str, str]:
    found = {HEADER_ENTRY: "mcp", HEADER_VENDOR: "claude", HEADER_SESSION: session}
    if chat:
        found[HEADER_BRAIN_ENTRY] = "chat"
    if token is not None:
        found[HEADER_SEAT_TOKEN] = token
    return found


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


async def open_mission(client: httpx.AsyncClient) -> None:
    body = mission_spec().model_dump(mode="json")
    assert (await client.post("/missions", json=body)).status_code == 201
    r = await client.post(f"/missions/{M}/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201
    assert (await client.post(f"/missions/{M}:activate")).status_code == 200


def claims(kernel: Kernel) -> int:
    return sum(1 for e in kernel.events() if e.type is EventType.SEAT_CLAIMED)


async def claim(client: httpx.AsyncClient, hdrs: dict[str, str]) -> SeatGrant:
    r = await client.post(f"/missions/{M}/seat:claim", headers=hdrs)
    assert r.status_code == 200, r.text
    return SeatGrant.model_validate(r.json())


async def test_a_holder_that_proves_itself_claiming_again_writes_nothing(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await open_mission(client)
    first = await claim(client, headers(NATIVE))
    assert first.token and first.receipt is not None and not first.already_held
    seq = kernel.state.seq
    again = await claim(client, headers(NATIVE, token=first.token))
    assert again.already_held and again.token == "" and again.receipt is None
    assert kernel.state.seq == seq and claims(kernel) == 1
    # the first token still works: nothing was re-issued
    r = await client.post(
        "/tasks",
        json=task_spec("T-0001").model_dump(mode="json"),
        headers=headers(NATIVE, token=first.token),
    )
    assert r.status_code == 201


async def test_a_native_holder_that_lost_its_token_still_gets_a_new_one(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await open_mission(client)
    first = await claim(client, headers(NATIVE))
    again = await claim(client, headers(NATIVE))  # its proxy restarted: no token to show
    assert not again.already_held and again.token and again.token != first.token
    assert claims(kernel) == 2


async def host(kernel: Kernel, session: str) -> None:
    started = BrainSessionStarted(
        member=ChatMember.CLAUDE, session_id=session, model="opus", effort="high"
    )
    await kernel.emit(typed_draft(started, actor=KernelActor()))


async def test_a_hosted_chat_brain_needs_no_token_to_command_or_to_hold_the_seat(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await open_mission(client)
    await host(kernel, HOSTED)
    first = await claim(client, headers(HOSTED, chat=True))
    assert first.token  # one claim is still needed to take the seat
    # its proxy restarted: no token, and nothing is refused
    bare = headers(HOSTED, chat=True)
    r = await client.post("/tasks", json=task_spec("T-0001").model_dump(mode="json"), headers=bare)
    assert r.status_code == 201, r.text
    seq = kernel.state.seq
    again = await claim(client, bare)
    assert again.already_held and kernel.state.seq == seq and claims(kernel) == 1
    rejected = [e for e in kernel.events() if e.type is EventType.COMMAND_REJECTED]
    assert rejected == []


async def test_the_chat_entry_is_only_believed_for_the_session_the_kernel_started(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await open_mission(client)
    await host(kernel, HOSTED)
    await claim(client, headers(HOSTED, chat=True))
    # another session saying "chat" gets nothing: the seat is not its own
    r = await client.post(
        "/tasks",
        json=task_spec("T-0001").model_dump(mode="json"),
        headers=headers("impostor", chat=True),
    )
    assert r.status_code == 409 and r.json()["code"] == "not_authorized"
    # the holder's session id without saying "chat" is a native claim and needs the token
    r = await client.post(
        "/tasks", json=task_spec("T-0001").model_dump(mode="json"), headers=headers(HOSTED)
    )
    assert r.status_code == 409 and r.json()["code"] == "not_authorized"


async def test_a_seat_that_moved_to_a_new_hosted_session_works_without_claiming(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await open_mission(client)
    await host(kernel, HOSTED)
    await claim(client, headers(HOSTED, chat=True))
    await host(kernel, "hosted-2")  # the reducer moves the seat to the new session
    bare: dict[str, Any] = headers("hosted-2", chat=True)
    r = await client.post("/tasks", json=task_spec("T-0001").model_dump(mode="json"), headers=bare)
    assert r.status_code == 201, r.text
    assert claims(kernel) == 1


def test_the_proxy_tells_the_model_it_already_holds_the_seat() -> None:
    import json  # noqa: PLC0415

    from orchestra.client import KernelClient  # noqa: PLC0415
    from orchestra.mcp.server import McpProxyServer  # noqa: PLC0415
    from orchestra.schemas.common import Vendor  # noqa: PLC0415

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/seat:claim"):
            return httpx.Response(200, json={"already_held": True})
        empty: dict[str, Any] = {
            "after": 0,
            "latest_seq": 0,
            "count": 0,
            "urgent": False,
            "lines": [],
        }
        return httpx.Response(200, json=empty)

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    server = McpProxyServer(Vendor.CLAUDE, client=KernelClient(http, token="test-token"), env={})  # noqa: S106
    out = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "seat_claim", "arguments": {"mission_id": "M-0001"}},
        }
    )
    assert out is not None and out["result"].get("isError") is not True
    body = json.loads(out["result"]["content"][0]["text"])
    assert body["already_held"] is True and body["claimed"] is True
    assert "Do not claim again" in body["message"]
