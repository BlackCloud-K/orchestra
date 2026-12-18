"""T-084 (B9): the kernel shows the desktop notifications, once, never for old events."""

import asyncio
from pathlib import Path

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.config import load_configs
from orchestra.kernel.core import Kernel
from orchestra.kernel.desktop_notify import DesktopNotifier, describe
from orchestra.kernel.reducers.core import initial_state
from orchestra.kernel.server import _desktop_notifier  # pyright: ignore[reportPrivateUsage]
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import BrainActor, Event, EventType
from orchestra.schemas.payloads import ToolPermissionRequest

from support import dump_yaml, write_default_configs

ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
STATE = initial_state()


def event(seq: int, type_: EventType, **payload: object) -> Event:
    return Event.model_validate(
        {
            "seq": seq,
            "id": ULID,
            "ts": "2026-12-12T10:00:00+00:00",
            "type": type_,
            "actor": {"kind": "kernel"},
            "payload": payload,
        }
    )


class Shown:
    """A fake sender: what it was asked to show."""

    def __init__(self, *, fail: bool = False) -> None:
        self.items: list[tuple[str, str]] = []
        self.fail = fail

    async def __call__(self, title: str, body: str) -> None:
        self.items.append((title, body))
        if self.fail:
            raise OSError("no toast")


def approval(seq: int) -> Event:
    return event(
        seq,
        EventType.APPROVAL_REQUESTED,
        approval=f"A-{seq:04d}",
        kind="external_op",
        question="ok?",
    )


def test_describe_picks_the_events_that_wait_for_the_user() -> None:
    assert describe(approval(3), STATE) == ("待你审批", "ok?")
    failed = event(4, EventType.TASK_FAILED, task="T-0001", reason="tests red")
    assert describe(failed, STATE) == ("T-0001 失败", "tests red")
    asked = event(5, EventType.TASK_BLOCKED, task="T-0002", questions=["which db?", "x"])
    assert describe(asked, STATE) == ("T-0002 需要你回答", "which db?")
    ended = event(6, EventType.UNATTENDED_ENDED, approval="A-0001", reason="expired")
    assert describe(ended, STATE) == ("早报", "无人值守运行已结束")  # no run in this state
    assert describe(event(7, EventType.TASK_VERIFIED, task="T-0001"), STATE) is None
    assert describe(event(8, EventType.TASK_PROGRESS, task="T-0001"), STATE) is None


async def test_each_new_event_notifies_once() -> None:
    shown = Shown()
    notifier = DesktopNotifier(shown)
    request = approval(3)
    await notifier.on_event(request, STATE)
    await notifier.on_event(request, STATE)  # delivered twice: shown once
    await notifier.on_event(event(4, EventType.TASK_VERIFIED, task="T-0001"), STATE)
    await notifier.drain()
    assert shown.items == [("待你审批", "ok?")]


async def test_events_from_before_the_notifier_never_notify() -> None:
    shown = Shown()
    notifier = DesktopNotifier(shown, first_seq=5)
    await notifier.on_event(approval(5), STATE)  # replayed: it was there at the start
    await notifier.on_event(approval(6), STATE)
    await notifier.drain()
    assert shown.items == [("待你审批", "ok?")]


async def test_a_failing_sender_is_logged_and_does_not_break_the_listener(
    caplog: pytest.LogCaptureFixture,
) -> None:
    shown = Shown(fail=True)
    notifier = DesktopNotifier(shown)
    await notifier.on_event(approval(1), STATE)
    await notifier.on_event(approval(2), STATE)
    await notifier.drain()
    assert len(shown.items) == 2
    assert "was not shown" in caplog.text


async def test_a_slow_sender_does_not_hold_the_event_loop() -> None:
    gate = asyncio.Event()
    started: list[str] = []

    async def slow(title: str, _body: str) -> None:
        started.append(title)
        await gate.wait()

    notifier = DesktopNotifier(slow)
    await asyncio.wait_for(notifier.on_event(approval(1), STATE), 2)  # returns at once
    await asyncio.sleep(0)
    assert started == ["待你审批"]
    gate.set()
    await notifier.drain()


async def test_a_kernel_notifies_for_new_events_and_not_for_the_log_it_replays(
    tmp_path: Path,
) -> None:
    write_default_configs(tmp_path / "cfg")
    configs = load_configs(tmp_path / "cfg")
    project = tmp_path / "p"
    project.mkdir()
    brain = BrainActor(vendor=Vendor.CLAUDE, session="hosted-1")
    card = ToolPermissionRequest(brain=Vendor.CLAUDE, thread="thread-1", tool="Bash", summary="x")

    first = Kernel.open(project, clock=ManualClock())
    try:
        await Commands(first).request_tool_permission(card, "old question", actor=brain)
    finally:
        await first.close()

    kernel = Kernel.open(project, clock=ManualClock())  # replays the log: the old card is there
    try:
        shown = Shown()
        notifier = _desktop_notifier(kernel, configs, shown)
        assert notifier is not None
        await Commands(kernel).request_tool_permission(card, "new question", actor=brain)
        await notifier.drain()
        assert shown.items == [("待你审批", "new question")]
        assert _desktop_notifier(kernel, configs, None) is None
    finally:
        await kernel.close()


async def test_the_config_can_switch_notifications_off(tmp_path: Path) -> None:
    data, _ = write_default_configs(tmp_path / "cfg")
    assert load_configs(tmp_path / "cfg").global_config.notifications.desktop is True
    assert "notifications" not in data  # an old config.yaml loads with the default
    data["notifications"] = {"desktop": False}
    dump_yaml(tmp_path / "cfg" / "config.yaml", data)
    configs = load_configs(tmp_path / "cfg")
    project = tmp_path / "p"
    project.mkdir()
    kernel = Kernel.open(project, clock=ManualClock())
    try:
        assert _desktop_notifier(kernel, configs, Shown()) is None
    finally:
        await kernel.close()


def test_the_console_page_no_longer_sends_notifications_itself() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static" / "js"
    for script in root.glob("*.js"):
        text = script.read_text(encoding="utf-8")
        assert "bridge.notify" not in text, f"{script.name} still notifies by itself"
        assert "notify(seq" not in text, f"{script.name} still notifies by itself"


@pytest.mark.parametrize(
    ("args", "env", "real"),
    [([], False, True), (["--fake-drivers"], False, False), ([], True, False)],
)
def test_serve_hands_over_the_real_sender_only_when_it_should(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, args: list[str], env: bool, real: bool
) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from orchestra.cli.main import app  # noqa: PLC0415
    from orchestra.kernel import server as kernel_server  # noqa: PLC0415
    from orchestra.kernel.desktop_notify import (  # noqa: PLC0415
        NO_DESKTOP_NOTIFY_ENV,
        windows_toast_sender,
    )

    seen: list[object] = []

    def fake_serve(_project: Path, **kwargs: object) -> None:
        seen.append(kwargs["notify_sender"])

    monkeypatch.setattr(kernel_server, "serve", fake_serve)
    monkeypatch.delenv(NO_DESKTOP_NOTIFY_ENV, raising=False)
    if env:
        monkeypatch.setenv(NO_DESKTOP_NOTIFY_ENV, "1")
    result = CliRunner().invoke(
        app, ["serve", str(tmp_path), "--config-dir", str(tmp_path / "c"), *args]
    )
    assert result.exit_code == 0, result.output
    assert seen == [windows_toast_sender if real else None]
