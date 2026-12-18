"""Console endpoints: event stream, project files and uploads (CON-02, CON-03, CON-09)."""

import asyncio
import json
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.projectfiles import sanitize_name
from orchestra.kernel.stream import EventBroadcaster, resume_cursor
from orchestra.schemas.api import UPLOAD_MAX_BYTES, ApiError, UploadReceipt

from support import TOKEN, mission_spec

PORT = 51235
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


def build(kernel: Kernel, **kwargs: Any) -> Any:
    return create_app(kernel, TOKEN, PORT, **kwargs)


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=build(kernel), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


async def add_mission(client: httpx.AsyncClient, mission: str) -> None:
    r = await client.post("/missions", json=mission_spec(mission).model_dump(mode="json"))
    assert r.status_code == 201, r.text


def seqs(frames: list[bytes]) -> list[int]:
    return [int(f.split(b"\n", 1)[0].removeprefix(b"id: ")) for f in frames if f.startswith(b"id:")]


async def take(gen: AsyncGenerator[bytes], count: int) -> list[bytes]:
    out: list[bytes] = []
    async with asyncio.timeout(10):
        while len(out) < count:
            out.append(await anext(gen))
    return out


# ---------------------------------------------------------------------------- stream frames


async def test_catch_up_then_live_without_gap_or_duplicate(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await add_mission(client, "M-0001")
    await add_mission(client, "M-0002")
    caster = EventBroadcaster()
    kernel.subscribe(caster.on_event)
    gen = caster.frames(kernel, 0)
    first = await take(gen, 2)
    assert seqs(first) == [1, 2]
    await add_mission(client, "M-0003")
    await add_mission(client, "M-0004")
    rest = await take(gen, 2)
    assert seqs(rest) == [3, 4]
    await gen.aclose()
    assert caster.subscribers == 0


async def test_event_committed_during_the_backlog_read_is_not_lost(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await add_mission(client, "M-0001")
    caster = EventBroadcaster()
    kernel.subscribe(caster.on_event)
    gen = caster.frames(kernel, 0)
    got = await take(gen, 1)  # subscribed and caught up to seq 1
    await add_mission(client, "M-0002")  # lands in the queue; the backlog may also hold it
    got += await take(gen, 1)
    await gen.aclose()
    assert seqs(got) == [1, 2]


async def test_frame_has_id_event_and_the_events_envelope(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    await add_mission(client, "M-0001")
    caster = EventBroadcaster()
    gen = caster.frames(kernel, 0)
    (frame,) = await take(gen, 1)
    await gen.aclose()
    lines = frame.decode("utf-8").split("\n")
    envelope = (await client.get("/events")).json()[0]
    assert lines[0] == "id: 1"
    assert lines[1] == f"event: {envelope['type']}"
    assert json.loads(lines[2].removeprefix("data: ")) == envelope
    assert frame.endswith(b"\n\n")


async def test_after_skips_what_the_client_has(kernel: Kernel, client: httpx.AsyncClient) -> None:
    for n in (1, 2, 3):
        await add_mission(client, f"M-000{n}")
    caster = EventBroadcaster()
    gen = caster.frames(kernel, 2)
    assert seqs(await take(gen, 1)) == [3]
    await gen.aclose()


def test_last_event_id_takes_precedence_when_valid() -> None:
    assert resume_cursor(5, "9") == 9
    assert resume_cursor(5, " 7 ") == 7
    assert resume_cursor(5, "abc") == 5
    assert resume_cursor(5, "-3") == 5
    assert resume_cursor(5, None) == 5


async def test_ping_when_idle(kernel: Kernel) -> None:
    caster = EventBroadcaster()
    gen = caster.frames(kernel, 0, ping_seconds=0.01)
    assert await take(gen, 2) == [b": ping\n\n", b": ping\n\n"]
    await gen.aclose()


async def test_closing_the_stream_frees_the_subscription(kernel: Kernel) -> None:
    caster = EventBroadcaster()
    gen = caster.frames(kernel, 0, ping_seconds=0.01)
    await take(gen, 1)
    assert caster.subscribers == 1
    await gen.aclose()
    assert caster.subscribers == 0


async def test_slow_client_is_cut_off_without_blocking_the_kernel(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    caster = EventBroadcaster(queue_size=2)
    kernel.subscribe(caster.on_event)
    gen = caster.frames(kernel, 0, ping_seconds=0.01)
    await take(gen, 1)  # nothing stored yet: a ping, so the client is live and idle
    for n in range(1, 6):  # the client reads nothing meanwhile
        await add_mission(client, f"M-000{n}")
    assert caster.subscribers == 0
    async with asyncio.timeout(10):
        rest = [f async for f in gen]  # ends by itself
    assert len(rest) <= 2
    assert all(f.startswith(b"id:") for f in rest)


# ---------------------------------------------------------------------------- stream over ASGI


async def run_asgi(
    app: Any, path: str, headers: dict[str, str], query: str = ""
) -> tuple[list[dict[str, Any]], asyncio.Event, asyncio.Task[None]]:
    sent: list[dict[str, Any]] = []
    disconnect = asyncio.Event()
    started = asyncio.Event()

    async def receive() -> dict[str, Any]:
        if not started.is_set():
            started.set()
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if disconnect.is_set():
            raise OSError("client went away")  # what a server does on a closed connection
        sent.append(message)

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.4"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "server": ("127.0.0.1", PORT),
        "client": ("127.0.0.1", 1),
    }
    task = asyncio.create_task(app(scope, receive, send))
    return sent, disconnect, task


def body_text(sent: list[dict[str, Any]]) -> str:
    return b"".join(m.get("body", b"") for m in sent).decode("utf-8")


async def test_stream_endpoint_serves_sse_honours_last_event_id_and_frees_on_disconnect(
    kernel: Kernel, client: httpx.AsyncClient
) -> None:
    from support import poll_until  # noqa: PLC0415

    app = build(kernel, stream_ping=0.01)
    for n in (1, 2, 3):
        await add_mission(client, f"M-000{n}")
    headers = {"host": f"127.0.0.1:{PORT}", "authorization": f"Bearer {TOKEN}"}
    sent, disconnect, task = await run_asgi(
        app,
        f"{BASE.removeprefix('http://127.0.0.1:' + str(PORT))}/stream",
        {**headers, "Last-Event-ID": "1"},
        "after=0",
    )
    await poll_until(lambda: "id: 3" in body_text(sent) and ": ping" in body_text(sent))
    start = next(m for m in sent if m["type"] == "http.response.start")
    assert start["status"] == 200
    resp_headers = {k.decode(): v.decode() for k, v in start["headers"]}
    assert resp_headers["content-type"].startswith("text/event-stream")
    text = body_text(sent)
    assert "id: 1\n" not in text
    assert text.index("id: 2\n") < text.index("id: 3\n")
    disconnect.set()
    async with asyncio.timeout(10):
        with pytest.raises(OSError, match="went away"):
            await task


async def test_stream_endpoint_needs_the_token(client: httpx.AsyncClient) -> None:
    r = await client.get("/stream", headers={"Authorization": ""})
    assert r.status_code == 401


# ---------------------------------------------------------------------------- files


def put(tmp_path: Path, relative: str, data: bytes = b"data") -> Path:
    target = tmp_path / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return target


async def test_file_inside_dot_orchestra_is_served(
    tmp_path: Path, client: httpx.AsyncClient
) -> None:
    put(tmp_path, ".orchestra/render/a.png", b"\x89PNG")
    r = await client.get("/files/.orchestra/render/a.png")
    assert r.status_code == 200
    assert r.content == b"\x89PNG"
    assert r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"


async def test_missing_file_is_404_and_directory_too(
    tmp_path: Path, client: httpx.AsyncClient
) -> None:
    (tmp_path / ".orchestra" / "d").mkdir(parents=True, exist_ok=True)
    for path in (".orchestra/none.png", ".orchestra/d"):
        r = await client.get(f"/files/{path}")
        assert r.status_code == 404
        assert ApiError.model_validate(r.json()).hint


@pytest.mark.parametrize(
    "path",
    [
        "README.md",
        "src/x.py",
        ".orchestra/../secret.txt",
        ".orchestra/%2e%2e/secret.txt",
        "%2e%2e/secret.txt",
        "..%5Csecret.txt",
        "/etc/passwd",
        "C:/Windows/win.ini",
        "C%3A%5CWindows%5Cwin.ini",
        ".orchestra-other/a.txt",
    ],
)
async def test_paths_outside_dot_orchestra_are_403(
    tmp_path: Path, client: httpx.AsyncClient, path: str
) -> None:
    put(tmp_path, "README.md")
    put(tmp_path, "src/x.py")
    put(tmp_path, ".orchestra-other/a.txt")
    (tmp_path.parent / "secret.txt").write_text("s", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("s", encoding="utf-8")
    r = await client.get(f"/files/{path}")
    assert r.status_code in (403, 404)
    if r.status_code == 403:
        error = ApiError.model_validate(r.json())
        assert error.reason
        assert error.hint
    assert r.content != b"s"


@pytest.mark.parametrize("path", ["README.md", ".orchestra/../README.md", "%2e%2e/x"])
async def test_traversal_never_returns_the_file(
    tmp_path: Path, client: httpx.AsyncClient, path: str
) -> None:
    put(tmp_path, "README.md", b"private")
    r = await client.get(f"/files/{path}")
    assert r.status_code == 403
    assert b"private" not in r.content


async def test_symlink_escaping_dot_orchestra_is_403(
    tmp_path: Path, client: httpx.AsyncClient
) -> None:
    outside = put(tmp_path, "outside.txt", b"private")
    (tmp_path / ".orchestra").mkdir(exist_ok=True)
    link = tmp_path / ".orchestra" / "link.txt"
    try:
        link.symlink_to(outside)
    except (OSError, NotImplementedError):
        pytest.skip("this OS or user may not create symlinks")
    r = await client.get("/files/.orchestra/link.txt")
    assert r.status_code == 403
    assert b"private" not in r.content


async def test_files_need_the_token(client: httpx.AsyncClient) -> None:
    r = await client.get("/files/.orchestra/a.png", headers={"Authorization": ""})
    assert r.status_code == 401


# ---------------------------------------------------------------------------- uploads


async def upload(
    client: httpx.AsyncClient, data: bytes, name: str, media: str = "application/octet-stream"
) -> httpx.Response:
    return await client.post(
        "/uploads", content=data, headers={"X-Filename": quote(name), "Content-Type": media}
    )


async def test_upload_stores_the_file_and_answers_with_a_receipt(
    tmp_path: Path, client: httpx.AsyncClient, clock: ManualClock
) -> None:
    r = await upload(client, b"a,b\n1,2\n", "数据 表.csv", "text/csv")
    assert r.status_code == 201
    got = UploadReceipt.model_validate(r.json())
    assert got.name == "数据 表.csv"
    assert got.size == 8
    assert got.media_type == "text/csv"
    assert got.kind == "table"
    day = clock.now().strftime("%Y%m%d")
    assert got.path.startswith(f".orchestra/uploads/{day}/")
    assert "\\" not in got.path
    hexpart = got.path.rsplit("/", 1)[1].split("-", 1)[0]
    assert len(hexpart) == 8
    assert int(hexpart, 16) >= 0
    assert (tmp_path / got.path).read_bytes() == b"a,b\n1,2\n"
    back = await client.get(f"/files/{got.path}")
    assert back.status_code == 200
    assert back.content == b"a,b\n1,2\n"


async def test_upload_writes_no_event(kernel: Kernel, client: httpx.AsyncClient) -> None:
    await upload(client, b"x", "a.txt")
    assert list(kernel.events()) == []


async def test_two_uploads_of_the_same_name_do_not_collide(client: httpx.AsyncClient) -> None:
    a = UploadReceipt.model_validate((await upload(client, b"1", "a.txt")).json())
    b = UploadReceipt.model_validate((await upload(client, b"2", "a.txt")).json())
    assert a.path != b.path


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../evil.txt", "evil.txt"),
        ("C:\\Users\\x\\pic.png", "pic.png"),
        ('a<b>c:d"e|f?g*.txt', "a_b_c_d_e_f_g_.txt"),
        ("tab\there\x01.md", "tab_here_.md"),
        ("", "upload"),
        ("...", "upload"),
        ("name. ", "name"),
    ],
)
def test_sanitize_name(raw: str, expected: str) -> None:
    assert sanitize_name(raw) == expected


def test_sanitize_name_caps_length_and_keeps_the_extension() -> None:
    out = sanitize_name("a" * 300 + ".png")
    assert len(out) <= 100
    assert out.endswith(".png")
    assert len(sanitize_name("b" * 300)) == 100


async def test_upload_with_traversal_name_stays_in_the_uploads_folder(
    tmp_path: Path, client: httpx.AsyncClient
) -> None:
    r = await upload(client, b"x", "../../../evil.txt")
    got = UploadReceipt.model_validate(r.json())
    assert got.name == "evil.txt"
    assert (tmp_path / got.path).is_file()
    assert not (tmp_path / "evil.txt").exists()


@pytest.mark.parametrize(
    ("name", "media", "kind"),
    [
        ("a.PNG", "application/octet-stream", "image"),
        ("a.jpeg", "image/jpeg", "image"),
        ("a.webp", "", "image"),
        ("a.pdf", "", "pdf"),
        ("a.xlsx", "", "table"),
        ("a.tsv", "", "table"),
        ("a.md", "", "text"),
        ("a.py", "", "text"),
        ("a.bin", "application/octet-stream", "other"),
        ("noext", "image/png", "image"),
        ("noext", "text/plain; charset=utf-8", "text"),
        ("noext", "application/pdf", "pdf"),
    ],
)
async def test_upload_kind(client: httpx.AsyncClient, name: str, media: str, kind: str) -> None:
    r = await upload(client, b"x", name, media or "application/octet-stream")
    assert UploadReceipt.model_validate(r.json()).kind == kind


async def test_upload_over_the_limit_is_413(tmp_path: Path, client: httpx.AsyncClient) -> None:
    r = await upload(client, b"x" * (UPLOAD_MAX_BYTES + 1), "big.bin")
    assert r.status_code == 413
    error = ApiError.model_validate(r.json())
    assert error.hint
    assert not (tmp_path / ".orchestra" / "uploads").exists()


async def test_upload_exactly_at_the_limit_is_accepted(client: httpx.AsyncClient) -> None:
    r = await upload(client, b"x" * UPLOAD_MAX_BYTES, "edge.bin")
    assert r.status_code == 201
    assert UploadReceipt.model_validate(r.json()).size == UPLOAD_MAX_BYTES


async def test_uploads_need_the_token(client: httpx.AsyncClient) -> None:
    r = await client.post("/uploads", content=b"x", headers={"Authorization": ""})
    assert r.status_code == 401
