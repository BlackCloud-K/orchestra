"""The desktop shell follows the console's accent (T-081): tray, window and taskbar icons."""

import json
import logging
import sys
from pathlib import Path
from types import ModuleType

import pytest

from orchestra.desktop import instance
from orchestra.desktop.bridge import ACCENT_NAMES, ConsoleBridge, attach_accent_handler
from orchestra.desktop.launcher import (
    ASSETS_DIR,
    app_icon_path,
    apply_window_icon_when_ready,
    load_tray_image,
    read_accent,
    tray_icon_path,
)


def _write_prefs(project: Path, text: str) -> None:
    (project / ".orchestra").mkdir(parents=True, exist_ok=True)
    (project / ".orchestra" / "console-prefs.json").write_text(text, encoding="utf-8")


@pytest.mark.parametrize("name", ACCENT_NAMES)
def test_every_accent_has_its_icon_files(name: str) -> None:
    assert tray_icon_path(name) == ASSETS_DIR / f"tray-{name}.png"
    assert tray_icon_path(name).is_file()
    assert app_icon_path(name).is_file()
    assert app_icon_path(name).read_bytes()[:4] == b"\x00\x00\x01\x00"  # an .ico file


def test_the_tray_image_is_the_packaged_png() -> None:
    image = load_tray_image("navy")
    assert image.mode == "RGBA"
    assert image.size == (64, 64)
    assert image.tobytes() != load_tray_image("ultramarine").tobytes()


def test_the_launcher_reads_the_accent_from_the_prefs_file(tmp_path: Path) -> None:
    assert read_accent(tmp_path) == "ultramarine"  # no file
    _write_prefs(tmp_path, json.dumps({"accent": "violet"}))
    assert read_accent(tmp_path) == "violet"


@pytest.mark.parametrize("text", ['{"accent": "red"}', '{"accent": 3}', "{}", "not json", "[]"])
def test_unknown_or_unreadable_prefs_fall_back_to_ultramarine(tmp_path: Path, text: str) -> None:
    _write_prefs(tmp_path, text)
    assert read_accent(tmp_path) == "ultramarine"
    assert tray_icon_path("red") == tray_icon_path("ultramarine")
    assert app_icon_path("red") == app_icon_path("ultramarine")


def test_set_accent_only_accepts_the_five_names(caplog: pytest.LogCaptureFixture) -> None:
    seen: list[str] = []
    bridge = ConsoleBridge(token="t", port=1, accent_handler=seen.append)  # noqa: S106
    for name in ACCENT_NAMES:
        bridge.set_accent(name)
    assert seen == list(ACCENT_NAMES)
    seen.clear()
    with caplog.at_level(logging.WARNING):
        bridge.set_accent("red")
        bridge.set_accent(None)
    assert seen == []
    assert caplog.text.count("unknown accent") == 2


def test_set_accent_survives_a_missing_or_failing_handler(
    caplog: pytest.LogCaptureFixture,
) -> None:
    bridge = ConsoleBridge(token="t", port=1)  # noqa: S106
    bridge.set_accent("navy")  # no handler: nothing happens

    def boom(_name: str) -> None:
        raise RuntimeError("tray gone")

    attach_accent_handler(bridge, boom)
    with caplog.at_level(logging.WARNING):
        bridge.set_accent("navy")
    assert "Failed to apply accent navy" in caplog.text


def test_the_window_icon_waits_for_the_window() -> None:
    attempts: list[Path] = []

    def set_icon(_title: str, path: Path) -> bool:
        attempts.append(path)
        return len(attempts) == 3

    slept: list[float] = []
    assert apply_window_icon_when_ready(
        "T", "violet", set_icon=set_icon, sleep_fn=slept.append, delay_s=0.1
    )
    assert attempts == [app_icon_path("violet")] * 3
    assert slept == [0.1, 0.1]
    assert not apply_window_icon_when_ready(
        "T", "violet", attempts=2, set_icon=lambda _t, _p: False, sleep_fn=lambda _s: None
    )


def test_set_window_icon_is_skipped_off_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(instance.sys, "platform", "linux")
    assert instance.set_window_icon("T", Path("x.ico")) is False


class _FakeUser32:
    def __init__(self, *, window: int | None, image: int) -> None:
        self.window = window
        self.image = image
        self.messages: list[tuple[int, int, int, int]] = []

    def GetSystemMetrics(self, _index: int) -> int:  # noqa: N802
        return 16

    def LoadImageW(self, *_args: object) -> int:  # noqa: N802
        return self.image

    def SendMessageW(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:  # noqa: N802
        self.messages.append((hwnd, msg, wparam, lparam))
        return 0


def _fake_win32(monkeypatch: pytest.MonkeyPatch, user32: _FakeUser32) -> None:
    monkeypatch.setattr(instance.sys, "platform", "win32")
    monkeypatch.setattr(instance, "_load_user32", lambda: user32)

    def find_window(_user32: object, _title: str) -> int | None:
        return user32.window

    monkeypatch.setattr(instance, "_find_window", find_window)


def test_set_window_icon_sends_the_small_and_the_big_icon(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user32 = _FakeUser32(window=77, image=555)
    _fake_win32(monkeypatch, user32)
    assert instance.set_window_icon("T", Path("x.ico")) is True
    assert user32.messages == [(77, 0x0080, 0, 555), (77, 0x0080, 1, 555)]


def test_set_window_icon_failures_never_raise(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _fake_win32(monkeypatch, _FakeUser32(window=None, image=1))
    assert instance.set_window_icon("T", Path("x.ico")) is False  # no window yet

    _fake_win32(monkeypatch, _FakeUser32(window=7, image=0))
    with caplog.at_level(logging.WARNING):
        assert instance.set_window_icon("T", Path("x.ico")) is False  # file not loadable
    assert "Could not load the window icon" in caplog.text

    def boom() -> object:
        raise OSError("no user32")

    monkeypatch.setattr(instance, "_load_user32", boom)
    with caplog.at_level(logging.WARNING):
        assert instance.set_window_icon("T", Path("x.ico")) is False
    assert "Failed to set the window icon" in caplog.text


def test_pystray_and_webview_are_not_loaded_by_the_icon_helpers() -> None:
    for mod in ("webview", "pystray"):
        sys.modules.pop(mod, None)
    load_tray_image("ink")
    assert isinstance(sys.modules.get("PIL"), ModuleType)
    assert "webview" not in sys.modules and "pystray" not in sys.modules
