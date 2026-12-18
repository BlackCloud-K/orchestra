"""T-164: the conversation history file, its pointer in the delivery package, the member's
read-only access to it and the folder dialog behind ``POST /projects:browse``."""

import asyncio
import sys
from pathlib import Path
from typing import cast

import httpx
import pytest
from fastapi import FastAPI

from console_support import AT, ConsoleRun, MemoryBodies
from orchestra.drivers.base import ExecutionError, SessionSpec
from orchestra.drivers.fake import FakeDriver, Reply
from orchestra.drivers.preauth import claude_settings, member_grant
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.console.api import ConsoleService, ConsoleStreams, register_console_routes
from orchestra.kernel.console.folders import (
    FolderBrowser,
    FolderPicker,
    FolderPickerBusyError,
    FolderPickerUnavailableError,
    tk_pick_folder,
)
from orchestra.kernel.console.history import (
    history_file,
    needs_history_pointer,
    render_history,
    with_history_pointer,
    write_history,
)
from orchestra.kernel.console.ports import MemberLaunch, MemberSession
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConsoleConfig, DelegatePermissionsConfig
from orchestra.schemas.console import (
    DeliveryPackage,
    PublicMessage,
    Quote,
    ReleaseReason,
    RoundMode,
    StoredMessage,
    TurnEndReason,
)
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.payloads import ConsoleSessionReleased

HISTORY = Path("C:/state/console/history")
UPLOADS = Path("C:/state/console/uploads")


class RunSink:
    def __init__(self) -> None:
        self.console = ConsoleRun()

    @property
    def state(self) -> KernelState:
        return self.console.state

    async def emit(self, draft: EventDraft) -> Event:
        self.console.run.do_draft(draft)
        return self.console.run.events[-1]


def _factory(driver: FakeDriver):
    def factory(launch: MemberLaunch) -> MemberSession:
        spec = SessionSpec(task=launch.member, worktree=launch.cwd, model=launch.model or "")
        return MemberSession(driver=driver, spec=spec)

    return factory


def _host(
    sink: RunSink,
    bodies: MemoryBodies,
    driver: FakeDriver,
    tmp_path: Path,
    config: ConsoleConfig | None = None,
) -> ConsoleSessionHost:
    return ConsoleSessionHost(
        sink,
        bodies,
        ManualClock(AT),
        driver_factory=_factory(driver),
        chats_root=tmp_path / "chats",
        history_dir=tmp_path / "history",
        config=config,
    )


def _public(seq: int, author: str, text: str, *, sealed: bool = False) -> PublicMessage:
    return PublicMessage(
        seq=seq, id=f"C-0001.n{seq}", author=author, round=1, text=text, sealed=sealed
    )


# ---------------------------------------------------------------------------- the file


def test_render_lists_public_messages_in_order_and_skips_sealed_ones() -> None:
    text = render_history(
        "C-0001",
        [
            _public(3, "C-0001.m1", "SEALED-SECRET", sealed=True),
            _public(2, "C-0001.m2", "second"),
            _public(1, "user", "first"),
        ],
        lambda upload: None,
    )
    assert "SEALED-SECRET" not in text and "C-0001.n3" not in text
    assert text.index("first") < text.index("second")
    assert "### 第 1 轮 · 用户 · C-0001.n1" in text
    assert "\r" not in text


def test_render_writes_the_attachments_as_local_paths() -> None:
    message = _public(1, "user", "see").model_copy(update={"attachments": ("U-0123456789abcdef",)})
    text = render_history("C-0001", [message], lambda upload: Path("C:/up") / upload / "a.png")
    assert "附件: " in text and "a.png" in text


def test_write_history_replaces_atomically_with_lf(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "C-0001.md"
    write_history(path, "one\ntwo\n")
    write_history(path, "three\n")
    assert path.read_bytes() == b"three\n"
    assert [p.name for p in path.parent.iterdir()] == ["C-0001.md"]


def test_pointer_rules() -> None:
    package = DeliveryPackage(
        member="C-0001.m1", generation=1, round=1, upto_seq=1, messages=(), text="body"
    )
    assert not needs_history_pointer(package, fresh_session=False)
    assert needs_history_pointer(package, fresh_session=True)
    assert needs_history_pointer(
        package.model_copy(update={"omitted": ("C-0001.n1",)}), fresh_session=False
    )
    pointed = with_history_pointer(package, Path("C:/h/C-0001.md"))
    assert pointed.text.endswith("\n\nbody") and "C-0001.md" in pointed.text.splitlines()[0]


# ---------------------------------------------------------------------------- the host


async def test_normal_delivery_updates_the_file_and_adds_no_pointer(tmp_path: Path) -> None:
    sink, bodies = RunSink(), MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    bodies.write_message(sink.console.post(c, [m1]), StoredMessage(text="hello history"))
    host = _host(sink, bodies, FakeDriver([Reply("a")], vendor=Vendor.CODEX), tmp_path)
    turn = await host.deliver(m1, 1)
    assert turn is not None
    await host.settle()
    file = history_file(tmp_path / "history", c)
    assert "hello history" in file.read_text(encoding="utf-8")
    package = bodies.read_package(turn)
    assert package is not None and str(file) not in package.text
    await host.close()


async def test_omitted_messages_make_the_package_point_to_the_file(tmp_path: Path) -> None:
    sink, bodies = RunSink(), MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    m2 = sink.console.member(c, Vendor.CODEX)
    sink.console.bind(m2, "s-2")
    for i in range(3):
        bodies.write_message(
            sink.console.post(c, [m2]), StoredMessage(text=f"long {i} " + "x" * 300)
        )
        turn = sink.console.answer(m2, i + 1)
        answered = sink.state.console.turns[turn].message
        assert answered is not None
        bodies.write_message(answered, StoredMessage(text=f"reply {i} " + "y" * 300))
    bodies.write_message(sink.console.post(c, [m1]), StoredMessage(text="now you"))
    host = _host(
        sink,
        bodies,
        FakeDriver([Reply("a")], vendor=Vendor.CODEX),
        tmp_path,
        ConsoleConfig(max_delivery_chars=400),
    )
    turn = await host.deliver(m1, 4)
    assert turn is not None
    package = bodies.read_package(turn)
    assert package is not None and package.omitted
    assert str(history_file(tmp_path / "history", c)) in package.text.splitlines()[0]
    assert "long 0" in history_file(tmp_path / "history", c).read_text(encoding="utf-8")
    await host.settle()
    await host.close()


async def test_a_resumed_session_gets_no_pointer(tmp_path: Path) -> None:
    sink, bodies = RunSink(), MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    bodies.write_message(sink.console.post(c, [m1]), StoredMessage(text="one"))
    host = _host(
        sink, bodies, FakeDriver([Reply("a1"), Reply("a2")], vendor=Vendor.CODEX), tmp_path
    )
    assert await host.deliver(m1, 1) is not None
    await host.settle()
    await host.release(m1, ReleaseReason.IDLE)
    bodies.write_message(sink.console.post(c, [m1]), StoredMessage(text="two"))
    turn = await host.deliver(m1, 2)
    assert turn is not None
    await host.settle()
    package = bodies.read_package(turn)
    assert package is not None and ".md" not in package.text
    await host.close()


async def test_a_lost_session_gets_the_pointer_on_its_fresh_replacement(tmp_path: Path) -> None:
    sink, bodies = RunSink(), MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CLAUDE)
    bodies.write_message(sink.console.post(c, [m1]), StoredMessage(text="first message"))
    sink.console.bind(m1, "old-session")
    sink.console.do(ConsoleSessionReleased(member=m1, generation=1, reason=ReleaseReason.IDLE))
    driver = FakeDriver(
        [ExecutionError(category="fatal", raw="gone", resume_failed=True), Reply("recovered")],
        vendor=Vendor.CLAUDE,
    )
    host = _host(sink, bodies, driver, tmp_path)
    failed = await host.deliver(m1, 1)
    assert failed is not None
    await host.settle()
    assert sink.state.console.turns[failed].reason_code is TurnEndReason.RESUME_FAILED
    turn = await host.deliver(m1, 1)
    assert turn is not None
    await host.settle()
    assert sink.state.console.members[m1].generation == 2
    package = bodies.read_package(turn)
    assert package is not None
    assert str(history_file(tmp_path / "history", c)) in package.text.splitlines()[0]
    assert "first message" in package.text
    await host.close()


async def test_a_sealed_blind_answer_enters_the_file_only_once_revealed(tmp_path: Path) -> None:
    sink, bodies = RunSink(), MemoryBodies()
    c = sink.console.conversation()
    m1 = sink.console.member(c, Vendor.CODEX)
    m2 = sink.console.member(c, Vendor.CODEX)
    bodies.write_message(sink.console.post(c, [m1, m2], RoundMode.BLIND), StoredMessage(text="ask"))
    driver = FakeDriver(
        [Reply("SEALED-ONE"), Reply("SEALED-TWO"), Reply("later")], vendor=Vendor.CODEX
    )
    host = _host(sink, bodies, driver, tmp_path)
    file = history_file(tmp_path / "history", c)
    assert await host.deliver(m1, 1) is not None  # m1 answers first: sealed
    await host.settle()
    assert await host.deliver(m2, 1) is not None  # the file is written while it is sealed
    sealed_view = file.read_text(encoding="utf-8")
    assert "ask" in sealed_view and "SEALED" not in sealed_view
    await host.settle()
    assert sink.state.console.conversations[c].rounds[1].sealed is False

    bodies.write_message(sink.console.post(c, [m1]), StoredMessage(text="again"))
    assert await host.deliver(m1, 2) is not None
    await host.settle()
    revealed = file.read_text(encoding="utf-8")
    assert "SEALED-ONE" in revealed and "SEALED-TWO" in revealed
    await host.close()


# ---------------------------------------------------------------------------- the grant


@pytest.mark.parametrize("mode", ["manual", "auto"])
def test_members_read_the_history_folder_without_asking_and_never_write_it(mode: str) -> None:
    grant = member_grant(
        "manual" if mode == "manual" else "auto",
        DelegatePermissionsConfig(),
        home=Path("C:/Users/me"),
        cwd=Path("C:/work/proj"),
        uploads_dir=UPLOADS,
        history_dir=HISTORY,
        orchestra_dirs=(Path("C:/state"),),
    )
    assert HISTORY in grant.read_dirs and UPLOADS in grant.read_dirs
    settings = claude_settings(grant, Path("C:/work/proj"))
    assert settings is not None
    permissions = cast("dict[str, list[str]]", settings["permissions"])
    rule = "//c/state/console/history/**"
    assert f"Read({rule})" in permissions["allow"]
    assert f"Write({rule})" in permissions["deny"] and f"Edit({rule})" in permissions["deny"]


# ---------------------------------------------------------------------------- the dialog


async def test_browser_returns_the_pick_or_none_when_cancelled() -> None:
    assert await FolderBrowser(lambda: "C:\\work").browse() == "C:\\work"
    assert await FolderBrowser(lambda: None).browse() is None


async def test_browser_allows_one_dialog_at_a_time() -> None:
    release = asyncio.Event()
    loop = asyncio.get_running_loop()
    started = asyncio.Event()

    def picker() -> str | None:
        loop.call_soon_threadsafe(started.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=5)
        return "C:\\one"

    browser = FolderBrowser(picker)
    first = asyncio.create_task(browser.browse())
    await started.wait()
    with pytest.raises(FolderPickerBusyError):
        await browser.browse()
    release.set()
    assert await first == "C:\\one"
    assert await FolderBrowser(lambda: "x").browse() == "x"
    assert await browser.browse() == "C:\\one"


def _app(picker: FolderPicker) -> FastAPI:
    app = FastAPI()
    sink = RunSink()
    service = ConsoleService(
        parts=None,  # type: ignore[arg-type]  # the browse route never reads the parts
        streams=ConsoleStreams(),
        state=lambda: sink.state,
        pick_folder=picker,
    )
    register_console_routes(app, "/api/v1", service)
    return app


async def _post(app: FastAPI, headers: dict[str, str] | None = None) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t/api/v1") as client:
        return await client.post(
            "/console/projects:browse", headers=headers or {"X-Orchestra-Entry": "console"}
        )


async def test_route_answers_the_path_null_409_and_unavailable() -> None:
    assert (await _post(_app(lambda: "C:\\proj"))).json() == {"path": "C:\\proj"}
    assert (await _post(_app(lambda: None))).json() == {"path": None}

    def busy() -> str | None:
        raise FolderPickerBusyError("open")

    def broken() -> str | None:
        raise FolderPickerUnavailableError("the folder dialog needs tkinter")

    gone = await _post(_app(broken))
    assert gone.status_code == 503
    assert gone.json()["code"] == "folder_picker_unavailable" and gone.json()["hint"]
    assert (await _post(_app(busy))).status_code == 409


async def test_route_is_only_for_the_console_entry() -> None:
    refused = await _post(_app(lambda: "x"), {"X-Orchestra-Entry": "cli"})
    assert refused.status_code == 403


def test_the_system_dialog_reports_a_missing_tkinter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "tkinter", None)
    with pytest.raises(FolderPickerUnavailableError, match="tkinter"):
        tk_pick_folder()


def test_render_labels_members_with_name_and_id() -> None:
    quote = Quote(message="C-0001.n1", author="C-0001.m1", round=1, excerpt="")
    reply = _public(2, "C-0001.m2", "answer").model_copy(update={"quotes": (quote,)})
    names = {"C-0001.m1": "Claude", "C-0001.m2": "Gemini"}
    text = render_history(
        "C-0001",
        [_public(1, "C-0001.m1", "q"), reply, _public(3, "C-0001.m9", "x")],
        lambda upload: None,
        names,
    )
    assert "### 第 1 轮 · Claude（C-0001.m1） · C-0001.n1" in text  # noqa: RUF001
    assert "### 第 1 轮 · Gemini（C-0001.m2） · C-0001.n2" in text  # noqa: RUF001
    assert "> 引用 C-0001.n1 (Claude（C-0001.m1）)" in text  # noqa: RUF001
    assert "### 第 1 轮 · C-0001.m9 · C-0001.n3" in text
