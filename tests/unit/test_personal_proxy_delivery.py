"""What the personal proxy records as delivered (COOP-26; M2 integration review, item 1).

A result counts as delivered to an MCP session only once the reply that holds it was written
to the host: a reply the host cancelled, one that comes after EOF or cannot be written, and a
``working`` poll that hides a finished answer deliver nothing, so the session's turn-end notice
still hands those results over. The proxy runs on its stdio wire against the real personal
service (fake drivers) through an ASGI bridge.
"""

import asyncio
import contextlib
import threading
from collections.abc import AsyncGenerator, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from test_personal_proxy_tasks import (
    WAIT_LIMIT,
    Sink,
    Wire,
    ask_call,
    join_workers,
    rpc,
    task_req,
)

from ask_support import ServedAsks, mcp_headers, served_asks
from orchestra.client import KernelClient, PersonalConnection
from orchestra.drivers.base import Driver
from orchestra.drivers.fake import FakeDriver, Hang, Reply
from orchestra.mcp.personal import PersonalMcpServer
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import ServiceInfo

from support import poll_until

SESSION = "S"
HEADERS = mcp_headers(SESSION, "claude")
NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)


def _bridge(served: ServedAsks, loop: asyncio.AbstractEventLoop) -> Callable[..., Any]:
    """A connector whose client reaches ``served`` on ``loop`` with the proxy's own headers."""

    def handle(request: httpx.Request) -> httpx.Response:
        headers = {
            k: v
            for k, v in request.headers.items()
            if k.lower().startswith("x-orchestra-") or k.lower() == "content-type"
        }

        async def send() -> httpx.Response:
            return await served.client.request(
                request.method, request.url.path, headers=headers, content=request.content
            )

        resp = asyncio.run_coroutine_threadsafe(send(), loop).result(WAIT_LIMIT)
        return httpx.Response(resp.status_code, content=resp.content)

    def connect(vendor: Vendor, session_id: str | None) -> PersonalConnection:
        http = httpx.Client(base_url="http://127.0.0.1:8123", transport=httpx.MockTransport(handle))
        client = KernelClient(
            http, token="t" * 8, entry="mcp", vendor=vendor, session_id=session_id, owns_client=True
        )
        return PersonalConnection(
            client=client,
            registration=KernelInfo(port=8123, pid=1, project="p", started_at=NOW),
            info=ServiceInfo(
                pid=1, state_dir="s", version="test", capabilities=("models", "ask", "delivery")
            ),
        )

    return connect


@contextlib.asynccontextmanager
async def proxied(
    tmp_path: Path, drivers: Mapping[Vendor, Driver], *, sink: Sink | None = None
) -> AsyncGenerator[tuple[ServedAsks, Wire]]:
    """The service with its proxy for Claude Code session ``S`` on a simulated host."""
    async with served_asks(tmp_path, drivers) as served:
        proxy = PersonalMcpServer(
            Vendor.CLAUDE,
            env={"CLAUDE_CODE_SESSION_ID": SESSION},
            cwd=lambda: str(served.work),
            connector=_bridge(served, asyncio.get_running_loop()),
        )
        wire = Wire(proxy, sink)
        try:
            yield served, wire
        finally:
            if wire.thread.is_alive():
                await asyncio.to_thread(wire.close)
            await asyncio.to_thread(join_workers)


async def _started(driver: FakeDriver) -> None:
    await poll_until(lambda: any(c.method == "events" for c in driver.calls), limit=5)


def _cancel(rid: object) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": rid}}


async def _reply(wire: Wire, rid: object) -> dict[str, Any]:
    return await asyncio.to_thread(wire.reply, rid)


async def _cancelled_mid_wait(wire: Wire, rid: object) -> None:
    """Cancel ``rid`` and make sure the proxy read the cancel before anything else happens."""
    wire.send(_cancel(rid))
    wire.send(rpc("sync", "ping"))
    await _reply(wire, "sync")


async def test_an_answer_written_to_the_host_is_delivered_once(tmp_path: Path) -> None:
    driver = FakeDriver([Reply("ready")], vendor=Vendor.CODEX)
    async with proxied(tmp_path, {Vendor.CODEX: driver}) as (s, wire):
        wire.send(ask_call(1, {"target": "codex", "prompt": "go", "wait_seconds": 30}))
        assert "ready" in str(await _reply(wire, 1))
        await asyncio.to_thread(join_workers)
        assert s.deliveries() == [("delivered", ("Q-001",))]
        assert (await s.claim("turn_end", HEADERS)).ids == ()


async def test_a_cancelled_wait_delivers_nothing_and_the_turn_end_hands_it_over(
    tmp_path: Path,
) -> None:
    driver = FakeDriver([Hang()], vendor=Vendor.CODEX)
    async with proxied(tmp_path, {Vendor.CODEX: driver}) as (s, wire):
        wire.send(ask_call(1, {"target": "codex", "prompt": "go", "wait_seconds": 30}))
        await _started(driver)
        await _cancelled_mid_wait(wire, 1)
        assert await driver.complete(Reply("ready")) == 1
        await s.finished(["Q-001"])
        await asyncio.to_thread(join_workers)
        assert [r["id"] for r in wire.replies()] == ["sync"]
        assert s.deliveries() == []
        assert (await s.claim("turn_end", HEADERS)).ids == ("Q-001",)


async def test_a_cancelled_ask_get_delivers_nothing(tmp_path: Path) -> None:
    driver = FakeDriver([Hang()], vendor=Vendor.CODEX)
    async with proxied(tmp_path, {Vendor.CODEX: driver}) as (s, wire):
        wire.send(ask_call(1, {"target": "codex", "prompt": "go", "wait_seconds": 0}))
        assert (await _reply(wire, 1))["result"]["resultType"] == "task"
        await _started(driver)
        get = {"name": "ask_get", "arguments": {"id": "Q-001", "wait_seconds": 30}}
        wire.send(rpc(2, "tools/call", get))
        await poll_until(lambda: _waiting_threads() == 1, limit=5)
        await _cancelled_mid_wait(wire, 2)
        assert await driver.complete(Reply("ready")) == 1
        await s.finished(["Q-001"])
        await asyncio.to_thread(join_workers)
        assert s.deliveries() == []
        assert (await s.claim("turn_end", HEADERS)).ids == ("Q-001",)


def _waiting_threads() -> int:
    return sum(1 for t in threading.enumerate() if t.name.startswith("orchestra-mcp-"))


async def test_a_reply_after_eof_delivers_nothing(tmp_path: Path) -> None:
    driver = FakeDriver([Hang()], vendor=Vendor.CODEX)
    async with proxied(tmp_path, {Vendor.CODEX: driver}) as (s, wire):
        wire.send(ask_call(1, {"target": "codex", "prompt": "go", "wait_seconds": 30}))
        await _started(driver)
        await asyncio.to_thread(wire.close)  # the host went away
        assert await driver.complete(Reply("ready")) == 1
        await s.finished(["Q-001"])
        await asyncio.to_thread(join_workers)
        assert wire.replies() == []
        assert s.deliveries() == []


class BrokenSink(Sink):
    """A host whose stdout pipe is gone."""

    def write(self, data: bytes, /) -> int:
        raise BrokenPipeError("the host closed its end")


async def test_a_reply_that_cannot_be_written_delivers_nothing(tmp_path: Path) -> None:
    driver = FakeDriver([Reply("ready")], vendor=Vendor.CODEX)
    async with proxied(tmp_path, {Vendor.CODEX: driver}, sink=BrokenSink()) as (s, wire):
        wire.send(ask_call(1, {"target": "codex", "prompt": "go", "wait_seconds": 30}))
        await poll_until(lambda: "Q-001" in s.kernel.state.asks, limit=5)
        await s.finished(["Q-001"])
        await poll_until(lambda: _waiting_threads() == 0, limit=5)
        assert s.deliveries() == []


async def test_a_working_poll_delivers_no_hidden_answer(tmp_path: Path) -> None:
    first = FakeDriver([Hang()], vendor=Vendor.CODEX)
    second = FakeDriver([Hang()], vendor=Vendor.AGY)
    async with proxied(tmp_path, {Vendor.CODEX: first, Vendor.AGY: second}) as (s, wire):
        args = {"targets": ["codex", "agy"], "prompt": "go", "wait_seconds": 0}
        wire.send(ask_call(1, args))
        task = (await _reply(wire, 1))["result"]["taskId"]
        await _started(first)
        await _started(second)
        assert await first.complete(Reply("first answer")) == 1
        await s.finished(["Q-001"])

        wire.send(task_req(2, "tasks/get", task))
        working = (await _reply(wire, 2))["result"]
        assert working["status"] == "working"
        assert "first answer" not in str(working)
        await asyncio.to_thread(join_workers)
        assert s.deliveries() == []

        assert await second.complete(Reply("second answer")) == 1
        await s.finished(["Q-002"])
        wire.send(task_req(3, "tasks/get", task))
        done = (await _reply(wire, 3))["result"]
        assert done["status"] == "completed"
        assert "first answer" in str(done) and "second answer" in str(done)
        await asyncio.to_thread(join_workers)
        assert s.deliveries() == [("delivered", ("Q-001", "Q-002"))]
        assert (await s.claim("turn_end", HEADERS)).ids == ()


async def test_another_session_is_never_handed_this_ones_results(tmp_path: Path) -> None:
    driver = FakeDriver([Hang()], vendor=Vendor.CODEX)
    async with proxied(tmp_path, {Vendor.CODEX: driver}) as (s, wire):
        wire.send(ask_call(1, {"target": "codex", "prompt": "go", "wait_seconds": 30}))
        await _started(driver)
        await _cancelled_mid_wait(wire, 1)
        assert await driver.complete(Reply("ready")) == 1
        await s.finished(["Q-001"])
        await asyncio.to_thread(join_workers)
        other = mcp_headers("other", "claude")
        assert (await s.claim("turn_end", other)).ids == ()
        assert (await s.claim("working", HEADERS)).ids == ("Q-001",)
        assert (await s.claim("turn_end", HEADERS)).ids == ()
