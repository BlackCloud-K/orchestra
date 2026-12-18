"""T-136 (W6): the Console V2 routes of the personal service, over the W2 store, views and
commands with the W3/W7 stand-ins of ``console_support`` (the parts' own rules are their tests'
business; here: access, the switch, error mapping, approvals, uploads, the stream and the page).
"""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from PIL import Image

from console_support import AT, CONSOLE, ConsoleRun, RecordingHost, RefusingBroker
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import LoadedConfigs, load_configs
from orchestra.kernel.console import api as console_api
from orchestra.kernel.console.api import (
    CONSOLE_ROUTES,
    DISABLED_HINT,
    DISABLED_REASON,
    ConsoleService,
    ConsoleStreams,
    register_v2_page,
)
from orchestra.kernel.console.commands import ConsoleCommandService
from orchestra.kernel.console.ports import ApprovalBroker, ConsoleParts
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.core import Kernel
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.api import HEADER_ENTRY
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalKind,
    ApprovalOption,
    ApprovalOutcome,
    ApprovalPrompt,
    ApprovalRef,
    RoundMode,
    StoredConversation,
    StoredMessage,
    StoredProject,
    StreamFrame,
    TurnId,
)
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.payloads import ConsoleConversationSaved, ConsoleProjectSaved

from support import TOKEN, poll_until, write_default_configs

PORT = 51381
BASE = f"http://127.0.0.1:{PORT}/api/v1"
ROOT = f"http://127.0.0.1:{PORT}"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
WRITE = {**AUTH, HEADER_ENTRY: "console"}
MCP = {**AUTH, HEADER_ENTRY: "mcp"}

PROMPT = ApprovalPrompt(
    kind=ApprovalKind.COMMAND,
    title="run tests",
    detail="uv run pytest",
    options=(
        ApprovalOption(id="allow", label="允许", allow=True),
        ApprovalOption(id="deny", label="拒绝", allow=False),
    ),
)


class RunSink:
    """An in-memory event sink over :class:`ConsoleRun` (the parts write through it)."""

    def __init__(self) -> None:
        self.console = ConsoleRun()

    @property
    def state(self) -> KernelState:
        return self.console.state

    async def emit(self, draft: EventDraft) -> Event:
        self.console.run.do_draft(draft)
        return self.console.run.events[-1]


class RecordingBroker:
    """The W7 broker stand-in: answers are recorded; ``missing`` plays a restart (KeyError)."""

    def __init__(self, *, missing: bool = False) -> None:
        self.resolved: list[tuple[str, str]] = []
        self.missing = missing

    async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str:
        del binding
        return prompt.refusal

    async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome:
        if self.missing:
            raise KeyError(approval)
        self.resolved.append((approval, option_id))
        return ApprovalOutcome.ALLOWED if option_id == "allow" else ApprovalOutcome.DENIED

    async def cancel_turn(self, turn: TurnId) -> None:
        del turn


class Stub:
    """The console parts over an in-memory log, with the stand-in host and broker."""

    def __init__(self, tmp_path: Path, broker: ApprovalBroker | None = None) -> None:
        self.sink = RunSink()
        self.chats = tmp_path / "chats"
        self.store = FileConsoleStore(tmp_path / "console")
        self.host = RecordingHost()
        self.recorder = RecordingBroker()
        self.streams = ConsoleStreams()
        clock = ManualClock(AT)
        lock = asyncio.Lock()
        views = ConsoleViews(self.sink, self.store, clock)
        commands = ConsoleCommandService(
            self.sink,
            self.store,
            clock,
            views=views,
            chats_root=tmp_path / "chats",
            host=self.host,
            write_lock=lock,
        )
        parts = ConsoleParts(
            commands=commands,
            queries=views,
            bodies=self.store,
            host=self.host,
            broker=broker if broker is not None else self.recorder,
            resolve_parent=lambda _source: None,
        )
        self.service = ConsoleService(parts=parts, streams=self.streams, state=self.state)

    def state(self) -> KernelState:
        return self.sink.state

    @property
    def run(self) -> ConsoleRun:
        return self.sink.console

    def running_turn(self) -> tuple[str, TurnId]:
        """A conversation with one codex member whose turn is running."""
        c = self.run.conversation()
        self.store.write_conversation(c, StoredConversation(title="t", cwd=str(self.chats / c)))
        m = self.run.member(c, Vendor.CODEX)
        self.run.post(c, [m])
        self.run.bind(m)
        turn = self.run.dispatch(m, 1)
        self.run.start(turn)
        return c, turn


@pytest.fixture
async def kernel(tmp_path: Path) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path / "state", clock=ManualClock(AT)) as k:
        yield k


@pytest.fixture
def configs(tmp_path: Path) -> LoadedConfigs:
    write_default_configs(tmp_path / "cfg")
    return load_configs(tmp_path / "cfg")


@pytest.fixture
def stub(tmp_path: Path) -> Stub:
    return Stub(tmp_path)


Serve = Callable[..., httpx.AsyncClient]


@pytest.fixture
def serve(kernel: Kernel, configs: LoadedConfigs) -> Serve:
    def make(service: ConsoleService | None, *, base: str = BASE) -> httpx.AsyncClient:
        app = create_app(kernel, TOKEN, PORT, configs=configs, personal=True, console=service)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        return httpx.AsyncClient(transport=transport, base_url=base)

    return make


# ---------------------------------------------------------------------------- access and switch


async def test_console_routes_need_the_token(serve: Serve, stub: Stub) -> None:
    async with serve(stub.service) as client:
        response = await client.get("/console/conversations")
    assert response.status_code == 401


async def test_member_mcp_entry_is_refused_on_reads_and_writes(serve: Serve, stub: Stub) -> None:
    async with serve(stub.service) as client:
        read = await client.get("/console/conversations", headers=MCP)
        write = await client.post("/console/conversations", json={}, headers=MCP)
    assert (read.status_code, read.json()["code"]) == (403, "console_only")
    assert (write.status_code, write.json()["code"]) == (403, "console_only")
    assert stub.state().console.conversations == {}


async def test_a_write_needs_the_console_entry(serve: Serve, stub: Stub) -> None:
    async with serve(stub.service) as client:
        plain = await client.post("/console/conversations", json={}, headers=AUTH)
        cli = await client.post(
            "/console/conversations", json={}, headers={**AUTH, HEADER_ENTRY: "cli"}
        )
        listed = await client.get("/console/conversations", headers=AUTH)
    assert plain.status_code == 403
    assert cli.status_code == 403
    assert "console" in plain.json()["hint"]
    assert listed.status_code == 200
    assert listed.json() == []


@pytest.mark.parametrize(("method", "path"), sorted(CONSOLE_ROUTES))
async def test_switched_off_every_route_answers_404_with_the_reason(
    serve: Serve, method: str, path: str
) -> None:
    concrete = (
        path.replace("{conversation}", "C-0001")
        .replace("{member}", "C-0001.m1")
        .replace("{turn}", "C-0001.t1")
        .replace("{approval}", "C-0001.a1")
    )
    async with serve(None) as client:
        response = await client.request(method, concrete, headers=WRITE, json={})
    expected = json.loads(
        (
            Path(__file__).parents[1] / "fixtures" / "console" / "error_console_disabled.json"
        ).read_text(encoding="utf-8")
    )
    assert response.status_code == 404
    assert response.json() == expected
    assert expected["reason"] == DISABLED_REASON
    assert expected["hint"] == DISABLED_HINT


async def test_switched_off_even_the_mcp_entry_reads_the_reason(serve: Serve) -> None:
    async with serve(None) as client:
        response = await client.get("/console/conversations", headers=MCP)
    assert response.status_code == 404
    assert response.json()["reason"] == DISABLED_REASON


async def test_capability_console_only_when_switched_on(serve: Serve, stub: Stub) -> None:
    async with serve(stub.service) as on, serve(None) as off:
        with_console = (await on.get("/service", headers=AUTH)).json()["capabilities"]
        without = (await off.get("/service", headers=AUTH)).json()["capabilities"]
    assert "console" in with_console
    assert "console" not in without


async def test_the_project_service_has_no_console_routes(
    kernel: Kernel, configs: LoadedConfigs
) -> None:
    app = create_app(kernel, TOKEN, PORT, configs=configs)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as client:
        response = await client.get("/console/conversations", headers=AUTH)
    assert response.status_code == 404
    paths = {getattr(route, "path", "") for route in app.routes}
    # The engineering console has routes of its own under /console (prefs); none of V2's.
    assert not {f"/api/v1{path}" for _, path in CONSOLE_ROUTES} & paths
    assert "/v2/app.html" not in paths


# ---------------------------------------------------------------------------- the routes


async def test_conversation_lifecycle_through_the_routes(serve: Serve, stub: Stub) -> None:
    async with serve(stub.service) as client:
        created = await client.post(
            "/console/conversations", json={"title": "设计讨论"}, headers=WRITE
        )
        assert created.status_code == 200, created.text
        c = created.json()["id"]
        member = await client.post(
            f"/console/conversations/{c}/members",
            json={"vendor": "codex", "model": "gpt-x"},
            headers=WRITE,
        )
        assert member.status_code == 200, member.text
        m = member.json()["id"]
        patched = await client.patch(f"/console/members/{m}", json={"name": "审稿"}, headers=WRITE)
        assert patched.status_code == 200, patched.text
        assert patched.json()["name"] == "审稿"
        posted = await client.post(
            f"/console/conversations/{c}/messages",
            json={"client_key": "k-1", "text": "你好", "recipients": [m], "mode": "single"},
            headers=WRITE,
        )
        assert posted.status_code == 200, posted.text
        assert posted.json()["order"] == [m]
        listed = await client.get("/console/conversations", headers=AUTH)
        view = await client.get(f"/console/conversations/{c}", headers=AUTH)
        renamed = await client.patch(
            f"/console/conversations/{c}", json={"title": "新标题"}, headers=WRITE
        )
    assert [s["id"] for s in listed.json()] == [c]
    assert view.status_code == 200
    assert [x["id"] for x in view.json()["members"]] == [m]
    assert renamed.json()["title"] == "新标题"
    await poll_until(lambda: ("deliver", f"{m}@1") in stub.host.calls)


async def test_the_approval_mode_is_set_per_conversation_and_globally(
    serve: Serve, stub: Stub
) -> None:
    async with serve(stub.service) as client:
        c = (await client.post("/console/conversations", json={}, headers=WRITE)).json()["id"]
        first = await client.get("/console/settings", headers=AUTH)
        saved = await client.put(
            "/console/settings", json={"approval_default": "manual"}, headers=WRITE
        )
        own = await client.put(
            f"/console/conversations/{c}/approval", json={"mode": "auto"}, headers=WRITE
        )
        listed = (await client.get("/console/conversations", headers=AUTH)).json()
        follow = await client.put(
            f"/console/conversations/{c}/approval", json={"mode": None}, headers=WRITE
        )
        after = (await client.get(f"/console/conversations/{c}", headers=AUTH)).json()
        refused = await client.put(
            "/console/settings", json={"approval_default": "x"}, headers=WRITE
        )
        unknown = await client.put(
            "/console/conversations/C-0099/approval", json={"mode": "auto"}, headers=WRITE
        )
    assert first.json() == {"approval_default": "auto"}
    assert saved.status_code == 200 and saved.json() == {"approval_default": "manual"}
    assert own.status_code == 204 and follow.status_code == 204
    assert (listed[0]["approval"], listed[0]["approval_effective"]) == ("auto", "auto")
    assert (after["conversation"]["approval"], after["conversation"]["approval_effective"]) == (
        None,
        "manual",
    )
    assert refused.status_code == 422
    assert unknown.status_code == 404


async def test_projects_are_registered_and_listed(serve: Serve, stub: Stub, tmp_path: Path) -> None:
    folder = tmp_path / "proj"
    folder.mkdir()
    async with serve(stub.service) as client:
        saved = await client.post(
            "/console/projects", json={"path": str(folder), "title": "proj"}, headers=WRITE
        )
        listed = await client.get("/console/projects", headers=AUTH)
    assert saved.status_code == 200, saved.text
    assert [p["id"] for p in listed.json()] == [saved.json()["id"]]


async def test_stop_and_resend_answer_without_a_body(serve: Serve, stub: Stub) -> None:
    c, turn = stub.running_turn()
    m = stub.state().console.turns[turn].member
    async with serve(stub.service) as client:
        stopped = await client.post(f"/console/turns/{turn}:stop", headers=WRITE)
        busy = await client.post(f"/console/members/{m}:resend-history", headers=WRITE)
    assert (stopped.status_code, stopped.content) == (202, b"")
    assert ("stop", turn) in stub.host.calls
    # A member in a running turn cannot have its history sent again now.
    assert busy.status_code == 409, busy.text
    assert c in stub.state().console.conversations


async def test_moving_a_busy_conversation_is_a_conflict(
    serve: Serve, stub: Stub, tmp_path: Path
) -> None:
    folder = tmp_path / "proj"
    folder.mkdir()
    stub.run.do(ConsoleProjectSaved(project="P-0001"), CONSOLE)
    stub.store.write_project("P-0001", StoredProject(title="p", path=str(folder)))
    c, _ = stub.running_turn()
    async with serve(stub.service) as client:
        response = await client.patch(
            f"/console/conversations/{c}", json={"project": "P-0001"}, headers=WRITE
        )
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "conflict"
    assert response.json()["hint"]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/console/conversations/nope"),
        ("PATCH", "/console/members/C-1:x"),
        ("POST", "/console/turns/T-1:stop"),
        ("POST", "/console/approvals/zzz:resolve"),
    ],
)
async def test_a_malformed_id_is_a_bad_request(
    serve: Serve, stub: Stub, method: str, path: str
) -> None:
    body = {"option_id": "allow"} if path.endswith(":resolve") else {}
    async with serve(stub.service) as client:
        response = await client.request(method, path, headers=WRITE, json=body)
    assert response.status_code == 422, response.text


async def test_unknown_objects_are_404(serve: Serve, stub: Stub) -> None:
    async with serve(stub.service) as client:
        view = await client.get("/console/conversations/C-0042", headers=AUTH)
        stream = await client.get("/console/conversations/C-0042/stream", headers=AUTH)
        member = await client.patch("/console/members/C-0042.m1", json={}, headers=WRITE)
    assert view.status_code == 404, view.text
    assert stream.status_code == 404
    assert member.status_code == 404, member.text
    assert {view.json()["code"], stream.json()["code"]} == {"unknown_object"}


# ---------------------------------------------------------------------------- approvals


def _open_approval(stub: Stub) -> ApprovalRef:
    _, turn = stub.running_turn()
    approval = stub.run.open_approval(turn)
    stub.store.write_approval(approval, PROMPT)
    return approval


async def test_resolving_an_open_approval_reaches_the_broker(serve: Serve, stub: Stub) -> None:
    approval = _open_approval(stub)
    async with serve(stub.service) as client:
        listed = await client.get("/console/approvals", headers=AUTH)
        answered = await client.post(
            f"/console/approvals/{approval}:resolve", json={"option_id": "allow"}, headers=WRITE
        )
    assert [a["approval"] for a in listed.json()] == [approval]
    assert answered.status_code == 200, answered.text
    assert answered.json() == {"approval": approval, "outcome": "allowed"}
    assert stub.recorder.resolved == [(approval, "allow")]


async def test_an_option_the_prompt_does_not_offer_is_refused(serve: Serve, stub: Stub) -> None:
    approval = _open_approval(stub)
    async with serve(stub.service) as client:
        response = await client.post(
            f"/console/approvals/{approval}:resolve", json={"option_id": "maybe"}, headers=WRITE
        )
    assert response.status_code == 422
    assert "allow, deny" in response.json()["hint"]
    assert stub.recorder.resolved == []


@pytest.mark.parametrize("outcome", [ApprovalOutcome.ALLOWED, ApprovalOutcome.EXPIRED])
async def test_a_closed_approval_takes_no_second_answer(
    serve: Serve, stub: Stub, outcome: ApprovalOutcome
) -> None:
    approval = _open_approval(stub)
    stub.run.close_approval(
        approval, outcome, "allow" if outcome is ApprovalOutcome.ALLOWED else None
    )
    async with serve(stub.service) as client:
        response = await client.post(
            f"/console/approvals/{approval}:resolve", json={"option_id": "deny"}, headers=WRITE
        )
    assert response.status_code == 409
    assert response.json()["code"] == "illegal_transition"
    assert outcome.value in response.json()["reason"]
    assert stub.recorder.resolved == []


async def test_unknown_or_lost_approvals_are_404(serve: Serve, tmp_path: Path) -> None:
    lost = Stub(tmp_path, RecordingBroker(missing=True))
    approval = _open_approval(lost)
    async with serve(lost.service) as client:
        unknown = await client.post(
            "/console/approvals/C-0009.a1:resolve", json={"option_id": "allow"}, headers=WRITE
        )
        gone = await client.post(
            f"/console/approvals/{approval}:resolve", json={"option_id": "allow"}, headers=WRITE
        )
    assert unknown.status_code == 404
    assert gone.status_code == 404
    assert "GET /console/approvals" in gone.json()["hint"]


async def test_a_broker_that_finds_it_closed_is_a_409(serve: Serve, tmp_path: Path) -> None:
    refusing = Stub(tmp_path, RefusingBroker())
    approval = _open_approval(refusing)
    async with serve(refusing.service) as client:
        response = await client.post(
            f"/console/approvals/{approval}:resolve", json={"option_id": "allow"}, headers=WRITE
        )
    assert response.status_code == 409
    assert response.json()["code"] == "illegal_transition"


# ---------------------------------------------------------------------------- uploads


def _image_bytes(*, width: int = 1, height: int = 1, image_format: str = "PNG") -> bytes:
    with Image.new("RGB", (width, height)) as image, BytesIO() as buffer:
        image.save(buffer, format=image_format)
        return buffer.getvalue()


@pytest.mark.parametrize(
    ("image_format", "mime"), [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp")]
)
async def test_uploaded_image_needs_auth_and_returns_safe_raster(
    serve: Serve, stub: Stub, image_format: str, mime: str
) -> None:
    image = _image_bytes(image_format=image_format)
    upload = stub.store.save_upload("image.bin", image)
    async with serve(stub.service) as client:
        path = f"/console/uploads/{upload}/image"
        assert (await client.get(path)).status_code == 401
        assert (await client.get(path, headers=MCP)).status_code == 403
        response = await client.get(path, headers=WRITE)
    assert response.status_code == 200
    assert response.content == image
    assert response.headers["content-type"] == mime
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "no-store"


async def test_uploaded_image_refuses_svg_missing_and_wrong_id(serve: Serve, stub: Stub) -> None:
    upload = stub.store.save_upload("fake.png", b'<svg xmlns="http://www.w3.org/2000/svg"/>')
    async with serve(stub.service) as client:
        assert (
            await client.get(f"/console/uploads/{upload}/image", headers=WRITE)
        ).status_code == 415
        assert (
            await client.get("/console/uploads/U-0000000000000000/image", headers=WRITE)
        ).status_code == 404
        assert (await client.get("/console/uploads/a.txt/image", headers=WRITE)).status_code == 422


async def test_uploaded_image_refuses_a_link(serve: Serve, stub: Stub, tmp_path: Path) -> None:
    png = _image_bytes()
    upload = stub.store.save_upload("link.png", png)
    path = stub.store.upload_path(upload)
    assert path is not None
    outside = tmp_path / "outside.png"
    outside.write_bytes(png)
    path.unlink()
    path.hardlink_to(outside)
    async with serve(stub.service) as client:
        response = await client.get(f"/console/uploads/{upload}/image", headers=WRITE)
    assert response.status_code == 404


async def test_uploaded_image_refuses_oversized_preview(
    serve: Serve, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    png = _image_bytes()
    monkeypatch.setattr(console_api, "IMAGE_MAX_BYTES", len(png) - 1)
    upload = stub.store.save_upload("image.png", png)
    async with serve(stub.service) as client:
        response = await client.get(f"/console/uploads/{upload}/image", headers=WRITE)
    assert response.status_code == 413


async def test_uploaded_image_refuses_oversized_dimensions(serve: Serve, stub: Stub) -> None:
    png = _image_bytes(width=8193)
    upload = stub.store.save_upload("wide.png", png)
    async with serve(stub.service) as client:
        response = await client.get(f"/console/uploads/{upload}/image", headers=WRITE)
    assert response.status_code == 413


async def test_upload_returns_the_id_name_and_size(serve: Serve, stub: Stub) -> None:
    async with serve(stub.service) as client:
        response = await client.post(
            "/console/uploads",
            content=b"hello",
            headers={**WRITE, "X-Filename": "%E7%AC%94%E8%AE%B0.txt"},
        )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["size"] == 5
    assert body["name"] == "笔记.txt"
    assert stub.store.upload_path(body["id"]) is not None


async def test_upload_over_the_limit_is_413(
    serve: Serve, stub: Stub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(console_api, "UPLOAD_MAX_BYTES", 4)
    async with serve(stub.service) as client:
        response = await client.post(
            "/console/uploads", content=b"hello", headers={**WRITE, "X-Filename": "a.txt"}
        )
    assert response.status_code == 413
    assert response.json()["code"] == "too_large"


# ---------------------------------------------------------------------------- stream


def _frame(turn: TurnId, text: str = "片段") -> StreamFrame:
    return StreamFrame(turn=turn, offset=0, text=text, seq=1)


async def test_stream_sends_ready_then_visible_frames(stub: Stub) -> None:
    c, turn = stub.running_turn()
    frames = stub.streams.frames(c, stub.state)
    ready = await anext(frames)
    assert ready == f"event: ready\ndata: {json.dumps({'seq': stub.state().seq})}\n\n"
    assert stub.streams.clients == 1
    stub.streams.publish("C-0099", _frame(turn, "other"))
    stub.streams.publish(c, _frame(turn))
    sent = await anext(frames)
    assert sent.startswith("event: frame\n")
    assert json.loads(sent.split("data: ", 1)[1])["text"] == "片段"
    stub.streams.close()
    with pytest.raises(StopAsyncIteration):
        await anext(frames)
    assert stub.streams.clients == 0


async def test_stream_drops_frames_of_a_sealed_blind_round(stub: Stub) -> None:
    c = stub.run.conversation()
    a = stub.run.member(c, Vendor.CODEX)
    b = stub.run.member(c, Vendor.AGY)
    stub.run.post(c, [a, b], RoundMode.BLIND)
    stub.run.bind(a)
    sealed = stub.run.dispatch(a, 1)
    stub.run.start(sealed)
    frames = stub.streams.frames(c, stub.state)
    await anext(frames)
    stub.streams.publish(c, _frame(sealed, "secret"))
    stub.streams.close()
    rest = [chunk async for chunk in frames]
    assert all("secret" not in chunk for chunk in rest)


async def test_stream_pings_when_idle_and_ends_a_slow_reader(stub: Stub) -> None:
    c, turn = stub.running_turn()
    slow = ConsoleStreams(queue_size=1, ping_seconds=0.01)
    frames = slow.frames(c, stub.state)
    await anext(frames)
    assert await anext(frames) == ": ping\n\n"
    slow.publish(c, _frame(turn, "one"))
    slow.publish(c, _frame(turn, "two"))  # the queue is full: this reader is cut off
    rest = [chunk async for chunk in frames]
    assert all("two" not in chunk for chunk in rest)
    assert slow.clients == 0


async def test_a_closed_hub_ends_new_streams_at_once(stub: Stub) -> None:
    c, _ = stub.running_turn()
    stub.streams.close()
    assert [chunk async for chunk in stub.streams.frames(c, stub.state)] == []
    assert stub.streams.closed


async def test_stream_route_serves_server_sent_events(serve: Serve, stub: Stub) -> None:
    c, turn = stub.running_turn()
    async with serve(stub.service) as client:
        request = asyncio.create_task(
            client.get(f"/console/conversations/{c}/stream", headers=AUTH)
        )
        await poll_until(lambda: stub.streams.clients == 1)
        stub.streams.publish(c, _frame(turn))
        await poll_until(lambda: stub.streams.clients == 1)
        stub.streams.close()
        response = await request
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.text.startswith("event: ready\n")
    assert "event: frame" in response.text


async def test_stream_refuses_the_mcp_entry(serve: Serve, stub: Stub) -> None:
    c, _ = stub.running_turn()
    async with serve(stub.service) as client:
        response = await client.get(f"/console/conversations/{c}/stream", headers=MCP)
    assert response.status_code == 403
    assert stub.streams.clients == 0


# ---------------------------------------------------------------------------- pages


async def test_v2_page_missing_build_explains_how_to_build(tmp_path: Path) -> None:
    app = FastAPI()
    register_v2_page(app, tmp_path / "static")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=ROOT) as client:
        page = await client.get("/v2/app.html")
        redirect = await client.get("/v2", follow_redirects=False)
    assert page.status_code == 404
    assert "./scripts/build-console.ps1" in page.text
    assert "app.html" in page.text
    assert redirect.status_code == 307
    assert redirect.headers["location"] == "/v2/app.html"


async def test_v2_page_is_served_when_built(tmp_path: Path) -> None:
    (tmp_path / "static" / "v2").mkdir(parents=True)
    (tmp_path / "static" / "v2" / "app.html").write_text("<p>v2</p>", encoding="utf-8")
    app = FastAPI()
    register_v2_page(app, tmp_path / "static")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=ROOT) as client:
        page = await client.get("/v2/app.html")
    assert page.status_code == 200
    assert page.text == "<p>v2</p>"
    assert page.headers["cache-control"] == "no-cache"


async def test_personal_service_keeps_the_old_page_and_offers_v2(serve: Serve) -> None:
    async with serve(None, base=ROOT) as client:
        old = await client.get("/personal.html")
        v2 = await client.get("/v2/app.html")
        script = await client.get("/js/personal.js")
    assert old.status_code == 200
    assert 'id="p-v2-link"' in old.text
    assert v2.status_code in (200, 404)  # the build artifact may or may not be installed
    assert "v2/app.html" in script.text


# ---------------------------------------------------------------------------- the search route


def _say(stub: Stub, conversation: str, message: str, text: str) -> None:
    stub.store.write_message(message, StoredMessage(text=text))
    del conversation


def _titled(stub: Stub, conversation: str, title: str) -> None:
    stub.store.write_conversation(
        conversation, StoredConversation(title=title, cwd=str(stub.chats / conversation))
    )


def _talk(stub: Stub) -> tuple[str, str, str]:
    """A conversation with a user message and one answer; returns (conversation, user, answer)."""
    c = stub.run.conversation()
    _titled(stub, c, "Release notes")
    m = stub.run.member(c, Vendor.CODEX)
    user = stub.run.post(c, [m])
    _say(stub, c, user, "Please summarise the Changelog before Friday")
    stub.run.bind(m)
    turn = stub.run.dispatch(m, 1)
    stub.run.start(turn)
    answer = stub.run.end(turn)
    assert answer is not None
    _say(stub, c, answer, "The changelog has three items.\nSecond line")
    return c, user, answer


async def test_search_needs_the_token_and_the_console_not_mcp(serve: Serve, stub: Stub) -> None:
    async with serve(stub.service) as client:
        no_token = await client.get("/console/search", params={"q": "x"})
        mcp = await client.get("/console/search", params={"q": "x"}, headers=MCP)
    assert no_token.status_code == 401
    assert mcp.status_code == 403


async def test_search_finds_titles_and_message_text_case_insensitively(
    serve: Serve, stub: Stub
) -> None:
    c, user, answer = _talk(stub)
    async with serve(stub.service) as client:
        by_title = await client.get("/console/search", params={"q": "RELEASE"}, headers=AUTH)
        by_text = await client.get("/console/search", params={"q": "changelog"}, headers=AUTH)
    assert [h["id"] for h in by_title.json()["conversations"]] == [c]
    assert by_title.json()["messages"] == []
    body = by_text.json()
    assert body["conversations"] == []
    assert [h["message"] for h in body["messages"]] == [answer, user]  # newest first
    hit = body["messages"][1]
    assert (hit["before"], hit["match"], hit["after"]) == (
        "Please summarise the ",
        "Changelog",
        " before Friday",
    )
    assert (hit["conversation_title"], hit["author_label"]) == ("Release notes", "用户")
    assert body["messages"][0]["author_label"] == "codex"
    assert "\n" not in body["messages"][0]["after"]


async def test_search_never_reads_a_sealed_answer(serve: Serve, stub: Stub) -> None:
    c = stub.run.conversation()
    _titled(stub, c, "Blind")
    m1 = stub.run.member(c, Vendor.CODEX)
    m2 = stub.run.member(c, Vendor.CLAUDE)
    opener = stub.run.post(c, [m1, m2], RoundMode.BLIND)
    _say(stub, c, opener, "question about zebras")
    for m in (m1, m2):
        stub.run.bind(m)
    first = stub.run.dispatch(m1, 1)
    stub.run.start(first)
    secret = stub.run.end(first, chars=None)
    assert secret is not None
    _say(stub, c, secret, "secret zebras answer")
    assert stub.state().console.messages[secret].sealed
    async with serve(stub.service) as client:
        found = (await client.get("/console/search", params={"q": "zebras"}, headers=AUTH)).json()
    assert [h["message"] for h in found["messages"]] == [opener]
    assert "secret" not in json.dumps(found)


async def test_search_skips_hidden_conversations(serve: Serve, stub: Stub) -> None:
    c, _, _ = _talk(stub)
    stub.run.do(ConsoleConversationSaved(conversation=c, project=None, hidden=True), CONSOLE)
    async with serve(stub.service) as client:
        found = (
            await client.get("/console/search", params={"q": "changelog"}, headers=AUTH)
        ).json()
        titled = (await client.get("/console/search", params={"q": "release"}, headers=AUTH)).json()
    assert found["messages"] == [] and titled["conversations"] == []


async def test_search_caps_hits_and_snippet_length(serve: Serve, stub: Stub) -> None:
    c = stub.run.conversation()
    _titled(stub, c, "Many")
    m = stub.run.member(c, Vendor.CODEX)
    stub.run.bind(m)
    for n in range(4):
        user = stub.run.post(c, [m])
        _say(stub, c, user, "x" * 300 + "needle" + "y" * 300 + str(n))
        stub.run.answer(m, n + 1)
    async with serve(stub.service) as client:
        body = (
            await client.get("/console/search", params={"q": "needle", "limit": 3}, headers=AUTH)
        ).json()
    assert len(body["messages"]) == 3 and body["more_messages"] is True
    for hit in body["messages"]:
        assert len(hit["before"]) <= 41 and len(hit["after"]) <= 41
        assert hit["before"].startswith("…") and hit["after"].endswith("…")


async def test_search_refuses_an_empty_or_oversized_query(serve: Serve, stub: Stub) -> None:
    async with serve(stub.service) as client:
        empty = await client.get("/console/search", params={"q": ""}, headers=AUTH)
        huge = await client.get("/console/search", params={"q": "a" * 201}, headers=AUTH)
        many = await client.get("/console/search", params={"q": "a", "limit": 500}, headers=AUTH)
    assert {empty.status_code, huge.status_code, many.status_code} == {422}


async def test_a_member_is_removed_by_delete_unless_it_is_busy_or_the_entry_is_mcp(
    serve: Serve, stub: Stub
) -> None:
    c, turn = stub.running_turn()
    m = stub.state().console.turns[turn].member
    async with serve(stub.service) as client:
        mcp = await client.delete(f"/console/members/{m}", headers=MCP)
        plain = await client.delete(f"/console/members/{m}", headers=AUTH)
        busy = await client.delete(f"/console/members/{m}", headers=WRITE)
        stub.run.end(turn)
        gone = await client.delete(f"/console/members/{m}", headers=WRITE)
        again = await client.delete(f"/console/members/{m}", headers=WRITE)
        unknown = await client.delete(f"/console/members/{c}.m9", headers=WRITE)
        malformed = await client.delete("/console/members/nope", headers=WRITE)
        view = await client.get(f"/console/conversations/{c}", headers=AUTH)
    assert mcp.status_code == 403 and plain.status_code == 403
    assert busy.status_code == 409, busy.text
    assert "Stop the current turn" in busy.json()["hint"]
    assert (gone.status_code, gone.content) == (204, b"")
    assert again.status_code == 409
    assert unknown.status_code == 404
    assert malformed.status_code == 422
    assert [x["removed"] for x in view.json()["members"]] == [True]
