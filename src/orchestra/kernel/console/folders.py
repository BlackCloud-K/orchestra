"""The native folder picker behind ``POST /console/projects:browse`` (T-164).

The dialog opens in the service process (the page only has a path box), on a worker thread so
the event loop keeps running. One dialog at a time. The picker is a plain function so tests
inject a fake one and never open a window.
"""

import asyncio
import logging
from collections.abc import Callable
from pathlib import Path

logger = logging.getLogger(__name__)

FolderPicker = Callable[[], str | None]
"""Blocks until the user chooses; the folder, or ``None`` when cancelled. Raises
:class:`FolderPickerUnavailableError` when no dialog can be shown."""

DIALOG_TITLE = "选择项目文件夹"


class FolderPickerUnavailableError(Exception):
    """No folder dialog can be shown here; the message is the reason (the route adds the hint)."""


class FolderPickerBusyError(Exception):
    """A folder dialog is already open."""


def tk_pick_folder() -> str | None:
    """Show a topmost system folder dialog (``tkinter``) and return the chosen path."""
    try:
        import tkinter  # noqa: PLC0415 - optional: absent in some Python builds
        from tkinter import filedialog  # noqa: PLC0415
    except ImportError as exc:
        raise FolderPickerUnavailableError(
            f"the folder dialog needs tkinter, which this Python lacks ({exc})"
        ) from exc
    try:
        root = tkinter.Tk()
    except tkinter.TclError as exc:
        raise FolderPickerUnavailableError(f"the folder dialog could not start ({exc})") from exc
    try:
        root.withdraw()
        root.tk.call("wm", "attributes", ".", "-topmost", 1)  # "." is the root window
        chosen = filedialog.askdirectory(parent=root, title=DIALOG_TITLE, mustexist=True)
    finally:
        root.destroy()
    return str(Path(str(chosen))) if chosen else None


class FolderBrowser:
    """Runs a :class:`FolderPicker` off the event loop, one dialog at a time."""

    def __init__(self, picker: FolderPicker | None = None) -> None:
        self._picker: FolderPicker = picker if picker is not None else tk_pick_folder
        self._busy = False

    async def browse(self) -> str | None:
        if self._busy:
            raise FolderPickerBusyError(
                "a folder dialog is already open. Finish or close it, then try again"
            )
        self._busy = True
        try:
            return await asyncio.to_thread(self._picker)
        finally:
            self._busy = False
