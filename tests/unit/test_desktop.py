"""Unit tests for the desktop shell, single-instance guard, and JS bridge (WP4.1, WP4.9)."""

from __future__ import annotations

import importlib
import json
import logging
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from orchestra.desktop.bridge import ConsoleBridge, attach_notifier
from orchestra.desktop.instance import acquire_single_instance, project_key
from orchestra.desktop.launcher import (
    ConsoleError,
    KernelEndpoint,
    resolve_or_start_kernel,
    run_console,
    stop_started_kernel,
)


def _write_kernel_files(
    config_dir: Path, project: Path, *, port: int = 18080, pid: int = 4321
) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    info = {
        "port": port,
        "pid": pid,
        "project": str(project.resolve()),
        "started_at": datetime.now(UTC).isoformat(),
    }
    (config_dir / "kernel.json").write_text(json.dumps(info), encoding="utf-8")
    (config_dir / "token").write_text("secret-token-123\n", encoding="utf-8")


class _FakeProc:
    def __init__(self, *, pid: int = 9999, returncode: int | None = None) -> None:
        self.pid = pid
        self.returncode = returncode
        self.terminated = False
        self.killed = False
        self.wait_calls = 0

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = 0

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    def wait(self, timeout: float | None = None) -> int:
        self.wait_calls += 1
        if self.returncode is None:
            raise subprocess.TimeoutExpired(cmd="serve", timeout=timeout or 1.0)
        return self.returncode


def test_lazy_imports_do_not_load_webview_or_pystray() -> None:
    # Remove if previously loaded in this process, then import cli.main and desktop.launcher
    for mod in ("webview", "pystray"):
        sys.modules.pop(mod, None)
    importlib.import_module("orchestra.cli.main")
    importlib.import_module("orchestra.desktop.launcher")

    assert "webview" not in sys.modules
    assert "pystray" not in sys.modules


def test_single_instance_mutex_per_project(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()

    guard_a1 = acquire_single_instance(proj_a)
    assert guard_a1 is not None
    try:
        if sys.platform == "win32":
            assert acquire_single_instance(proj_a) is None
        guard_b = acquire_single_instance(proj_b)
        assert guard_b is not None
        guard_b.release()
    finally:
        guard_a1.release()

    guard_a2 = acquire_single_instance(proj_a)
    assert guard_a2 is not None
    guard_a2.release()


def test_project_key_is_8_hex_chars(tmp_path: Path) -> None:
    key = project_key(tmp_path)
    assert len(key) == 8
    assert all(ch in "0123456789abcdef" for ch in key)


def test_resolve_attaches_to_existing_healthy_kernel(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    cfg = tmp_path / "cfg"
    _write_kernel_files(cfg, project, port=19100, pid=2222)

    spawned = False

    def fail_spawn(_p: Path, _c: Path) -> Any:
        nonlocal spawned
        spawned = True
        raise AssertionError("should not spawn when healthy kernel exists")

    endpoint = resolve_or_start_kernel(
        project,
        cfg,
        health_check=lambda p: p == 19100,
        pid_alive=lambda pid: pid == 2222,
        spawn_fn=fail_spawn,
    )
    assert not spawned
    assert endpoint.port == 19100
    assert endpoint.token == "secret-token-123"  # noqa: S105
    assert endpoint.started_proc is None


def test_resolve_starts_new_kernel_when_stale_or_missing(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    cfg = tmp_path / "cfg"
    # Stale kernel.json with dead pid
    _write_kernel_files(cfg, project, port=19100, pid=1111)

    proc = _FakeProc(pid=5555)
    polls = 0

    def fake_spawn(p: Path, c: Path) -> Any:
        assert p == project
        assert c == cfg
        return proc

    def fake_pid_alive(pid: int) -> bool:
        return pid == 5555

    def fake_health(port: int) -> bool:
        return port == 19200

    def fake_sleep(_sec: float) -> None:
        nonlocal polls
        polls += 1
        if polls == 2:
            _write_kernel_files(cfg, project, port=19200, pid=5555)

    clock = iter([0.0, 0.1, 0.2, 0.3, 0.4])
    endpoint = resolve_or_start_kernel(
        project,
        cfg,
        timeout_s=5.0,
        health_check=fake_health,
        pid_alive=fake_pid_alive,
        spawn_fn=fake_spawn,
        sleep_fn=fake_sleep,
        monotonic_fn=lambda: next(clock),
    )
    assert endpoint.port == 19200
    assert endpoint.token == "secret-token-123"  # noqa: S105
    assert endpoint.started_proc is proc


def test_resolve_raises_when_spawned_process_exits_early(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    cfg = tmp_path / "cfg"
    proc = _FakeProc(returncode=1)

    clock = iter([0.0, 0.1])
    with pytest.raises(ConsoleError) as exc_info:
        resolve_or_start_kernel(
            project,
            cfg,
            timeout_s=5.0,
            health_check=lambda _p: False,
            pid_alive=lambda _pid: False,
            spawn_fn=lambda _p, _c: proc,
            sleep_fn=lambda _s: None,
            monotonic_fn=lambda: next(clock),
        )
    assert "退出码 1" in exc_info.value.reason
    assert exc_info.value.hint


def test_resolve_times_out_and_stops_spawned_kernel(tmp_path: Path) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    cfg = tmp_path / "cfg"
    proc = _FakeProc()

    clock = iter([0.0, 0.5, 1.5])
    with pytest.raises(ConsoleError) as exc_info:
        resolve_or_start_kernel(
            project,
            cfg,
            timeout_s=1.0,
            health_check=lambda _p: False,
            pid_alive=lambda _pid: False,
            spawn_fn=lambda _p, _c: proc,
            sleep_fn=lambda _s: None,
            monotonic_fn=lambda: next(clock),
        )
    assert "超时" in exc_info.value.reason
    assert proc.terminated


def test_resolve_allows_different_running_project_in_same_config_dir(tmp_path: Path) -> None:
    proj_a = tmp_path / "proj-a"
    proj_b = tmp_path / "proj-b"
    proj_a.mkdir()
    proj_b.mkdir()
    cfg = tmp_path / "cfg"
    _write_kernel_files(cfg, proj_a, port=19100, pid=2222)
    proc = _FakeProc()

    def spawn(_proj: Path, _cfg: Path) -> _FakeProc:
        _write_kernel_files(cfg, proj_b, port=19200, pid=3333)
        return proc

    endpoint = resolve_or_start_kernel(
        proj_b,
        cfg,
        spawn_fn=spawn,
        health_check=lambda p: p in (19100, 19200),
        pid_alive=lambda pid: pid in (2222, 3333),
        sleep_fn=lambda _s: None,
    )
    assert endpoint.port == 19200
    assert endpoint.started_proc is proc


def test_stop_started_kernel_only_stops_owned_process() -> None:
    # None -> no-op
    stop_started_kernel(None)

    # Normal terminate
    proc = _FakeProc()
    stop_started_kernel(proc)
    assert proc.terminated
    assert not proc.killed

    # Timeout on terminate -> kill
    class _StubbornProc(_FakeProc):
        def terminate(self) -> None:
            self.terminated = True

    stubborn = _StubbornProc()
    stop_started_kernel(stubborn, timeout_s=0.01)
    assert stubborn.terminated
    assert stubborn.killed


def test_console_bridge_methods_and_error_isolation(caplog: pytest.LogCaptureFixture) -> None:
    sent: list[tuple[str, str]] = []
    bridge = ConsoleBridge(
        token="tok-xyz",  # noqa: S106
        port=18888,
        notifier=lambda title, body: sent.append((title, body)),
        page_url=lambda: "http://127.0.0.1:18888/",
    )
    assert bridge.get_token() == "tok-xyz"
    assert bridge.get_port() == 18888

    bridge.notify("审批请求", "请确认 A-0001")
    assert sent == [("审批请求", "请确认 A-0001")]

    # Failing notifier must log and NOT raise to JS
    def boom(_title: str, _body: str) -> None:
        raise RuntimeError("tray unavailable")

    attach_notifier(bridge, boom)
    with caplog.at_level(logging.WARNING):
        bridge.notify("失败", "内容")
    assert "Failed to send Windows notification" in caplog.text

    # No notifier attached must also not raise
    attach_notifier(bridge, None)
    with caplog.at_level(logging.WARNING):
        bridge.notify("无托盘", "内容")
    assert "no notifier attached" in caplog.text


def _install_fake_ui(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    created_windows: list[dict[str, Any]] = []
    tray_events: dict[str, Any] = {"stopped": False, "notified": [], "menu_labels": []}

    class _Hook:
        def __init__(self) -> None:
            self.handlers: list[Any] = []

        def __iadd__(self, fn: Any) -> _Hook:
            self.handlers.append(fn)
            return self

    class _FakeEvents:
        def __init__(self) -> None:
            self.closing = _Hook()

    class _FakeWindow:
        def __init__(self, title: str, url: str, js_api: Any, width: int, height: int) -> None:
            self.title = title
            self.url = url
            self.js_api = js_api
            self.width = width
            self.height = height
            self.events = _FakeEvents()
            self.hidden = False
            self.shown = False
            self.destroyed = False
            self.current_url: str | None = url

        def get_current_url(self) -> str | None:
            return self.current_url

        def hide(self) -> None:
            self.hidden = True

        def show(self) -> None:
            self.shown = True

        def destroy(self) -> None:
            self.destroyed = True

    fake_webview = ModuleType("webview")
    webview_settings: dict[str, object] = {"ALLOW_DOWNLOADS": False}
    monkeypatch.setattr(fake_webview, "settings", webview_settings, raising=False)
    tray_events["webview_settings"] = webview_settings

    def fake_create_window(
        title: str,
        url: str,
        *,
        js_api: Any = None,
        width: int = 800,
        height: int = 600,
        text_select: bool = False,
    ) -> _FakeWindow:
        win = _FakeWindow(title, url, js_api, width, height)
        created_windows.append(
            {"win": win, "url": url, "js_api": js_api, "text_select": text_select}
        )
        return win

    def fake_start(**_kw: Any) -> None:
        win = created_windows[0]["win"]
        url_after_check = win.current_url
        assert win.events.closing.handlers[0]() is False
        assert win.hidden
        win.js_api.notify("标题", "正文")
        tray_events["token_on_kernel_page"] = win.js_api.get_token()
        win.current_url = "https://example.com/somewhere"
        tray_events["token_on_other_page"] = win.js_api.get_token()
        win.current_url = url_after_check
        exit_item = tray_events["menu_items"][1]
        exit_item.action(tray_events["icon"], exit_item)

    monkeypatch.setattr(fake_webview, "create_window", fake_create_window, raising=False)
    monkeypatch.setattr(fake_webview, "start", fake_start, raising=False)

    class _FakeMenuItem:
        def __init__(self, text: str, action: Any, *, default: bool = False) -> None:
            self.text = text
            self.action = action
            self.default = default

    class _FakeMenu:
        def __init__(self, *items: _FakeMenuItem) -> None:
            self.items = items

    class _FakeIcon:
        def __init__(self, name: str, image: Any, title: str, menu: _FakeMenu) -> None:
            self.name = name
            self.image = image
            self.title = title
            self.menu = menu
            tray_events["icon"] = self
            tray_events["menu_items"] = menu.items
            tray_events["menu_labels"] = [item.text for item in menu.items]

        def run(self) -> None:
            return None

        def stop(self) -> None:
            tray_events["stopped"] = True

        def notify(self, message: str, title: str | None = None) -> None:
            tray_events["notified"].append((title, message))

    fake_pystray = ModuleType("pystray")
    monkeypatch.setattr(fake_pystray, "Icon", _FakeIcon, raising=False)
    monkeypatch.setattr(fake_pystray, "Menu", _FakeMenu, raising=False)
    monkeypatch.setattr(fake_pystray, "MenuItem", _FakeMenuItem, raising=False)

    monkeypatch.setitem(sys.modules, "webview", fake_webview)
    monkeypatch.setitem(sys.modules, "pystray", fake_pystray)
    return created_windows, tray_events


def test_run_console_first_instance_window_and_tray(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    cfg = tmp_path / "cfg"
    _write_kernel_files(cfg, project, port=19300, pid=3333)
    created_windows, tray_events = _install_fake_ui(monkeypatch)

    started_proc = _FakeProc(pid=7777)

    def _fake_resolve(_p: Path, _c: Path) -> KernelEndpoint:
        return KernelEndpoint(
            port=19300,
            token="tok-abc",  # noqa: S106
            started_proc=started_proc,
        )

    monkeypatch.setattr("orchestra.desktop.launcher.resolve_or_start_kernel", _fake_resolve)

    rc = run_console(project=project, config_dir=cfg)
    assert rc == 0
    assert len(created_windows) == 1
    assert created_windows[0]["url"] == "http://127.0.0.1:19300/?desktop=1"
    assert "tok-abc" not in created_windows[0]["url"]
    assert created_windows[0]["js_api"].get_token() == "tok-abc"
    assert created_windows[0]["js_api"].get_port() == 19300
    # pywebview defaults to text_select=False, which made console text unselectable.
    assert created_windows[0]["text_select"] is True
    assert tray_events["webview_settings"]["ALLOW_DOWNLOADS"] is True
    assert tray_events["token_on_kernel_page"] == "tok-abc"  # noqa: S105
    assert tray_events["token_on_other_page"] == ""
    assert tray_events["menu_labels"] == ["打开", "退出"]
    assert tray_events["notified"] == [("标题", "正文")]
    assert tray_events["stopped"]
    assert started_proc.terminated


def test_run_console_second_instance_activates_existing_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project = tmp_path / "proj"
    project.mkdir()
    cfg = tmp_path / "cfg"
    created_windows, _ = _install_fake_ui(monkeypatch)

    activated: list[str] = []

    def _fake_no_guard(_p: Path) -> None:
        return None

    def _fake_activate(title: str) -> bool:
        activated.append(title)
        return True

    monkeypatch.setattr("orchestra.desktop.launcher.acquire_single_instance", _fake_no_guard)
    monkeypatch.setattr("orchestra.desktop.launcher.bring_window_to_front", _fake_activate)
    rc = run_console(project=project, config_dir=cfg)
    assert rc == 0
    assert len(activated) == 1
    assert created_windows == []


@pytest.mark.parametrize(
    "url",
    [
        None,
        "https://example.com/",
        "http://127.0.0.1:9999/",  # another port
        "http://localhost:18888/",  # not the exact host
        "https://127.0.0.1:18888/",  # not plain http
        "http://127.0.0.1.evil.test:18888/",
        "http://user@evil.test:18888/",
        "file:///C:/page.html",
        "not a url",
    ],
)
def test_get_token_is_refused_outside_the_kernel_origin(url: str | None) -> None:
    bridge = ConsoleBridge(token="tok", port=18888, page_url=lambda: url)  # noqa: S106
    assert bridge.get_token() == ""


def test_get_token_is_withheld_without_a_page_source_or_when_it_fails() -> None:
    assert ConsoleBridge(token="tok", port=1).get_token() == ""  # noqa: S106

    def broken() -> str | None:
        raise RuntimeError("window is gone")

    assert ConsoleBridge(token="tok", port=1, page_url=broken).get_token() == ""  # noqa: S106


def test_long_notifications_are_clipped_before_sending() -> None:
    bridge = ConsoleBridge(token="tok-test", port=1)  # noqa: S106
    sent: list[tuple[str, str]] = []
    attach_notifier(bridge, lambda title, body: sent.append((title, body)))
    bridge.notify("T" * 200, "b" * 330)
    title, body = sent[0]
    assert len(title) == 63 and title.endswith("\u2026")
    assert len(body) == 255 and body.endswith("\u2026")
    bridge.notify("short", "ok")
    assert sent[1] == ("short", "ok")


def test_run_console_uses_the_saved_accent_and_set_accent_swaps_the_icons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-081: the tray icon starts in the saved accent; the page's set_accent swaps it live."""
    from orchestra.desktop.launcher import app_icon_path, load_tray_image  # noqa: PLC0415

    project = tmp_path / "proj"
    (project / ".orchestra").mkdir(parents=True)
    (project / ".orchestra" / "console-prefs.json").write_text(
        json.dumps({"accent": "ink"}), encoding="utf-8"
    )
    windows, events = _install_fake_ui(monkeypatch)
    icon_calls: list[Path] = []

    def fake_set_window_icon(_title: str, path: Path) -> bool:
        icon_calls.append(path)
        return True

    def fake_resolve(_p: Path, _c: Path) -> KernelEndpoint:
        return KernelEndpoint(port=19400, token="tok", started_proc=None)  # noqa: S106

    monkeypatch.setattr("orchestra.desktop.launcher.set_window_icon", fake_set_window_icon)
    monkeypatch.setattr("orchestra.desktop.launcher.resolve_or_start_kernel", fake_resolve)
    seen: dict[str, Any] = {}
    fake_webview = sys.modules["webview"]
    original_start = fake_webview.start  # type: ignore[attr-defined]

    def start(**kw: Any) -> None:
        api = windows[0]["win"].js_api
        seen["first"] = events["icon"].image
        api.set_accent("navy")
        seen["navy"] = events["icon"].icon
        api.set_accent("red")  # not an accent: ignored
        seen["after_red"] = events["icon"].icon
        seen["func"] = kw.get("func")
        original_start(**kw)

    monkeypatch.setattr(fake_webview, "start", start)
    assert run_console(project=project, config_dir=tmp_path / "cfg") == 0

    assert seen["first"].tobytes() == load_tray_image("ink").tobytes()
    assert seen["navy"].tobytes() == load_tray_image("navy").tobytes()
    assert seen["after_red"] is seen["navy"]
    assert icon_calls == [app_icon_path("navy")]
    assert callable(seen["func"])  # sets the window icon once the window exists
