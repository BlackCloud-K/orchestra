"""Finding the personal service and the personal MCP proxy (T-092, COOP-18 to 23)."""

import asyncio
import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from orchestra.client import PersonalServiceNotRunningError, connect_personal
from orchestra.mcp.personal import (
    NOT_YET_AVAILABLE,
    PERSONAL_TOOLS_BY_NAME,
    PersonalMcpServer,
)
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    DEFAULT_WAIT_SECONDS,
    MAX_WAIT_SECONDS,
    AskCancelRequest,
    AskGetRequest,
    AskItem,
    AskRequest,
    AskResponse,
    AskStatus,
    ModelDirectoryView,
    ServiceInfo,
    effective_wait,
)

PID = 4242
PORT = 8123
TOKEN = "s" * 32
NOW = datetime(2026, 12, 1, tzinfo=UTC)

Handler = Callable[[httpx.Request], httpx.Response]


def register(state: Path, *, pid: int = PID, token: str = TOKEN) -> None:
    state.mkdir(parents=True, exist_ok=True)
    info = KernelInfo(port=PORT, pid=pid, project=str(state), started_at=NOW)
    (state / "kernel.json").write_text(info.model_dump_json(), encoding="utf-8")
    (state / "token").write_text(token, encoding="utf-8")


class FakeService:
    """The HTTP side of a personal service; records every request it gets."""

    def __init__(self, state: Path, *, capabilities: tuple[str, ...] = ("models", "stop")) -> None:
        self.state = state
        self.pid = PID
        self.capabilities = capabilities
        self.requests: list[httpx.Request] = []
        self.ask_handler: Handler | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == "/api/v1/health":
            return httpx.Response(200, json={"ok": True, "seq": 0})
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            return httpx.Response(401, json=_error("unauthorized"))
        if path == "/api/v1/service":
            info = ServiceInfo(
                pid=self.pid,
                state_dir=str(self.state),
                version="test",
                capabilities=self.capabilities,
            )
            return httpx.Response(200, content=info.model_dump_json())
        if path == "/api/v1/models":
            view = ModelDirectoryView(generated_at=NOW)
            return httpx.Response(200, content=view.model_dump_json())
        if path.startswith("/api/v1/asks") and self.ask_handler is not None:
            return self.ask_handler(request)
        return httpx.Response(404, json=_error("not_in_personal_kernel"))

    def paths(self) -> list[tuple[str, str]]:
        return [(r.method, r.url.path) for r in self.requests]


def _error(code: str) -> dict[str, str]:
    return {"code": code, "reason": f"reason {code}", "hint": f"hint {code}"}


def always_alive(_pid: int) -> bool:
    return True


def never_alive(_pid: int) -> bool:
    return False


def connect(state: Path, service: FakeService | None = None, **kw: Any) -> Any:
    transport = httpx.MockTransport(service) if service is not None else None
    kw.setdefault("pid_alive", always_alive)
    return connect_personal(state_dir=state, transport=transport, **kw)


def proxy(
    state: Path,
    service: FakeService,
    *,
    env: dict[str, str] | None = None,
    harness: Vendor = Vendor.CODEX,
) -> PersonalMcpServer:
    transport = httpx.MockTransport(service)

    def connector(vendor: Vendor, session_id: str | None) -> Any:
        return connect_personal(
            state_dir=state,
            vendor=vendor,
            session_id=session_id,
            transport=transport,
            pid_alive=always_alive,
        )

    return PersonalMcpServer(harness, env=env or {}, connector=connector, new_key=lambda: "key-1")


def call(server: PersonalMcpServer, name: str, args: dict[str, Any]) -> tuple[bool, str]:
    result = server.call_tool({"name": name, "arguments": args})
    return bool(result.get("isError")), result["content"][0]["text"]


# ---------------------------------------------------------------------------- discovery


def test_no_registration_says_how_to_start(tmp_path: Path) -> None:
    with pytest.raises(PersonalServiceNotRunningError) as caught:
        connect(tmp_path / "state")
    assert not caught.value.stale
    assert "orchestra service start" in caught.value.hint
    assert "orchestra serve --personal" in caught.value.hint


def test_a_dead_process_is_a_stale_registration_never_contacted(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state)
    with pytest.raises(PersonalServiceNotRunningError) as caught:
        connect(state, service, pid_alive=never_alive)
    assert caught.value.stale
    assert service.requests == []


def test_another_process_on_the_port_is_not_the_service(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state)
    service.pid = PID + 1
    with pytest.raises(PersonalServiceNotRunningError) as caught:
        connect(state, service)
    assert caught.value.stale
    assert "登记已忽略" in caught.value.reason


def test_a_service_of_another_state_dir_is_not_ours(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    with pytest.raises(PersonalServiceNotRunningError):
        connect(state, FakeService(tmp_path / "elsewhere"))


def test_a_closed_port_is_stale(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(PersonalServiceNotRunningError) as caught:
        connect_personal(
            state_dir=state, transport=httpx.MockTransport(refuse), pid_alive=always_alive
        )
    assert caught.value.stale


def test_a_registration_without_a_token_is_ignored(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state, token="")
    with pytest.raises(PersonalServiceNotRunningError) as caught:
        connect(state, FakeService(state))
    assert caught.value.stale


def test_a_broken_registration_is_ignored(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "kernel.json").write_text("{", encoding="utf-8")
    with pytest.raises(PersonalServiceNotRunningError) as caught:
        connect(state)
    assert caught.value.stale


def test_a_verified_service_connects(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    conn = connect(state, FakeService(state))
    try:
        assert conn.info.pid == PID
        assert conn.registration.port == PORT
    finally:
        conn.client.close()


# ---------------------------------------------------------------------------- contracts


def test_wait_defaults_clamps_and_zero() -> None:
    assert DEFAULT_WAIT_SECONDS == 50
    assert MAX_WAIT_SECONDS == 55
    assert effective_wait(None) == 50
    assert effective_wait(54) == 54
    assert effective_wait(120) == 55
    assert effective_wait(0) == 0
    assert effective_wait(-3) == 0
    assert effective_wait(None, host_deadline=30) == 25
    assert AskRequest(target=Vendor.CODEX, prompt="x").wait_seconds == 50
    assert AskGetRequest(id="Q-1").wait_seconds == 50


def test_contract_fields_are_locked() -> None:
    assert set(AskRequest.model_fields) == {
        "target",
        "targets",
        "prompt",
        "model",
        "effort",
        "cwd",
        "request_key",
        "wait_seconds",
        "continue_from",
    }
    assert set(AskGetRequest.model_fields) == {"id", "ids", "until", "wait_seconds"}
    assert set(AskCancelRequest.model_fields) == {"id"}
    assert set(AskResponse.model_fields) == {"request_key", "items", "wait_seconds", "hint"}
    assert set(AskItem.model_fields) == {
        "id",
        "target",
        "status",
        "model",
        "effort",
        "answer",
        "path",
        "denied_actions",
        "reason",
        "hint",
        "receipt",
    }
    assert {s.value for s in AskStatus} == {
        "queued",
        "running",
        "succeeded",
        "partial",
        "failed",
        "cancelled",
        "interrupted",
    }


def test_ask_request_rules() -> None:
    assert AskRequest.model_validate({"target": "gemini", "prompt": "x"}).target is Vendor.AGY
    assert AskRequest.model_validate(
        {"targets": ["claude", "gemini"], "prompt": "x"}
    ).vendors() == (Vendor.CLAUDE, Vendor.AGY)
    for bad in (
        {"prompt": "x"},
        {"target": "codex", "targets": ["claude"], "prompt": "x"},
        {"targets": ["agy", "gemini"], "prompt": "x"},
        {"targets": ["claude", "codex"], "prompt": "x", "model": "opus"},
        {"targets": ["claude", "codex", "agy"], "prompt": "x"},
        {"target": "codex", "prompt": "x", "mode": "review"},
        {"target": "codex", "prompt": ""},
    ):
        with pytest.raises(ValueError, match=r"."):
            AskRequest.model_validate(bad)


def test_tool_list_and_descriptions() -> None:
    assert list(PERSONAL_TOOLS_BY_NAME) == ["ask_models", "ask", "ask_get", "ask_cancel"]
    ask = PERSONAL_TOOLS_BY_NAME["ask"]
    wait = ask.input_schema["properties"]["wait_seconds"]
    assert wait["default"] == 50
    assert "55" in wait["description"]
    assert "mode" not in ask.input_schema["properties"]
    assert ask.input_schema["additionalProperties"] is False
    assert "wait_seconds=0" in ask.description
    assert "ask_get" in ask.description
    assert "request_key" in ask.description
    get_wait = PERSONAL_TOOLS_BY_NAME["ask_get"].input_schema["properties"]["wait_seconds"]
    assert get_wait["default"] == 50
    for tool in PERSONAL_TOOLS_BY_NAME.values():
        text = (tool.description + json.dumps(tool.input_schema)).lower()
        assert "card" not in text
        assert "button" not in text
        assert "``" not in text


# ---------------------------------------------------------------------------- the proxy


def test_tools_list_over_json_rpc(tmp_path: Path) -> None:
    server = proxy(tmp_path / "state", FakeService(tmp_path / "state"))
    init = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert init is not None
    assert init["result"]["serverInfo"]["name"] == "orchestra"
    listed = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed is not None
    names = [t["name"] for t in listed["result"]["tools"]]
    assert names == ["ask_models", "ask", "ask_get", "ask_cancel"]


def test_tools_list_teaches_the_short_and_the_long_way_to_delegate(tmp_path: Path) -> None:
    """T-181: wait here for a short task (it blocks the turn); for a long one submit with
    wait_seconds=0 and let the console hand the result back, without polling. The proxy cannot
    tell a console member from another host, so the sentence is host-neutral."""
    server = proxy(tmp_path / "state", FakeService(tmp_path / "state"))
    listed = server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert listed is not None
    tools = {t["name"]: t["description"] for t in listed["result"]["tools"]}
    assert "wait_seconds=0" in tools["ask"] and "Orchestra Console" in tools["ask"]
    assert "do not poll ask_get" in tools["ask"]
    assert "blocks your turn" in tools["ask_get"] and "Orchestra Console" in tools["ask_get"]
    assert len(tools["ask_get"]) < 600


def test_service_down_returns_the_start_command(tmp_path: Path) -> None:
    server = PersonalMcpServer(Vendor.CLAUDE, state_dir=tmp_path / "state", env={})
    for tool, args in (
        ("ask_models", {}),
        ("ask", {"target": "codex", "prompt": "hi"}),
        ("ask_get", {"id": "Q-1"}),
    ):
        failed, text = call(server, tool, args)
        assert failed
        assert "orchestra service start" in text
    assert not (tmp_path / "state").exists()  # nothing was started or written


def test_ask_models_reads_the_directory_only(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state)
    failed, text = call(proxy(state, service), "ask_models", {"vendor": "gemini", "detail": True})
    assert not failed
    assert json.loads(text)["generated_at"]
    assert all(method == "GET" for method, _ in service.paths())
    models = [r for r in service.requests if r.url.path == "/api/v1/models"]
    assert models[0].url.params["vendor"] == "agy"


def test_ask_models_rejects_unknown_arguments(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    failed, text = call(proxy(state, FakeService(state)), "ask_models", {"model": "x"})
    assert failed
    assert "model" in text


def test_ask_is_not_yet_available_without_the_capability(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state)
    server = proxy(state, service)
    for tool, args in (
        ("ask", {"target": "codex", "prompt": "hi"}),
        ("ask_get", {"id": "Q-1"}),
        ("ask_cancel", {"id": "Q-1"}),
    ):
        failed, text = call(server, tool, args)
        assert failed
        assert text == NOT_YET_AVAILABLE
    assert all(not p.startswith("/api/v1/asks") for _, p in service.paths())


def test_a_missing_route_is_not_yet_available(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state, capabilities=("models", "ask"))
    failed, text = call(proxy(state, service), "ask", {"target": "codex", "prompt": "hi"})
    assert failed
    assert text == NOT_YET_AVAILABLE


def _answer(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    item = AskItem(id="Q-7", target=Vendor.CODEX, status=AskStatus.RUNNING)
    resp = AskResponse(
        request_key=body["request_key"], items=(item,), wait_seconds=body["wait_seconds"]
    )
    return httpx.Response(200, content=resp.model_dump_json())


@pytest.mark.parametrize(("asked", "used"), [(None, 50), (0, 0), (30, 30), (600, 55)])
def test_ask_clamps_the_wait_and_reports_it(tmp_path: Path, asked: int | None, used: int) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state, capabilities=("models", "ask"))
    service.ask_handler = _answer
    args: dict[str, Any] = {"target": "gemini", "prompt": "review this"}
    if asked is not None:
        args["wait_seconds"] = asked
    failed, text = call(proxy(state, service), "ask", args)
    assert not failed, text
    sent = json.loads(next(r for r in service.requests if r.method == "POST").content)
    assert sent["wait_seconds"] == used
    assert sent["target"] == "agy"
    assert sent["request_key"] == "key-1"
    assert json.loads(text)["wait_seconds"] == used


def test_ask_retries_once_with_the_same_key(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state, capabilities=("models", "ask"))
    attempts: list[str] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        attempts.append(json.loads(request.content)["request_key"])
        if len(attempts) == 1:
            raise httpx.ConnectError("dropped", request=request)
        return _answer(request)

    service.ask_handler = flaky
    failed, _text = call(
        proxy(state, service, harness=Vendor.CLAUDE, env={"CLAUDE_CODE_SESSION_ID": "sess-1"}),
        "ask",
        {"target": "codex", "prompt": "x", "request_key": "mine"},
    )
    assert not failed
    assert attempts == ["mine", "mine"]


def test_a_generated_key_is_made_once_and_reused_in_the_retry(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state, capabilities=("models", "ask"))
    attempts: list[dict[str, Any]] = []
    made: list[str] = []

    def flaky(request: httpx.Request) -> httpx.Response:
        attempts.append(json.loads(request.content))
        if len(attempts) == 1:
            raise httpx.ReadTimeout("lost answer", request=request)
        return _answer(request)

    def new_key() -> str:
        made.append(f"gen-{len(made)}")
        return made[-1]

    service.ask_handler = flaky
    transport = httpx.MockTransport(service)

    def connector(vendor: Vendor, session_id: str | None) -> Any:
        return connect_personal(
            state_dir=state,
            vendor=vendor,
            session_id=session_id,
            transport=transport,
            pid_alive=always_alive,
        )

    server = PersonalMcpServer(
        Vendor.CLAUDE,
        env={"CLAUDE_CODE_SESSION_ID": "sess-1"},
        connector=connector,
        new_key=new_key,
        cwd=lambda: str(tmp_path),
    )
    failed, _text = call(server, "ask", {"target": "codex", "prompt": "x"})
    assert not failed
    assert made == ["gen-0"]
    assert [a["request_key"] for a in attempts] == ["gen-0", "gen-0"]
    assert {a["cwd"] for a in attempts} == {str(tmp_path)}


def test_the_proxy_says_its_directory_and_a_continuation_keeps_the_earlier_one(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state, capabilities=("models", "ask"))
    service.ask_handler = _answer
    transport = httpx.MockTransport(service)

    def connector(vendor: Vendor, session_id: str | None) -> Any:
        return connect_personal(
            state_dir=state,
            vendor=vendor,
            session_id=session_id,
            transport=transport,
            pid_alive=always_alive,
        )

    here = str(tmp_path / "project")
    server = PersonalMcpServer(
        Vendor.CLAUDE, env={}, connector=connector, new_key=lambda: "k", cwd=lambda: here
    )
    calls = [
        {"target": "codex", "prompt": "x"},
        {"continue_from": "Q-7", "prompt": "go on"},
        {"target": "codex", "prompt": "x", "host_cwd": "C:/"},  # never from the model
    ]
    results = [call(server, "ask", args) for args in calls]
    bodies = [json.loads(r.content) for r in service.requests if r.method == "POST"]
    assert [failed for failed, _ in results] == [False, False, True]
    fresh, continued = bodies
    assert (fresh["cwd"], fresh["host_cwd"]) == (here, here)
    assert continued["continue_from"] == "Q-7"
    assert continued["cwd"] is None  # the service keeps the earlier request's directory
    assert continued["host_cwd"] == here
    assert continued["target"] is None


def test_ask_get_and_cancel_reach_the_service(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state, capabilities=("models", "ask"))
    item = AskItem(id="Q-7", target=Vendor.CODEX, status=AskStatus.CANCELLED)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(":cancel"):
            return httpx.Response(
                200, json={"item": item.model_dump(mode="json"), "cancelled": True}
            )
        body = json.loads(request.content)
        assert body["wait_seconds"] == 55
        return httpx.Response(
            200,
            json={
                "items": [item.model_dump(mode="json")],
                "until": "any",
                "done": True,
                "wait_seconds": 55,
            },
        )

    service.ask_handler = handler
    server = proxy(state, service)
    assert not call(server, "ask_get", {"id": "Q-7", "wait_seconds": 999})[0]
    assert not call(server, "ask_cancel", {"id": "Q-7"})[0]
    assert ("POST", "/api/v1/asks/Q-7:cancel") in service.paths()


def test_invalid_arguments_are_explained(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    server = proxy(state, FakeService(state, capabilities=("ask",)))
    failed, text = call(server, "ask", {"target": "codex", "targets": ["agy"], "prompt": "x"})
    assert failed
    assert "exactly one" in text
    failed, text = call(server, "nope", {})
    assert failed
    assert "Unknown tool" in text


def test_a_delegate_may_not_ask_but_may_read(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state, capabilities=("models", "ask"))
    server = proxy(state, service, env={"ORCHESTRA_DELEGATED": "1"})
    failed, text = call(server, "ask", {"target": "codex", "prompt": "x"})
    assert failed
    assert "ORCHESTRA_DELEGATED" in text
    assert service.requests == []
    assert not call(server, "ask_models", {})[0]
    _failed, get_text = call(server, "ask_get", {"id": "Q-1"})
    assert "ORCHESTRA_DELEGATED" not in get_text
    _failed, cancel_text = call(server, "ask_cancel", {"id": "Q-1"})
    assert "ORCHESTRA_DELEGATED" not in cancel_text


def test_the_session_reaches_the_service(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state)
    service = FakeService(state)
    server = proxy(state, service, env={"CLAUDE_CODE_SESSION_ID": "sess-1"}, harness=Vendor.CLAUDE)
    assert not call(server, "ask_models", {})[0]
    models = next(r for r in service.requests if r.url.path == "/api/v1/models")
    assert models.headers.get("x-orchestra-vendor") == "claude"
    assert models.headers.get("x-orchestra-session") == "sess-1"


async def test_anonymous_mcp_drop_does_not_retry_and_accepts_only_once(tmp_path: Path) -> None:
    from orchestra.drivers.fake import FakeDriver, Reply  # noqa: PLC0415
    from orchestra.kernel.api import create_app  # noqa: PLC0415
    from orchestra.kernel.clock import ManualClock  # noqa: PLC0415
    from orchestra.kernel.config import load_configs  # noqa: PLC0415
    from orchestra.kernel.core import Kernel  # noqa: PLC0415
    from orchestra.kernel.effects.personal_asks import AskService  # noqa: PLC0415
    from orchestra.schemas.config import ConcurrencyConfig  # noqa: PLC0415

    from support import write_default_configs  # noqa: PLC0415

    state = tmp_path / "state"
    write_default_configs(tmp_path / "cfg")
    register(state, pid=os.getpid())
    loop = asyncio.get_running_loop()
    drivers = {Vendor.CODEX: FakeDriver((Reply("a"), Reply("b"), Reply("c")), vendor=Vendor.CODEX)}
    async with Kernel.open(state, clock=ManualClock(NOW)) as kernel:
        asks = AskService(
            kernel,
            drivers,
            state_dir=state,
            clock=ManualClock(NOW),
            concurrency=ConcurrencyConfig(codex=2, claude=1, agy=1, total=4),
            env={"ORCHESTRA_DELEGATED": "1"},
            default_cwd=tmp_path,
            cancel_grace=2.0,
        )
        kernel.subscribe(asks.on_event)
        runner = asyncio.create_task(asks.run())
        app = create_app(
            kernel, TOKEN, PORT, configs=load_configs(tmp_path / "cfg"), personal=True, asks=asks
        )
        asgi = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        drop_next_ask = True

        async def _send(request: httpx.Request) -> httpx.Response:
            async with httpx.AsyncClient(transport=asgi, base_url=f"http://127.0.0.1:{PORT}") as c:
                return await c.request(
                    request.method,
                    str(request.url),
                    headers=dict(request.headers),
                    content=request.content,
                )

        def dispatch_via_asgi(request: httpx.Request) -> httpx.Response:
            nonlocal drop_next_ask
            resp = asyncio.run_coroutine_threadsafe(_send(request), loop).result(timeout=10)
            if request.method == "POST" and request.url.path == "/api/v1/asks" and drop_next_ask:
                drop_next_ask = False
                raise httpx.ReadTimeout("lost response", request=request)
            return httpx.Response(resp.status_code, headers=resp.headers, content=resp.content)

        transport = httpx.MockTransport(dispatch_via_asgi)

        def make_server(harness: Vendor, env: dict[str, str]) -> PersonalMcpServer:
            return PersonalMcpServer(
                harness,
                env=env,
                cwd=lambda: str(tmp_path),
                connector=lambda vendor, sid: connect_personal(
                    state_dir=state,
                    vendor=vendor,
                    session_id=sid,
                    transport=transport,
                    pid_alive=always_alive,
                ),
            )

        try:
            anon = make_server(Vendor.CODEX, {})
            failed, text = await asyncio.to_thread(
                call, anon, "ask", {"target": "codex", "prompt": "one", "wait_seconds": 0}
            )
            assert failed
            assert "orchestra ask list" in text and "Console" in text
            assert list(kernel.state.asks) == ["Q-001"]

            failed2, text2 = await asyncio.to_thread(
                call, anon, "ask", {"target": "codex", "prompt": "two", "wait_seconds": 0}
            )
            assert not failed2
            assert AskResponse.model_validate_json(text2).items[0].id == "Q-002"

            drop_next_ask = True
            known = make_server(Vendor.CLAUDE, {"CLAUDE_CODE_SESSION_ID": "sess-verified"})
            failed3, text3 = await asyncio.to_thread(
                call, known, "ask", {"target": "codex", "prompt": "three", "wait_seconds": 0}
            )
            assert not failed3
            assert AskResponse.model_validate_json(text3).items[0].id == "Q-003"
            assert list(kernel.state.asks) == ["Q-001", "Q-002", "Q-003"]
        finally:
            runner.cancel()
            with pytest.raises(asyncio.CancelledError):
                await runner
