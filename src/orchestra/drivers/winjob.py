"""Windows Job Object wrapper for CLI child processes (EXE-06, NFR-05).

A job created with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`` terminates every member process when
its last handle closes. The OS closes the handle when the kernel process dies for any reason
(including ``TerminateProcess``), so children and grandchildren never outlive the kernel.
Members' descendants join the job automatically.
"""

import ctypes
import logging
import sys
from ctypes import wintypes

logger = logging.getLogger(__name__)

_KILL_ON_JOB_CLOSE = 0x2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001


class JobObjectError(OSError):
    """Raised when a Windows Job Object call fails; the message names the failing step."""


class _BasicJobLimits(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_longlong),
        ("PerJobUserTimeLimit", ctypes.c_longlong),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    ]


class _ExtendedJobLimits(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicJobLimits),
        ("IoInfo", ctypes.c_ulonglong * 6),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class JobObject:
    """A kill-on-close Job Object. One instance serves the whole kernel lifetime.

    On non-Windows platforms the object is inert (``assign`` does nothing); process groups in
    :mod:`orchestra.drivers.process` provide the equivalent guarantee there.
    """

    def __init__(self) -> None:
        self._handle: int | None = None
        if sys.platform != "win32":
            return
        self._kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        k = self._kernel
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k.CreateJobObjectW.restype = wintypes.HANDLE
        k.SetInformationJobObject.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        handle = k.CreateJobObjectW(None, None)
        if not handle:
            raise JobObjectError(
                f"CreateJobObjectW failed (winerror {ctypes.get_last_error()}); "
                "the kernel cannot guarantee child cleanup. Check that the process may create "
                "Job Objects, then restart the kernel."
            )
        limits = _ExtendedJobLimits()
        limits.BasicLimitInformation.LimitFlags = _KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            err = ctypes.get_last_error()
            k.CloseHandle(handle)
            raise JobObjectError(
                f"SetInformationJobObject failed (winerror {err}); "
                "could not enable kill-on-close. Restart the kernel."
            )
        self._handle = int(handle)

    @property
    def active(self) -> bool:
        """True while the job handle is open (always False off Windows)."""
        return self._handle is not None

    def assign(self, pid: int) -> None:
        """Add process ``pid`` (and, implicitly, its future descendants) to the job."""
        if self._handle is None:
            return
        k = self._kernel
        proc = k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)  # noqa: FBT003
        if not proc:
            raise JobObjectError(
                f"OpenProcess({pid}) failed (winerror {ctypes.get_last_error()}); "
                "the child may already have exited. Retry the launch."
            )
        try:
            if not k.AssignProcessToJobObject(self._handle, proc):
                raise JobObjectError(
                    f"AssignProcessToJobObject({pid}) failed "
                    f"(winerror {ctypes.get_last_error()}); the child may already belong to "
                    "an incompatible job. Retry the launch."
                )
        finally:
            k.CloseHandle(proc)

    def close(self) -> None:
        """Close the handle; the OS then terminates every process still in the job."""
        if self._handle is None:
            return
        handle, self._handle = self._handle, None
        self._kernel.CloseHandle(handle)
        logger.debug("job object closed")
