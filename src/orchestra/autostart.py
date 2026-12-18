"""Login autostart of the personal service for the current user only (T-092, COOP-21).

The mechanism is one value under ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\Run``:
current-user scope, no administrator rights, no scheduled task, service or WMI, and removable
exactly (one named value). The Startup folder would need a shortcut (``.lnk``, a COM call) or a
script that opens a console window; the Run value starts ``pythonw.exe`` directly, so no window
appears. Everything goes through :class:`AutostartStore` so tests use a fake, never the real
registry.
"""

import sys
from pathlib import Path
from typing import Protocol

AUTOSTART_NAME = "OrchestraPersonalService"
"""The name of the Run value Orchestra writes; it touches no other value."""

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_KEY_DISPLAY = "HKCU\\" + RUN_KEY

_CLI_BOOT = "from orchestra.cli.main import app; app()"


class AutostartError(Exception):
    """Autostart cannot be read or changed; the text says why and what to do."""

    def __init__(self, reason: str, hint: str) -> None:
        self.reason = reason
        self.hint = hint
        super().__init__(f"{reason}. 建议: {hint}")


class AutostartStore(Protocol):
    """Where a current-user login command lives (the HKCU Run key, or a fake in tests)."""

    @property
    def location(self) -> str: ...

    def read(self, name: str) -> str | None: ...

    def write(self, name: str, value: str) -> None: ...

    def delete(self, name: str) -> None: ...


class RunKeyStore:
    """The real ``HKCU\\...\\Run`` key (Windows only)."""

    @property
    def location(self) -> str:
        return RUN_KEY_DISPLAY

    def read(self, name: str) -> str | None:
        if sys.platform != "win32":
            return None
        import winreg  # noqa: PLC0415 - Windows only

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
                value, _kind = winreg.QueryValueEx(key, name)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise AutostartError(
                f"无法读取 {RUN_KEY_DISPLAY}\\{name}: {exc}", "检查当前用户的注册表权限"
            ) from exc
        return str(value)

    def write(self, name: str, value: str) -> None:
        if sys.platform != "win32":
            raise AutostartError("登录自启目前只支持 Windows", "在其他系统上用系统自带的方式启动")
        import winreg  # noqa: PLC0415 - Windows only

        try:
            with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE
            ) as key:
                winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
        except OSError as exc:
            raise AutostartError(
                f"无法写入 {RUN_KEY_DISPLAY}\\{name}: {exc}", "检查当前用户的注册表权限"
            ) from exc

    def delete(self, name: str) -> None:
        if sys.platform != "win32":
            return
        import winreg  # noqa: PLC0415 - Windows only

        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, name)
        except FileNotFoundError:
            return
        except OSError as exc:
            raise AutostartError(
                f"无法删除 {RUN_KEY_DISPLAY}\\{name}: {exc}", "检查当前用户的注册表权限"
            ) from exc


def windowless_python(executable: str = sys.executable) -> Path:
    """``pythonw.exe`` beside ``executable``: it runs without a console window."""
    exe = Path(executable)
    if exe.name.lower() == "pythonw.exe":
        return exe
    candidate = exe.with_name("pythonw.exe")
    if candidate.is_file():
        return candidate
    raise AutostartError(
        f"在 {exe.parent} 没有找到 pythonw.exe, 无法无窗口地自启",
        "用带 pythonw.exe 的 Python 安装 Orchestra (uv tool install 即可), 或改用 "
        "`orchestra service start` 手动启动",
    )


def _quote(arg: str) -> str:
    return f'"{arg}"' if (" " in arg or ";" in arg or not arg) else arg


def autostart_command(
    config_dir: Path, *, executable: str = sys.executable, state_dir: Path | None = None
) -> str:
    """The login command: the personal service in the foreground under ``pythonw.exe``."""
    argv = [
        str(windowless_python(executable)),
        "-c",
        _CLI_BOOT,
        "service",
        "run",
        "--config-dir",
        str(config_dir),
    ]
    if state_dir is not None:
        argv += ["--state-dir", str(state_dir)]
    return " ".join(_quote(a) for a in argv)
