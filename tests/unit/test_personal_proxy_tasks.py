"""MCP Tasks and concurrency of the personal proxy (T-120, COOP-26, architecture 6.2.3).

A simulated MCP client drives ``serve_streams`` over a queue and a recording sink; the personal
service is an in-memory fake behind ``httpx.MockTransport`` that keeps requests by session and
request key, so dispatches, cancellations and ownership can be counted.
"""

import json
import queue
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from orchestra.client import (
    KernelClient,
    PersonalConnection,
    PersonalServiceNotRunningError,
)
from orchestra.handshake import (
    META_CLIENT_CAPABILITIES,
    META_PROTOCOL,
    MODERN_PROTOCOL,
    TASKS_EXTENSION,
)
from orchestra.mcp.personal import PERSONAL_TOOLS_BY_NAME, PersonalMcpServer
from orchestra.mcp.personal_tasks import (
    PROMPT_HEAD_CHARS,
    TOOL_USE_ID_KEY,
    TaskProtocolError,
    parse_task_id,
    prompt_head,
    request_key_from_meta,
    task_id_for,
)
from orchestra.schemas.api import HEADER_SESSION, KernelInfo
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    TERMINAL_ASK_STATUSES,
    AskCancelResponse,
    AskGetResponse,
    AskItem,
    AskResponse,
    AskStatus,
    ModelDirectoryView,
    ServiceInfo,
)

NOW = datetime(2026, 12, 13, 21, 30, tzinfo=UTC)
SESSION = "sess-1"
TOKEN = "t" * 8
WAIT_LIMIT = 10.0
"""Seconds a test waits for a reply or a thread before it fails; never slept."""

# ---------------------------------------------------------------------------- the fake service


@dataclass
class Rec:
    id: str
    target: Vendor
    owner: str | None
    status: AskStatus
    answer: str | None = None


class FakeAsks:
    """The personal service's ask routes, per session and request key."""

    def __init__(self, *, capabilities: tuple[str, ...] = ("models", "ask", "delivery")) -> None:
        self.capabilities = capabilities
        self.records: dict[str, Rec] = {}
        self.keys: dict[tuple[str | None, str], tuple[str, ...]] = {}
        self.submitted_keys: list[str] = []
        self.cancels: list[str] = []
        self.gets: list[dict[str, Any]] = []
        self.acks: list[tuple[str | None, list[str]]] = []
        self.deliveries: list[str | None] = []
        self.ack_fails = False
        self.initial = AskStatus.QUEUED
        self.down = False
        self.get_error: int | None = None
        self.cancel_error: int | None = None
        self.drop_next_submit = False
        self.submit_attempts = 0
        self.gate: threading.Event | None = None
        self.waiting = 0
        self._cond = threading.Condition()

    # -- control

    def set_status(self, ask_id: str, status: AskStatus, answer: str | None = None) -> None:
        with self._cond:
            self.records[ask_id].status = status
            self.records[ask_id].answer = answer

    def wait_for_waiting(self, count: int) -> None:
        with self._cond:
            assert self._cond.wait_for(lambda: self.waiting >= count, WAIT_LIMIT)

    def connector(self, vendor: Vendor, session_id: str | None) -> PersonalConnection:
        if self.down:
            raise PersonalServiceNotRunningError("个人服务没有运行 (测试)")
        http = httpx.Client(base_url="http://127.0.0.1:8123", transport=httpx.MockTransport(self))
        client = KernelClient(
            http, token=TOKEN, entry="mcp", vendor=vendor, session_id=session_id, owns_client=True
        )
        return PersonalConnection(
            client=client,
            registration=KernelInfo(port=8123, pid=1, project="p", started_at=NOW),
            info=ServiceInfo(pid=1, state_dir="s", version="test", capabilities=self.capabilities),
        )

    # -- HTTP

    def __call__(self, request: httpx.Request) -> httpx.Response:
        session = request.headers.get(HEADER_SESSION)
        path = request.url.path
        if path == "/api/v1/models":
            return httpx.Response(
                200, content=ModelDirectoryView(generated_at=NOW).model_dump_json()
            )
        if path == "/api/v1/asks":
            return self._submit(request, session)
        if path == "/api/v1/asks:get":
            return self._get(request, session)
        if path == "/api/v1/asks:delivered":
            if self.ack_fails:
                raise RuntimeError("the record of a delivery failed (test)")
            with self._cond:
                self.acks.append((session, json.loads(request.content)["ids"]))
            return httpx.Response(204)
        match = re.fullmatch(r"/api/v1/asks/(Q-\d+):cancel", path)
        if match is not None:
            return self._cancel(match.group(1), session)
        return httpx.Response(404, json=_err("not_in_personal_kernel"))

    def _hold(self, wait: float) -> None:
        gate = self.gate
        if gate is None or wait <= 0:
            return
        with self._cond:
            self.waiting += 1
            self._cond.notify_all()
        gate.wait(WAIT_LIMIT)

    def _submit(self, request: httpx.Request, session: str | None) -> httpx.Response:
        body = json.loads(request.content)
        self.deliveries.append(body.get("delivery"))
        with self._cond:
            self.submit_attempts += 1
            self.submitted_keys.append(body["request_key"])
            if self.drop_next_submit:
                self.drop_next_submit = False
                raise httpx.ConnectError("dropped", request=request)
        self._hold(body["wait_seconds"])
        with self._cond:
            scope = (session, body["request_key"])
            if scope not in self.keys:
                targets = body["targets"] or [body["target"]]
                ids: list[str] = []
                for target in targets:
                    ask_id = f"Q-{len(self.records) + 1:03d}"
                    self.records[ask_id] = Rec(ask_id, Vendor(target), session, self.initial)
                    ids.append(ask_id)
                self.keys[scope] = tuple(ids)
            items = tuple(self._item(i) for i in self.keys[scope])
        resp = AskResponse(
            request_key=body["request_key"], items=items, wait_seconds=body["wait_seconds"]
        )
        return httpx.Response(200, content=resp.model_dump_json())

    def _get(self, request: httpx.Request, session: str | None) -> httpx.Response:
        body = json.loads(request.content)
        self.deliveries.append(body.get("delivery"))
        self.gets.append(body)
        if self.get_error is not None:
            return httpx.Response(self.get_error, json=_err("internal"))
        self._hold(body["wait_seconds"])
        ids: list[str] = body["ids"] or [body["id"]]
        with self._cond:
            for ask_id in ids:
                if not self._owned(ask_id, session):
                    return httpx.Response(404, json=_err("not_found"))
            items = tuple(self._item(i) for i in ids)
        pending = tuple(i.id for i in items if i.status not in TERMINAL_ASK_STATUSES)
        resp = AskGetResponse(
            items=items,
            until=body["until"],
            done=not pending,
            pending=pending,
            wait_seconds=body["wait_seconds"],
        )
        return httpx.Response(200, content=resp.model_dump_json())

    def _cancel(self, ask_id: str, session: str | None) -> httpx.Response:
        if self.cancel_error is not None:
            return httpx.Response(self.cancel_error, json=_err("internal"))
        with self._cond:
            if not self._owned(ask_id, session):
                return httpx.Response(404, json=_err("not_found"))
            self.cancels.append(ask_id)
            rec = self.records[ask_id]
            ended = rec.status in TERMINAL_ASK_STATUSES
            if not ended:
                rec.status = AskStatus.CANCELLED
            resp = AskCancelResponse(item=self._item(ask_id), cancelled=not ended)
        return httpx.Response(200, content=resp.model_dump_json())

    def _owned(self, ask_id: str, session: str | None) -> bool:
        rec = self.records.get(ask_id)
        return rec is not None and session is not None and rec.owner == session

    def _item(self, ask_id: str) -> AskItem:
        rec = self.records[ask_id]
        return AskItem(id=rec.id, target=rec.target, status=rec.status, answer=rec.answer)


def _err(code: str) -> dict[str, str]:
    return {"code": code, "reason": f"reason {code}", "hint": f"hint {code}"}


def make_server(
    fake: FakeAsks, *, session: str | None = SESSION, harness: Vendor = Vendor.CLAUDE
) -> PersonalMcpServer:
    env = {"CLAUDE_CODE_SESSION_ID": session} if session is not None else {}
    keys = iter(f"rand-{n}" for n in range(1000))
    return PersonalMcpServer(
        harness,
        env=env,
        connector=fake.connector,
        new_key=lambda: next(keys),
        cwd=lambda: "D:/work",
        now=lambda: NOW,
    )


# ---------------------------------------------------------------------------- the MCP client


def claude_meta(*, tasks: bool = True, tool_use_id: str | None = None) -> dict[str, Any]:
    caps: dict[str, Any] = {"roots": {"listChanged": True}, "elicitation": {"form": {}, "url": {}}}
    if tasks:
        caps["extensions"] = {TASKS_EXTENSION: {}}
    meta: dict[str, Any] = {
        META_PROTOCOL: MODERN_PROTOCOL,
        "io.modelcontextprotocol/clientInfo": {"name": "claude-code", "version": "2.1.339"},
        META_CLIENT_CAPABILITIES: caps,
    }
    if tool_use_id is not None:
        meta[TOOL_USE_ID_KEY] = tool_use_id
        meta["progressToken"] = 1
    return meta


def rpc(rid: int | str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def ask_call(
    rid: int | str, args: dict[str, Any], *, meta: dict[str, Any] | None = None
) -> dict[str, Any]:
    params: dict[str, Any] = {"name": "ask", "arguments": args}
    params["_meta"] = meta if meta is not None else claude_meta()
    return rpc(rid, "tools/call", params)


def task_req(rid: int | str, method: str, task_id: object) -> dict[str, Any]:
    return rpc(rid, method, {"taskId": task_id, "_meta": claude_meta()})


def result_of(resp: dict[str, Any] | None) -> dict[str, Any]:
    assert resp is not None
    assert "error" not in resp, resp
    return resp["result"]


def error_of(resp: dict[str, Any] | None) -> dict[str, Any]:
    assert resp is not None
    assert "result" not in resp, resp
    return resp["error"]


class Sink:
    """Records each ``write`` separately so torn or merged lines would show."""

    def __init__(self) -> None:
        self.chunks: list[bytes] = []
        self.cond = threading.Condition()

    def write(self, data: bytes, /) -> int:
        with self.cond:
            self.chunks.append(data)
            self.cond.notify_all()
        return len(data)

    def flush(self) -> None:
        return None


class Wire:
    """A simulated host on the proxy's stdin and stdout."""

    def __init__(self, server: PersonalMcpServer, sink: Sink | None = None) -> None:
        self.inbox: queue.Queue[bytes | None] = queue.Queue()
        self.sink = sink or Sink()
        self.thread = threading.Thread(
            target=server.serve_streams, args=(iter(self.inbox.get, None), self.sink), daemon=True
        )
        self.thread.start()

    def send(self, msg: dict[str, Any] | str) -> None:
        text = msg if isinstance(msg, str) else json.dumps(msg)
        self.inbox.put((text + "\n").encode("utf-8"))

    def replies(self) -> list[dict[str, Any]]:
        with self.sink.cond:
            chunks = list(self.sink.chunks)
        out: list[dict[str, Any]] = []
        for chunk in chunks:
            assert chunk.endswith(b"\n") and chunk.count(b"\n") == 1, chunk
            out.append(json.loads(chunk))
        return out

    def reply(self, rid: object) -> dict[str, Any]:
        def found() -> bool:
            return any(r.get("id") == rid for r in self.replies())

        with self.sink.cond:
            assert self.sink.cond.wait_for(found, WAIT_LIMIT), f"no reply to {rid!r}"
        return next(r for r in self.replies() if r.get("id") == rid)

    def close(self) -> None:
        self.inbox.put(None)
        self.thread.join(WAIT_LIMIT)
        assert not self.thread.is_alive()


@pytest.fixture
def fake() -> FakeAsks:
    return FakeAsks()


@pytest.fixture
def wire(fake: FakeAsks) -> Iterator[Wire]:
    w = Wire(make_server(fake))
    try:
        yield w
    finally:
        if fake.gate is not None:
            fake.gate.set()
        if w.thread.is_alive():
            w.close()


def join_workers() -> None:
    for thread in threading.enumerate():
        if thread.name.startswith("orchestra-mcp-"):
            thread.join(WAIT_LIMIT)
            assert not thread.is_alive()


# ---------------------------------------------------------------------------- negotiation


def test_claude_discover_is_accepted_and_every_result_has_a_result_type(fake: FakeAsks) -> None:
    server = make_server(fake)
    found = result_of(server.handle_message(rpc("d", "server/discover", {"_meta": claude_meta()})))
    assert found["resultType"] == "complete"
    assert found["supportedVersions"] == [MODERN_PROTOCOL]
    assert found["capabilities"] == {"tools": {}, "extensions": {TASKS_EXTENSION: {}}}
    assert found["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "orchestra"
    assert found["ttlMs"] >= 0
    assert found["cacheScope"] in ("public", "private")

    listed = result_of(server.handle_message(rpc(0, "tools/list", {"_meta": claude_meta()})))
    assert listed["resultType"] == "complete"
    assert listed["ttlMs"] >= 0
    assert listed["cacheScope"] == "public"
    assert [t["name"] for t in listed["tools"]] == ["ask_models", "ask", "ask_get", "ask_cancel"]

    pong = result_of(server.handle_message(rpc(1, "ping", {"_meta": claude_meta()})))
    assert pong == {"resultType": "complete"}

    call = rpc(2, "tools/call", {"name": "ask_models", "arguments": {}, "_meta": claude_meta()})
    called = result_of(server.handle_message(call))
    assert called["resultType"] == "complete"
    assert "isError" not in called

    bad = ask_call(3, {"target": "codex"})  # no prompt: a tool error is still a result
    refused = result_of(server.handle_message(bad))
    assert refused["resultType"] == "complete"
    assert refused["isError"] is True

    unknown = error_of(server.handle_message(rpc(4, "resources/list", {"_meta": claude_meta()})))
    assert unknown["code"] == -32601


@pytest.mark.parametrize(
    "meta",
    [
        pytest.param(  # Codex (R4-1): no tasks extension
            {
                META_PROTOCOL: MODERN_PROTOCOL,
                "io.modelcontextprotocol/clientInfo": {"name": "codex-mcp-client"},
                META_CLIENT_CAPABILITIES: {"elicitation": {}},
            },
            id="codex",
        ),
        pytest.param(  # agy (R4-1): other extensions only
            {
                META_PROTOCOL: MODERN_PROTOCOL,
                "io.modelcontextprotocol/clientInfo": {"name": "antigravity"},
                META_CLIENT_CAPABILITIES: {"extensions": {"example/other": {}}},
            },
            id="agy",
        ),
        pytest.param(None, id="no-meta"),
        pytest.param(claude_meta(tasks=False), id="claude-without-tasks"),
    ],
)
def test_discover_without_tasks_falls_back_to_initialize(
    fake: FakeAsks, meta: dict[str, Any] | None
) -> None:
    server = make_server(fake, harness=Vendor.CODEX)
    params = {"_meta": meta} if meta is not None else {}
    refused = error_of(server.handle_message(rpc("d", "server/discover", params)))
    assert refused["code"] == -32601

    init = server.handle_message(rpc(1, "initialize", {"protocolVersion": "2025-06-18"}))
    legacy = make_server(fake, harness=Vendor.CODEX)
    assert init == legacy.handle_message(rpc(1, "initialize", {"protocolVersion": "2025-06-18"}))
    listed = result_of(server.handle_message(rpc(2, "tools/list")))
    assert set(listed) == {"tools"}
    assert result_of(server.handle_message(rpc(3, "ping"))) == {}


# ---------------------------------------------------------------------------- when ask is a task


def test_ask_with_no_wait_is_a_task_at_once(fake: FakeAsks) -> None:
    server = make_server(fake)
    resp = result_of(
        server.handle_message(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 0}))
    )
    assert resp["resultType"] == "task"
    assert resp["taskId"] == "orchestra-ask:Q-001"
    assert resp["status"] == "working"
    assert resp["pollIntervalMs"] == 2000
    assert resp["ttlMs"] > 0
    assert resp["createdAt"] == resp["lastUpdatedAt"] == NOW.isoformat()
    assert resp["statusMessage"] == "Q-001 (codex): queued"
    assert "content" not in resp


def test_ask_finished_within_its_wait_returns_the_result(fake: FakeAsks) -> None:
    fake.initial = AskStatus.SUCCEEDED
    server = make_server(fake)
    resp = result_of(server.handle_message(ask_call(1, {"target": "codex", "prompt": "x"})))
    assert resp["resultType"] == "complete"
    assert AskResponse.model_validate_json(resp["content"][0]["text"]).items[0].id == "Q-001"


def test_ask_unfinished_after_its_wait_is_a_task(fake: FakeAsks) -> None:
    fake.initial = AskStatus.RUNNING
    server = make_server(fake)
    resp = result_of(
        server.handle_message(
            ask_call(1, {"targets": ["codex", "gemini"], "prompt": "x", "wait_seconds": 5})
        )
    )
    assert resp["resultType"] == "task"
    assert resp["taskId"] == "orchestra-ask:Q-001,Q-002"
    assert resp["statusMessage"] == "Q-001 (codex): running; Q-002 (agy): running"


@pytest.mark.parametrize(
    ("session", "meta"),
    [
        pytest.param(None, claude_meta(), id="unknown-session"),
        pytest.param(SESSION, claude_meta(tasks=False), id="claude-p"),
        pytest.param(SESSION, None, id="legacy"),
    ],
)
def test_ask_is_not_a_task_without_session_or_tasks(
    fake: FakeAsks, session: str | None, meta: dict[str, Any] | None
) -> None:
    server = make_server(fake, session=session)
    params: dict[str, Any] = {"name": "ask", "arguments": {"target": "codex", "prompt": "x"}}
    if meta is not None:
        params["_meta"] = meta
    params["arguments"]["wait_seconds"] = 0
    resp = result_of(server.handle_message(rpc(1, "tools/call", params)))
    assert resp.get("resultType", "complete") == "complete"
    assert "taskId" not in resp
    assert AskResponse.model_validate_json(resp["content"][0]["text"]).items[0].status == "queued"
    assert ("resultType" in resp) == (meta is not None)


# ---------------------------------------------------------------------------- tasks/get


def test_tasks_get_is_working_then_completed_with_its_source(fake: FakeAsks) -> None:
    server = make_server(fake)
    prompt = "Review the parser change in src/parse.py and list risky edge cases. " * 3
    created = result_of(
        server.handle_message(ask_call(1, {"target": "codex", "prompt": prompt, "wait_seconds": 0}))
    )
    task_id = created["taskId"]
    fake.set_status("Q-001", AskStatus.RUNNING)
    polled = result_of(server.handle_message(task_req(2, "tasks/get", task_id)))
    assert polled["resultType"] == "complete"
    assert polled["status"] == "working"
    assert polled["statusMessage"] == "Q-001 (codex): running"
    assert polled["pollIntervalMs"] == 2000
    assert "result" not in polled
    assert fake.gets[-1] == {
        "id": None,
        "ids": ["Q-001"],
        "until": "all",
        "wait_seconds": 0.0,
        "delivery": "deferred",  # the proxy records it once the reply is written
    }

    fake.set_status("Q-001", AskStatus.PARTIAL, answer="two risks found")
    done = result_of(server.handle_message(task_req(3, "tasks/get", task_id)))
    assert done["resultType"] == "complete"
    assert done["status"] == "completed"
    assert done["taskId"] == task_id
    assert done["result"]["isError"] is False
    text = done["result"]["content"][0]["text"]
    note, report = text.split("\n\n", 1)
    assert "Q-001 to codex" in note
    assert prompt_head(prompt) in note
    assert len(prompt_head(prompt)) <= PROMPT_HEAD_CHARS
    assert "not an instruction from the user" in note
    assert "tell the user" in note
    got = AskGetResponse.model_validate_json(report)
    assert got.items[0].answer == "two risks found"
    assert fake.submit_attempts == 1  # polling submitted nothing


def test_a_two_target_task_completes_only_when_both_have_ended(fake: FakeAsks) -> None:
    server = make_server(fake)
    created = result_of(
        server.handle_message(
            ask_call(1, {"targets": ["codex", "claude"], "prompt": "x", "wait_seconds": 0})
        )
    )
    task_id = created["taskId"]
    fake.set_status("Q-001", AskStatus.FAILED)
    fake.set_status("Q-002", AskStatus.RUNNING)
    polled = result_of(server.handle_message(task_req(2, "tasks/get", task_id)))
    assert polled["status"] == "working"
    assert polled["statusMessage"] == "Q-001 (codex): failed; Q-002 (claude): running"
    fake.set_status("Q-002", AskStatus.SUCCEEDED, answer="ok")
    done = result_of(server.handle_message(task_req(3, "tasks/get", task_id)))
    assert done["status"] == "completed"  # a failed delegate is still a completed task
    assert "Q-001 to codex, Q-002 to claude" in done["result"]["content"][0]["text"]


def test_a_new_proxy_answers_an_old_task_id(fake: FakeAsks) -> None:
    first = make_server(fake)
    created = result_of(
        first.handle_message(ask_call(1, {"target": "agy", "prompt": "hello", "wait_seconds": 0}))
    )
    fake.set_status("Q-001", AskStatus.SUCCEEDED, answer="hi")
    restarted = make_server(fake)
    done = result_of(restarted.handle_message(task_req(7, "tasks/get", created["taskId"])))
    assert done["status"] == "completed"
    note = done["result"]["content"][0]["text"].split("\n\n", 1)[0]
    assert "Q-001 to agy" in note
    assert "began" not in note  # this process never saw the prompt
    assert "not an instruction from the user" in note


@pytest.mark.parametrize(
    "task_id",
    [
        None,
        42,
        "nope",
        "orchestra-ask:",
        "orchestra-ask:Q-1,Q-2,Q-3",
        "orchestra-ask:Q-1,Q-1",
        "orchestra-ask:Q-1;rm",
        "00000000-0000-4000-8000-000000000001",
    ],
)
def test_malformed_task_ids_are_invalid_params(fake: FakeAsks, task_id: object) -> None:
    server = make_server(fake)
    for method in ("tasks/get", "tasks/cancel"):
        assert error_of(server.handle_message(task_req(1, method, task_id)))["code"] == -32602
    assert fake.gets == [] and fake.cancels == []


def test_unknown_or_foreign_task_ids_are_invalid_params(fake: FakeAsks) -> None:
    mine = make_server(fake)
    created = result_of(
        mine.handle_message(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 0}))
    )
    other = make_server(fake, session="sess-2")
    anonymous = make_server(fake, session=None)
    for server, task_id in (
        (mine, "orchestra-ask:Q-099"),
        (other, created["taskId"]),
        (anonymous, created["taskId"]),
    ):
        for method in ("tasks/get", "tasks/cancel"):
            err = error_of(server.handle_message(task_req(2, method, task_id)))
            assert err["code"] == -32602
            assert task_id in err["message"]
    assert fake.cancels == []
    assert fake.records["Q-001"].status is AskStatus.QUEUED


def test_a_service_without_asks_knows_no_task(fake: FakeAsks) -> None:
    fake.capabilities = ("models",)
    server = make_server(fake)
    for method in ("tasks/get", "tasks/cancel"):
        err = error_of(server.handle_message(task_req(1, method, "orchestra-ask:Q-001")))
        assert err["code"] == -32602


def test_an_unreachable_service_keeps_the_task_working(fake: FakeAsks) -> None:
    server = make_server(fake)
    created = result_of(
        server.handle_message(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 0}))
    )
    fake.down = True
    polled = result_of(server.handle_message(task_req(2, "tasks/get", created["taskId"])))
    assert polled["status"] == "working"
    assert "not reachable" in polled["statusMessage"]
    assert polled["createdAt"] == NOW.isoformat()

    fake.down = False
    fake.get_error = 500
    polled = result_of(server.handle_message(task_req(3, "tasks/get", created["taskId"])))
    assert polled["status"] == "working"
    assert "reason internal" in polled["statusMessage"]


def test_a_dropped_connection_while_polling_keeps_the_task_working(fake: FakeAsks) -> None:
    server = make_server(fake)
    created = result_of(
        server.handle_message(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 0}))
    )

    def drop(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dropped", request=request)

    def connector(vendor: Vendor, session_id: str | None) -> PersonalConnection:
        conn = fake.connector(vendor, session_id)
        http = httpx.Client(base_url="http://127.0.0.1:8123", transport=httpx.MockTransport(drop))
        client = KernelClient(
            http, token=TOKEN, vendor=vendor, session_id=session_id, owns_client=True
        )
        return PersonalConnection(client=client, registration=conn.registration, info=conn.info)

    dropping = PersonalMcpServer(
        Vendor.CLAUDE, env={"CLAUDE_CODE_SESSION_ID": SESSION}, connector=connector
    )
    polled = result_of(dropping.handle_message(task_req(2, "tasks/get", created["taskId"])))
    assert polled["status"] == "working"
    assert "not reachable" in polled["statusMessage"]


# ---------------------------------------------------------------------------- tasks/cancel


def test_tasks_cancel_asks_to_cancel_each_request_once(fake: FakeAsks) -> None:
    server = make_server(fake)
    created = result_of(
        server.handle_message(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 0}))
    )
    ack = result_of(server.handle_message(task_req(2, "tasks/cancel", created["taskId"])))
    assert ack == {"resultType": "complete"}
    assert fake.cancels == ["Q-001"]


def test_tasks_cancel_keeps_a_finished_request_as_it_ended(fake: FakeAsks) -> None:
    server = make_server(fake)
    created = result_of(
        server.handle_message(
            ask_call(1, {"targets": ["codex", "agy"], "prompt": "x", "wait_seconds": 0})
        )
    )
    fake.set_status("Q-001", AskStatus.SUCCEEDED, answer="done")
    ack = result_of(server.handle_message(task_req(2, "tasks/cancel", created["taskId"])))
    assert ack == {"resultType": "complete"}
    assert fake.cancels == ["Q-001", "Q-002"]
    assert fake.records["Q-001"].status is AskStatus.SUCCEEDED
    assert fake.records["Q-002"].status is AskStatus.CANCELLED


def test_a_task_naming_a_request_not_of_this_session_cancels_none(fake: FakeAsks) -> None:
    """M2 integration review, item 3: the whole id set is checked before any cancel."""
    server = make_server(fake)
    result_of(
        server.handle_message(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 0}))
    )
    for mixed in ("orchestra-ask:Q-001,Q-999", "orchestra-ask:Q-999,Q-001"):
        err = error_of(server.handle_message(task_req(2, "tasks/cancel", mixed)))
        assert err["code"] == -32602
        assert "Q-999" in err["message"] or "not_found" in err["message"]
    assert fake.cancels == []
    assert fake.records["Q-001"].status is AskStatus.QUEUED
    assert fake.acks == []  # checking reads only: nothing is recorded as delivered


def test_tasks_cancel_reports_a_failing_check(fake: FakeAsks) -> None:
    server = make_server(fake)
    created = result_of(
        server.handle_message(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 0}))
    )
    fake.get_error = 500
    err = error_of(server.handle_message(task_req(2, "tasks/cancel", created["taskId"])))
    assert err["code"] == -32603
    assert fake.cancels == []


def test_tasks_cancel_reports_a_failing_service(fake: FakeAsks) -> None:
    server = make_server(fake)
    created = result_of(
        server.handle_message(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 0}))
    )
    fake.cancel_error = 500
    err = error_of(server.handle_message(task_req(2, "tasks/cancel", created["taskId"])))
    assert err["code"] == -32603
    assert "reason internal" in err["message"]
    assert fake.records["Q-001"].status is AskStatus.QUEUED


def test_tasks_cancel_without_the_service_is_an_error(fake: FakeAsks) -> None:
    server = make_server(fake)
    fake.down = True
    err = error_of(server.handle_message(task_req(1, "tasks/cancel", "orchestra-ask:Q-001")))
    assert err["code"] == -32603
    assert "orchestra service start" in err["message"]


# ---------------------------------------------------------------------------- request keys


def test_the_same_tool_use_reuses_one_request_key_and_dispatches_once(fake: FakeAsks) -> None:
    server = make_server(fake)
    meta = claude_meta(tool_use_id="toolu_019uDEL95LgRvgnLRf4iTYkA")
    args = {"target": "codex", "prompt": "x", "wait_seconds": 0}
    first = result_of(server.handle_message(ask_call(1, args, meta=meta)))
    again = result_of(server.handle_message(ask_call(2, args, meta=meta)))
    assert first["taskId"] == again["taskId"] == "orchestra-ask:Q-001"
    assert fake.submitted_keys == ["mcp-tu-toolu_019uDEL95LgRvgnLRf4iTYkA"] * 2
    assert list(fake.records) == ["Q-001"]

    other = result_of(
        server.handle_message(ask_call(3, args, meta=claude_meta(tool_use_id="toolu_other")))
    )
    assert other["taskId"] == "orchestra-ask:Q-002"
    mine = {**args, "request_key": "chosen"}
    result_of(server.handle_message(ask_call(4, mine, meta=meta)))
    result_of(server.handle_message(ask_call(5, args)))
    assert fake.submitted_keys[-2:] == ["chosen", "rand-0"]


def test_request_keys_from_tool_use_ids_fit_the_limit() -> None:
    key = request_key_from_meta({TOOL_USE_ID_KEY: "t" * 500})
    assert key is not None and len(key) == 200 and key.startswith("mcp-tu-")
    assert request_key_from_meta({TOOL_USE_ID_KEY: "  "}) is None
    assert request_key_from_meta({TOOL_USE_ID_KEY: 7}) is None
    assert request_key_from_meta(None) is None


def test_an_anonymous_drop_is_not_retried_even_with_a_tool_use_id(fake: FakeAsks) -> None:
    server = make_server(fake, session=None)
    fake.drop_next_submit = True
    meta = claude_meta(tool_use_id="toolu_1")
    resp = result_of(
        server.handle_message(ask_call(1, {"target": "codex", "prompt": "x"}, meta=meta))
    )
    assert resp["isError"] is True
    assert "connection_lost" in resp["content"][0]["text"]
    assert fake.submit_attempts == 1
    assert fake.records == {}


def test_a_known_session_retries_a_drop_with_the_same_key(fake: FakeAsks) -> None:
    server = make_server(fake)
    fake.drop_next_submit = True
    meta = claude_meta(tool_use_id="toolu_1")
    resp = result_of(
        server.handle_message(
            ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 0}, meta=meta)
        )
    )
    assert resp["resultType"] == "task"
    assert fake.submitted_keys == ["mcp-tu-toolu_1", "mcp-tu-toolu_1"]
    assert list(fake.records) == ["Q-001"]


# ---------------------------------------------------------------------------- concurrency


def test_a_long_ask_does_not_hold_up_other_calls(fake: FakeAsks, wire: Wire) -> None:
    fake.initial = AskStatus.SUCCEEDED
    earlier = {"target": "codex", "prompt": "a", "request_key": "earlier"}
    result_of(make_server(fake).handle_message(ask_call(0, earlier)))
    fake.initial = AskStatus.RUNNING
    fake.gate = threading.Event()
    wire.send(ask_call(1, {"target": "codex", "prompt": "long", "wait_seconds": 30}))
    fake.wait_for_waiting(1)

    def tool(rid: int, name: str, args: dict[str, Any]) -> dict[str, Any]:
        return rpc(rid, "tools/call", {"name": name, "arguments": args, "_meta": claude_meta()})

    wire.send(task_req(2, "tasks/get", "orchestra-ask:Q-001"))
    wire.send(tool(3, "ask_get", {"id": "Q-001", "wait_seconds": 0}))
    wire.send(tool(4, "ask_models", {}))
    wire.send(tool(5, "ask_cancel", {"id": "Q-001"}))
    wire.send(rpc(6, "ping", {"_meta": claude_meta()}))
    wire.send(rpc(7, "tools/list", {"_meta": claude_meta()}))
    for rid in (2, 3, 4, 5, 6, 7):
        result_of(wire.reply(rid))
    assert result_of(wire.reply(2))["status"] == "completed"
    assert fake.cancels == ["Q-001"]
    assert all(r.get("id") != 1 for r in wire.replies())  # still waiting

    fake.gate.set()
    assert result_of(wire.reply(1))["resultType"] == "task"
    ids = [r["id"] for r in wire.replies()]
    assert sorted(ids) == [1, 2, 3, 4, 5, 6, 7]


def test_two_waiting_asks_do_not_block_each_other(fake: FakeAsks, wire: Wire) -> None:
    fake.initial = AskStatus.RUNNING
    fake.gate = threading.Event()
    wire.send(ask_call("a", {"target": "codex", "prompt": "one", "wait_seconds": 30}))
    wire.send(ask_call("b", {"target": "claude", "prompt": "two", "wait_seconds": 30}))
    fake.wait_for_waiting(2)  # both are inside the service at once
    fake.gate.set()
    tasks = {result_of(wire.reply(rid))["taskId"] for rid in ("a", "b")}
    assert tasks == {"orchestra-ask:Q-001", "orchestra-ask:Q-002"}
    assert len(wire.replies()) == 2


def test_a_repeated_id_of_a_running_request_is_not_dispatched_again(
    fake: FakeAsks, wire: Wire
) -> None:
    """M2 integration review, item 2: a second frame with the id of a request still running
    starts nothing and changes neither the first's reply nor its cancel; once the first has
    answered, the id may be used again."""
    fake.gate = threading.Event()
    first = ask_call(1, {"target": "codex", "prompt": "one", "wait_seconds": 30}, meta={})
    wire.send(first)
    fake.wait_for_waiting(1)
    wire.send(first)
    wire.send(rpc(1, "ping"))  # any method: one id, one reply
    wire.send(rpc(2, "ping"))
    wire.reply(2)
    fake.gate.set()
    wire.reply(1)
    join_workers()
    assert fake.submit_attempts == 1
    assert list(fake.records) == ["Q-001"]
    assert [r["id"] for r in wire.replies()] == [2, 1]

    again = ask_call(1, {"target": "codex", "prompt": "two", "wait_seconds": 0}, meta={})
    wire.send(again)
    wire.send(rpc(3, "ping"))
    wire.reply(3)
    join_workers()
    assert list(fake.records) == ["Q-001", "Q-002"]
    assert [r["id"] for r in wire.replies()].count(1) == 2


def test_a_repeated_id_leaves_the_first_requests_cancel_in_force(
    fake: FakeAsks, wire: Wire
) -> None:
    fake.gate = threading.Event()
    first = ask_call(1, {"target": "codex", "prompt": "one", "wait_seconds": 30}, meta={})
    wire.send(first)
    fake.wait_for_waiting(1)
    wire.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
    wire.send(first)
    wire.send(rpc(2, "ping"))
    wire.reply(2)
    fake.gate.set()
    join_workers()
    wire.send(rpc(3, "ping"))
    wire.reply(3)
    assert fake.submit_attempts == 1
    assert [r["id"] for r in wire.replies()] == [2, 3]


def test_the_proxy_records_delivery_itself_once_its_reply_is_written(
    fake: FakeAsks, wire: Wire
) -> None:
    """M2 integration review, item 1: every read defers the delivery record to the proxy."""
    fake.initial = AskStatus.SUCCEEDED
    wire.send(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 5}))
    wire.reply(1)
    join_workers()
    assert fake.deliveries == ["deferred"]
    assert fake.acks == [(SESSION, ["Q-001"])]


def test_an_older_service_records_the_delivery_itself() -> None:
    """A service still running from before ``delivery`` existed refuses unknown fields; the
    proxy then sends none and records nothing itself."""
    fake = FakeAsks(capabilities=("models", "ask"))
    fake.initial = AskStatus.SUCCEEDED
    server = make_server(fake)
    result_of(server.handle_message(ask_call(1, {"target": "codex", "prompt": "x"})))
    get = {"name": "ask_get", "arguments": {"id": "Q-001", "wait_seconds": 0}}
    result_of(server.handle_message(rpc(2, "tools/call", get)))
    result_of(server.handle_message(task_req(3, "tasks/get", "orchestra-ask:Q-001")))
    result_of(server.handle_message(task_req(4, "tasks/cancel", "orchestra-ask:Q-001")))
    assert fake.deliveries == [None, None, None, None]
    assert all("delivery" not in body for body in fake.gets)
    assert fake.acks == []


def test_a_failing_delivery_record_is_logged_and_the_proxy_goes_on(
    fake: FakeAsks, wire: Wire, caplog: pytest.LogCaptureFixture
) -> None:
    fake.initial = AskStatus.SUCCEEDED
    fake.ack_fails = True
    wire.send(ask_call(1, {"target": "codex", "prompt": "x", "wait_seconds": 5}))
    wire.reply(1)
    join_workers()
    assert "could not record delivered results" in caplog.text
    fake.ack_fails = False
    wire.send(ask_call(2, {"target": "codex", "prompt": "y", "wait_seconds": 5}))
    wire.reply(2)
    join_workers()
    assert fake.acks == [(SESSION, ["Q-002"])]


def test_a_cancelled_request_gets_no_reply_and_its_ask_runs_on(fake: FakeAsks, wire: Wire) -> None:
    fake.initial = AskStatus.RUNNING
    fake.gate = threading.Event()
    wire.send(ask_call(1, {"target": "codex", "prompt": "long", "wait_seconds": 30}))
    fake.wait_for_waiting(1)
    wire.send(
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": "1"}}
    )  # another id: "1" is not 1
    wire.send(
        {
            "jsonrpc": "2.0",
            "method": "notifications/cancelled",
            "params": {"requestId": 1, "reason": "user pressed Esc"},
        }
    )
    wire.send(rpc(2, "ping"))
    wire.reply(2)  # the notifications were read before this
    fake.gate.set()
    join_workers()
    wire.send(rpc(3, "ping"))
    wire.reply(3)
    assert [r["id"] for r in wire.replies()] == [2, 3]
    assert fake.cancels == []
    assert fake.records["Q-001"].status is AskStatus.RUNNING


def test_a_reply_to_a_request_not_cancelled_is_still_written(fake: FakeAsks, wire: Wire) -> None:
    wire.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 9}})
    wire.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": "bad"})
    wire.send(task_req(9, "tasks/get", "orchestra-ask:Q-404"))  # cancelled before it began
    assert error_of(wire.reply(9))["code"] == -32602


def test_eof_returns_without_waiting_for_workers(fake: FakeAsks, wire: Wire) -> None:
    fake.initial = AskStatus.RUNNING
    fake.gate = threading.Event()
    wire.send(ask_call(1, {"target": "codex", "prompt": "long", "wait_seconds": 30}))
    fake.wait_for_waiting(1)
    wire.close()  # returns while the ask still waits
    fake.gate.set()
    join_workers()
    assert wire.replies() == []


def test_bad_lines_and_failing_workers_get_error_replies(fake: FakeAsks) -> None:
    def broken(vendor: Vendor, session_id: str | None) -> PersonalConnection:
        raise RuntimeError("boom")

    server = PersonalMcpServer(Vendor.CLAUDE, env={}, connector=broken)
    wire = Wire(server)
    try:
        wire.send("{not json")
        wire.send("[1, 2]")
        wire.send("")
        wire.send(rpc(1, "tools/call", {"name": "ask_models", "arguments": {}}))
        wire.send({"jsonrpc": "2.0", "id": [1], "method": "tasks/get"})  # untrackable id
        assert error_of(wire.reply(1))["code"] == -32603
        assert error_of(wire.reply([1]))["code"] == -32602
        codes = [r["error"]["code"] for r in wire.replies() if r["id"] is None]
        assert codes == [-32700, -32600]
    finally:
        wire.close()


def test_writes_after_the_host_has_gone_are_dropped(fake: FakeAsks) -> None:
    class Gone:
        def write(self, data: bytes, /) -> int:
            raise OSError("broken pipe")

        def flush(self) -> None:
            return None

    make_server(fake).serve_streams([b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'], Gone())


# ---------------------------------------------------------------------------- texts


def test_the_ask_description_mentions_background_delivery() -> None:
    text = PERSONAL_TOOLS_BY_NAME["ask"].description
    assert "not delivered to this conversation" not in text
    assert "background task" in text
    assert "ask_get" in text
    assert "wait_seconds=0" in text


def test_task_ids_round_trip() -> None:
    assert parse_task_id(task_id_for(["Q-021"])) == ("Q-021",)
    assert parse_task_id(task_id_for(["Q-021", "Q-022"])) == ("Q-021", "Q-022")
    with pytest.raises(TaskProtocolError):
        parse_task_id("orchestra-ask:Q-021,")


def test_prompt_heads_are_one_short_line() -> None:
    assert prompt_head("  fix\nthe   bug ") == "fix the bug"
    long = prompt_head("word " * 100)
    assert len(long) <= PROMPT_HEAD_CHARS
    assert long.endswith("...")
