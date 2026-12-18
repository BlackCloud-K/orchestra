"""Desktop notifications sent by the kernel (T-084, B9).

The kernel tells the user, with a Windows toast, what waits for them: an approval, a work order
that failed or asks, the morning report of an unattended run. It does so whether or not a console
window is open (before T-084 the console's own JavaScript did it, only while it was open).

The kernel subscribes :class:`DesktopNotifier` to its events, so an event is only ever seen once,
as it is committed: the events replayed when the kernel starts never reach it. Sending happens in
a background task and never blocks the event loop; a failure is logged and nothing else. The
sender is injected: only ``orchestra serve`` builds the real one (:func:`windows_toast_sender`),
so tests and ``--fake`` runs never show a toast.
"""

import asyncio
import base64
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable

from orchestra.drivers.process import NO_WINDOW
from orchestra.kernel.morning_report import morning_report
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.payloads import (
    ApprovalRequested,
    TaskBlocked,
    TaskFailed,
    UnattendedEnded,
)

log = logging.getLogger(__name__)

Sender = Callable[[str, str], Awaitable[None]]
"""``(title, body)``: shows one notification; may raise, the notifier logs it."""

NO_DESKTOP_NOTIFY_ENV = "ORCHESTRA_NO_DESKTOP_NOTIFY"
"""Set (to anything) in a kernel's environment, ``orchestra serve`` sends no notification. The
tests' sandboxes set it, so no test run shows a toast."""
MAX_BODY = 200
SEND_TIMEOUT_SECONDS = 20.0
POWERSHELL_APP_ID = (
    "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"
)
"""The identity a toast of a plain PowerShell process is shown under (it needs no installed
app or Start-menu shortcut)."""

_TOAST_SCRIPT = "\n".join(
    (
        "$ErrorActionPreference = 'Stop'",
        "[void][Windows.UI.Notifications.ToastNotificationManager,"
        " Windows.UI.Notifications, ContentType = WindowsRuntime]",
        "[void][Windows.Data.Xml.Dom.XmlDocument,"
        " Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime]",
        "$title = [System.Security.SecurityElement]::Escape($env:ORCHESTRA_TOAST_TITLE)",
        "$body = [System.Security.SecurityElement]::Escape($env:ORCHESTRA_TOAST_BODY)",
        "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument",
        "$xml.LoadXml(\"<toast><visual><binding template='ToastGeneric'>"
        '<text>$title</text><text>$body</text></binding></visual></toast>")',
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $xml",
        "[Windows.UI.Notifications.ToastNotificationManager]::"
        "CreateToastNotifier($env:ORCHESTRA_TOAST_APP).Show($toast)",
    )
)


def describe(event: Event, state: KernelState) -> tuple[str, str] | None:
    """The notification ``(title, body)`` for ``event``, or ``None`` when it needs none: an
    approval waiting for the user, a work order that failed or asks a question, the end of an
    unattended run (its morning report)."""
    match event.type:
        case EventType.APPROVAL_REQUESTED:
            asked = ApprovalRequested.model_validate(event.payload)
            return "待你审批", asked.question
        case EventType.TASK_FAILED:
            failed = TaskFailed.model_validate(event.payload)
            return f"{failed.task} 失败", failed.reason
        case EventType.TASK_BLOCKED:
            blocked = TaskBlocked.model_validate(event.payload)
            return f"{blocked.task} 需要你回答", blocked.questions[0]
        case EventType.UNATTENDED_ENDED:
            ended = UnattendedEnded.model_validate(event.payload)
            run = state.unattended
            text = (
                morning_report(run, ended, state)
                if run is not None and run.approval == ended.approval
                else ""
            )
            first = next((line.strip() for line in text.splitlines() if line.strip()), "")
            return "早报", first or "无人值守运行已结束"
        case _:
            return None


def _clip(text: str) -> str:
    one_line = " ".join(text.split())
    return one_line if len(one_line) <= MAX_BODY else one_line[: MAX_BODY - 1] + "…"


class DesktopNotifier:
    """Kernel listener that turns the events above into notifications through ``send``."""

    def __init__(self, send: Sender, *, first_seq: int = 0) -> None:
        self._send = send
        self._first_seq = first_seq
        """Events up to this seq were there before the notifier: they never notify."""
        self._seen: set[int] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def on_event(self, event: Event, state: KernelState) -> None:
        if event.seq <= self._first_seq or event.seq in self._seen:
            return
        found = describe(event, state)
        if found is None:
            return
        self._seen.add(event.seq)
        title, body = found
        task = asyncio.create_task(self._deliver(title, _clip(body)))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _deliver(self, title: str, body: str) -> None:
        try:
            await self._send(title, body)
        except Exception:
            log.warning("desktop notification %r was not shown", title, exc_info=True)

    async def drain(self) -> None:
        """Wait for the notifications still being sent (on shutdown and in tests)."""
        while self._tasks:
            await asyncio.gather(*tuple(self._tasks), return_exceptions=True)


def _show_toast(title: str, body: str) -> None:
    encoded = base64.b64encode(_TOAST_SCRIPT.encode("utf-16-le")).decode("ascii")
    env = {
        **os.environ,
        "ORCHESTRA_TOAST_TITLE": title,
        "ORCHESTRA_TOAST_BODY": body,
        "ORCHESTRA_TOAST_APP": POWERSHELL_APP_ID,
    }
    exe = shutil.which("powershell.exe")
    if exe is None:
        raise OSError("powershell.exe was not found on PATH, so no notification can be shown")
    done = subprocess.run(  # noqa: S603 - a fixed command; the text travels in the environment
        [
            exe,
            "-NoProfile",
            "-NonInteractive",
            "-WindowStyle",
            "Hidden",
            "-ExecutionPolicy",
            "Bypass",
            "-EncodedCommand",
            encoded,
        ],
        env=env,
        capture_output=True,
        creationflags=NO_WINDOW,
        timeout=SEND_TIMEOUT_SECONDS,
        check=False,
    )
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise OSError(f"powershell exited with {done.returncode}: {detail}")


async def windows_toast_sender(title: str, body: str) -> None:
    """Show a Windows toast through PowerShell's WinRT toast API, in a background process (no
    dependency, no console window). Where that is not available this does nothing."""
    if sys.platform != "win32":
        log.debug("no desktop notifications on this platform: %s", title)
        return
    await asyncio.to_thread(_show_toast, title, body)
