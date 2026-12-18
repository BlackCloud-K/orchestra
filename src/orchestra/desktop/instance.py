"""Single-instance mutex, process liveness check, and window activation (CON-01)."""

from __future__ import annotations

import ctypes
import hashlib
import logging
import os
import sys
from ctypes import wintypes
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_ERROR_ALREADY_EXISTS = 183
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_STILL_ACTIVE = 259
_SW_SHOW = 5
_SW_RESTORE = 9
_WM_SETICON = 0x0080
_ICON_SMALL = 0
_ICON_BIG = 1
_IMAGE_ICON = 1
_LR_LOADFROMFILE = 0x0010
_SM_CXICON = 11
_SM_CYICON = 12
_SM_CXSMICON = 49
_SM_CYSMICON = 50


def project_key(project: Path) -> str:
    """Return the 8-character hex project key matching ``gitops.py``."""
    resolved = str(project.resolve())
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:8]


def window_title_for(project: Path) -> str:
    """Return the deterministic desktop window title for ``project``."""
    return f"Orchestra — {project.resolve().name} [{project_key(project)}]"


def _is_win32_pid_alive(pid: int) -> bool:
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, 0, pid)
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        ok = bool(kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)))
        return ok and int(exit_code.value) == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _is_posix_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def is_pid_alive(pid: int) -> bool:
    """Return whether OS process ``pid`` is still running."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _is_win32_pid_alive(pid)
    return _is_posix_pid_alive(pid)


class SingleInstanceGuard:
    """Holds the OS single-instance lock for a project's console."""

    def __init__(self, name: str, handle: int | None = None) -> None:
        self.name = name
        self._handle = handle

    def release(self) -> None:
        """Release the underlying OS handle if held."""
        if self._handle is not None and sys.platform == "win32":
            try:
                ctypes.windll.kernel32.CloseHandle(self._handle)
            except Exception:
                logger.debug("Failed to close mutex handle %s", self.name, exc_info=True)
            finally:
                self._handle = None


def acquire_single_instance(project: Path) -> SingleInstanceGuard | None:
    """Acquire a per-project single-instance mutex.

    Returns a :class:`SingleInstanceGuard` when this process is the primary instance, or
    ``None`` when another console instance for the same project is already running.
    """
    name = f"Local\\Orchestra_Console_{project_key(project)}"
    if sys.platform != "win32":
        return SingleInstanceGuard(name=name, handle=None)

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, 1, name)
    if not handle:
        logger.warning("CreateMutexW failed for %s; proceeding without mutex", name)
        return SingleInstanceGuard(name=name, handle=None)

    if kernel32.GetLastError() == _ERROR_ALREADY_EXISTS:
        kernel32.CloseHandle(handle)
        return None
    return SingleInstanceGuard(name=name, handle=int(handle))


def _load_user32() -> Any:
    """A private ``user32`` with 64-bit safe signatures for the icon calls."""
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE,
        wintypes.LPCWSTR,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.SendMessageW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    return user32


def _find_window(user32: Any, title: str) -> int | None:
    """The handle of the first top-level window titled exactly ``title``, or ``None``."""
    found: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)
    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        if buf.value == title:
            found.append(hwnd)
            return False
        return True

    user32.EnumWindows(_enum_cb, 0)
    return found[0] if found else None


def set_window_icon(title: str, icon_path: Path) -> bool:
    """Give the window titled ``title`` the icon in ``icon_path`` (title bar and taskbar).

    Best effort: returns ``False`` (and logs) when the window is not there yet, the file cannot be
    loaded, or the platform is not Windows. It never raises, so a failure cannot stop the window.
    """
    if sys.platform != "win32":
        return False
    try:
        user32 = _load_user32()
        hwnd = _find_window(user32, title)
        if hwnd is None:
            logger.debug("No window titled %r to set the icon on yet", title)
            return False
        for kind, metric_x, metric_y in (
            (_ICON_SMALL, _SM_CXSMICON, _SM_CYSMICON),
            (_ICON_BIG, _SM_CXICON, _SM_CYICON),
        ):
            handle = user32.LoadImageW(
                None,
                str(icon_path),
                _IMAGE_ICON,
                user32.GetSystemMetrics(metric_x),
                user32.GetSystemMetrics(metric_y),
                _LR_LOADFROMFILE,
            )
            if not handle:
                logger.warning("Could not load the window icon %s", icon_path)
                return False
            user32.SendMessageW(hwnd, _WM_SETICON, kind, handle)
    except Exception:
        logger.warning("Failed to set the window icon from %s", icon_path, exc_info=True)
        return False
    return True


def bring_window_to_front(title: str) -> bool:
    """Find an existing window whose title matches ``title`` and bring it to the foreground."""
    if sys.platform != "win32":
        return False
    try:
        user32 = ctypes.windll.user32
        hwnd = _find_window(user32, title)
        if hwnd is None:
            return False
        user32.ShowWindow(hwnd, _SW_SHOW)
        user32.ShowWindow(hwnd, _SW_RESTORE)
        user32.SetForegroundWindow(hwnd)
    except Exception:
        logger.debug("Failed to activate existing window %r", title, exc_info=True)
        return False
    else:
        return True
