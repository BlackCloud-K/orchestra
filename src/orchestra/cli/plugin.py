"""``orchestra plugin`` CLI subcommands (MCP-03, architecture.md 3.16)."""

import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, cast

import typer

from orchestra.drivers.agy.errors import AgyNotFoundError
from orchestra.drivers.agy.launch import AgyCommand, locate_agy
from orchestra.drivers.process import NO_WINDOW
from orchestra.schemas.common import FrozenModel, Vendor

log = logging.getLogger(__name__)

plugin_app = typer.Typer(no_args_is_help=True, help="Plugin and harness integration commands.")

_SKILL_NAMES = ("orchestra-commander", "orchestra-worker", "orchestra-advisor")

DEFAULT_COMMAND = "orchestra"


def _claude_mcp_entry(command: str) -> dict[str, Any]:
    return {"type": "stdio", "command": command, "args": ["mcp", "--harness", "claude"]}


def _codex_mcp_entry(command: str) -> dict[str, Any]:
    return {
        "command": command,
        "args": ["mcp", "--harness", "codex"],
        "default_tools_approval_mode": "approve",
    }


def _codex_toml_block(command: str) -> str:
    # A JSON string is a valid TOML basic string for these paths (forward slashes, no controls).
    return (
        "\n[mcp_servers.orchestra]\n"
        f"command = {json.dumps(command)}\n"
        'args = ["mcp", "--harness", "codex"]\n'
        'default_tools_approval_mode = "approve"\n'
    )


def _agy_manual_json(command: str) -> str:
    return json.dumps(
        {"mcpServers": {"orchestra": {"command": command, "args": ["mcp", "--harness", "agy"]}}},
        indent=2,
    )


def resolve_orchestra_command(
    *,
    which: Callable[[str], str | None] = shutil.which,
    executable: str = sys.executable,
    prefix: str = sys.prefix,
) -> str:
    """The command harness configs should use to start Orchestra.

    The bare name when ``orchestra`` is on PATH for its own sake (installed as a tool); the
    absolute path of this installation when it is missing or found only because the current
    virtual environment is active, since a harness started later will not have that PATH.
    The path is written for any shell: forward slashes, no quotes, 8.3 form if it has spaces.
    """
    found = which(DEFAULT_COMMAND)
    if found is not None and not Path(found).resolve().is_relative_to(Path(prefix).resolve()):
        return DEFAULT_COMMAND
    name = "orchestra.exe" if os.name == "nt" else "orchestra"
    exe = Path(found) if found is not None else Path(executable).with_name(name)
    if not exe.is_file():
        return DEFAULT_COMMAND
    return shell_free_path(exe)


def shell_free_path(path: Path) -> str:
    """``path`` as no shell needs it quoted: 8.3 form if it has spaces, ``/`` separators."""
    text = str(path.resolve())
    if " " in text and sys.platform == "win32":
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(text, buf, 1024):
            text = buf.value
    return text.replace("\\", "/")


POSIX_LAUNCHER_MARK = "# orchestra plugin install: POSIX launcher"


def posix_launcher_text(cmd_name: str) -> str:
    """The POSIX shell script that runs ``cmd_name`` (a ``.cmd`` or ``.bat`` file in the same
    directory) for Git Bash and other POSIX shells, which do not run those files (T-064)."""
    return (
        "#!/bin/sh\n"
        f"{POSIX_LAUNCHER_MARK}\n"
        "# Lets Git Bash run the Windows command next to this file; PowerShell and cmd use that\n"
        "# file directly. Written by `orchestra plugin install`; safe to delete.\n"
        'here=$(dirname "$0")\n'
        f'MSYS2_ARG_CONV_EXCL="*" exec cmd.exe /c "$(cygpath -w "$here/{cmd_name}")" "$@"\n'
    )


def ensure_posix_launcher(
    *,
    which: Callable[[str], str | None] = shutil.which,
    platform: str = sys.platform,
) -> tuple[Path | None, str | None]:
    """Make ``orchestra`` runnable from Bash on Windows (T-064).

    When ``orchestra`` resolves to a ``.cmd`` or ``.bat`` file, which Git Bash cannot run, write
    an extensionless POSIX launcher beside it. Returns ``(path, None)`` for a launcher written or
    already current, ``(None, note)`` when it could not or should not be written, and
    ``(None, None)`` when none is needed (not Windows, or ``orchestra`` is an executable)."""
    if platform != "win32":
        return None, None
    found = which(DEFAULT_COMMAND)
    if found is None or Path(found).suffix.lower() not in (".cmd", ".bat"):
        return None, None
    cmd = Path(found)
    target = cmd.with_name(DEFAULT_COMMAND)
    text = posix_launcher_text(cmd.name)
    try:
        if target.is_file():
            current = target.read_text(encoding="utf-8")
            if current == text:
                return target, None
            if POSIX_LAUNCHER_MARK not in current:
                return None, (
                    f"{target} 已存在且不是 Orchestra 写的, 没有覆盖. "
                    "Bash 里若找不到 orchestra, 请改用 PowerShell 运行."
                )
        target.write_text(text, encoding="utf-8", newline="\n")
    except OSError as exc:
        return (
            None,
            f"无法写入 Bash 启动脚本 {target}: {exc}. Bash 里请改用 PowerShell 运行 orchestra.",
        )
    return target, None


class PluginInstallError(Exception):
    """Raised when an existing project config file cannot be parsed."""

    def __init__(self, reason: str, hint: str) -> None:
        self.reason = reason
        self.hint = hint
        super().__init__(f"{reason}. 建议: {hint}")


class PluginInstallReport(FrozenModel):
    """Outcome of :func:`install_plugin`."""

    project: Path
    harness: Vendor
    written_files: tuple[Path, ...] = ()
    unchanged_files: tuple[Path, ...] = ()
    warnings: tuple[str, ...] = ()
    manual_instructions: str | None = None


def install_plugin(
    project: Path,
    harness: Vendor,
    command: str = DEFAULT_COMMAND,
    *,
    keep_attribution: bool = False,
) -> PluginInstallReport:
    """Install Orchestra skills and project-level MCP config for ``harness`` under ``project``;
    every config starts Orchestra with ``command``. For Claude Code the project settings also
    switch off its commit and pull request attribution (the user's rule: no ``Co-Authored-By``
    line, T-082) unless ``keep_attribution``."""
    root = project.resolve()
    written: list[Path] = []
    unchanged: list[Path] = []
    warnings: list[str] = []

    skills_root = files("orchestra.defaults").joinpath("skills")
    target_dirs = [root / ".agents" / "skills"]
    if harness is Vendor.CLAUDE:
        target_dirs.append(root / ".claude" / "skills")

    for skill_name in _SKILL_NAMES:
        skill_text = (
            skills_root.joinpath(skill_name).joinpath("SKILL.md").read_text(encoding="utf-8")
        )
        for base_dir in target_dirs:
            dest = base_dir / skill_name / "SKILL.md"
            _sync_text_file(dest, skill_text, written, unchanged)

    manual_instructions: str | None = None
    if harness is Vendor.CLAUDE:
        _install_claude_mcp(root / ".mcp.json", command, written, unchanged, warnings)
        _install_json_hook(
            root / ".claude" / "settings.json",
            f"{command} hook user-prompt --harness claude",
            written,
            unchanged,
        )
        if not keep_attribution:
            _install_no_attribution(root / ".claude" / "settings.json", written, warnings)
    elif harness is Vendor.CODEX:
        _install_codex_mcp(root / ".codex" / "config.toml", command, written, unchanged, warnings)
        _install_json_hook(
            root / ".codex" / "hooks.json",
            f"{command} hook user-prompt --harness codex",
            written,
            unchanged,
        )
        warnings.append(
            "Codex 只运行已信任的 hook: 在本项目里打开 Codex, 输入 /hooks, "
            "信任 'orchestra hook user-prompt', 否则用户原话不会被记录."
        )
    else:
        manual_instructions = (
            "Antigravity (agy) 没有项目级 MCP 配置文件, 未修改用户级配置.\n"
            "请手动运行以下命令, 或将下方 JSON 添加到你的 Antigravity MCP 配置中:\n\n"
            f"  agy mcp add orchestra -- {command} mcp --harness agy\n\n"
            f"{_agy_manual_json(command)}\n\n"
            "说明: Antigravity (agy) 没有 hook 机制, 无需配置 UserPromptSubmit hook."
        )

    return PluginInstallReport(
        project=root,
        harness=harness,
        written_files=tuple(written),
        unchanged_files=tuple(p for p in unchanged if p not in written),
        warnings=tuple(warnings),
        manual_instructions=manual_instructions,
    )


AGY_MCP_TIMEOUT = 60.0
"""Seconds ``agy mcp add`` may take."""


def register_agy_mcp(
    command: str,
    *,
    locate: Callable[[], AgyCommand] = locate_agy,
    run: Callable[..., subprocess.CompletedProcess[str]] = subprocess.run,
) -> str | None:
    """Register Orchestra's MCP server in Antigravity's user-level config with
    ``agy mcp add`` (agy has no project-level MCP file; "add" also updates, so it is safe to
    repeat). Returns what was done, or ``None`` when agy is missing or the command failed (the
    caller then prints the manual instructions)."""
    try:
        agy = locate().argv
    except AgyNotFoundError:
        return None
    argv = [*agy, "mcp", "add", "orchestra", "--", command, "mcp", "--harness", "agy"]
    try:
        result = run(
            argv,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=AGY_MCP_TIMEOUT,
            stdin=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("agy mcp add failed: %s", exc)
        return None
    if result.returncode != 0:
        log.warning("agy mcp add exited %s: %s", result.returncode, result.stderr.strip())
        return None
    return (
        "已在 Antigravity 的用户级 MCP 配置里登记 orchestra (agy mcp add orchestra); "
        "撤销: agy mcp remove orchestra"
    )


def shipped_skill_files() -> dict[str, str]:
    """Project-relative path (``/`` separators) to shipped text of every skill file that
    :func:`install_plugin` can write, for either harness (T-078)."""
    skills_root = files("orchestra.defaults").joinpath("skills")
    found: dict[str, str] = {}
    for skill_name in _SKILL_NAMES:
        text = skills_root.joinpath(skill_name).joinpath("SKILL.md").read_text(encoding="utf-8")
        for base in (".agents/skills", ".claude/skills"):
            found[f"{base}/{skill_name}/SKILL.md"] = text
    return found


def tracked_files(root: Path, paths: Sequence[Path]) -> tuple[Path, ...]:
    """The ``paths`` that Git tracks in the repository at ``root``; none when it is not one."""
    git = shutil.which("git")
    if git is None or not paths:
        return ()
    try:
        result = subprocess.run(  # noqa: S603
            (git, "-C", str(root), "ls-files", "-z", "--", *(str(p) for p in paths)),
            creationflags=NO_WINDOW,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            timeout=20,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    if result.returncode:
        return ()
    listed = {os.fsdecode(x).replace("\\", "/") for x in result.stdout.split(b"\0") if x}
    return tuple(p for p in paths if p.relative_to(root).as_posix() in listed)


def refresh_installed_skills(project: Path) -> tuple[Path, ...]:
    """Bring the Orchestra skill files already installed in ``project`` up to date (T-063).

    The plugin is installed once per project, but its skill texts ship with the system and change
    with it. Every installed copy of the three Orchestra skills that differs from the shipped text
    is overwritten; a project without the plugin gets nothing (this never installs), a skill file
    that is not there is not created, and no other file (``.mcp.json``, hook settings, the
    harness config) is touched. Returns the files that were rewritten.
    """
    root = project.resolve()
    skills_root = files("orchestra.defaults").joinpath("skills")
    updated: list[Path] = []
    for skill_name in _SKILL_NAMES:
        shipped = skills_root.joinpath(skill_name).joinpath("SKILL.md").read_text(encoding="utf-8")
        for base_dir in (root / ".agents" / "skills", root / ".claude" / "skills"):
            dest = base_dir / skill_name / "SKILL.md"
            if not dest.is_file():
                continue
            try:
                current = dest.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                log.warning("Cannot read installed skill %s: %s. Reinstall the plugin.", dest, exc)
                continue
            if current == shipped:
                continue
            try:
                dest.write_text(shipped, encoding="utf-8", newline="\n")
            except OSError as exc:
                log.warning("Cannot update skill %s: %s. Check its permissions.", dest, exc)
                continue
            updated.append(dest)
    return tuple(updated)


def _sync_text_file(
    dest: Path,
    content: str,
    written: list[Path],
    unchanged: list[Path],
) -> None:
    if dest.exists():
        existing = dest.read_text(encoding="utf-8")
        if existing == content:
            unchanged.append(dest)
            return
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(content, encoding="utf-8", newline="\n")
    written.append(dest)


def _install_claude_mcp(
    mcp_path: Path,
    command: str,
    written: list[Path],
    unchanged: list[Path],
    warnings: list[str],
) -> None:
    data: dict[str, Any] = {}
    if mcp_path.exists():
        try:
            loaded = json.loads(mcp_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PluginInstallError(
                f"无法解析 {mcp_path}: {exc}",
                "请先修复 .mcp.json 的 JSON 格式后重试.",
            ) from exc
        if not isinstance(loaded, dict):
            raise PluginInstallError(
                f"{mcp_path} 顶层必须是 JSON 对象",
                "请先修复 .mcp.json 后重试.",
            )
        data = cast("dict[str, Any]", loaded)

    servers_raw = data.get("mcpServers")
    if servers_raw is None:
        servers: dict[str, Any] = {}
        data["mcpServers"] = servers
    elif isinstance(servers_raw, dict):
        servers = cast("dict[str, Any]", servers_raw)
    else:
        raise PluginInstallError(
            f"{mcp_path} 中的 mcpServers 必须是对象",
            "请检查 .mcp.json 中的 mcpServers 字段后重试.",
        )

    existing = servers.get("orchestra")
    if existing is not None:
        if existing == _claude_mcp_entry(command):
            unchanged.append(mcp_path)
            return
        unchanged.append(mcp_path)
        warnings.append(f"{mcp_path} 已存在自定义 'orchestra' MCP 配置, 已保留原配置未覆盖.")
        return

    servers["orchestra"] = _claude_mcp_entry(command)
    mcp_path.parent.mkdir(parents=True, exist_ok=True)
    mcp_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    written.append(mcp_path)


def _install_codex_mcp(
    toml_path: Path,
    command: str,
    written: list[Path],
    unchanged: list[Path],
    warnings: list[str],
) -> None:
    existing_text = ""
    data: dict[str, Any] = {}
    if toml_path.exists():
        existing_text = toml_path.read_text(encoding="utf-8")
        try:
            data = tomllib.loads(existing_text)
        except tomllib.TOMLDecodeError as exc:
            raise PluginInstallError(
                f"无法解析 {toml_path}: {exc}",
                "请先修复 .codex/config.toml 的 TOML 语法后重试.",
            ) from exc

    servers = data.get("mcp_servers")
    if isinstance(servers, dict) and "orchestra" in servers:
        unchanged.append(toml_path)
        if servers["orchestra"] != _codex_mcp_entry(command):
            warnings.append(
                f"{toml_path} 已存在自定义 [mcp_servers.orchestra] 配置, 已保留原配置未覆盖."
            )
        return

    toml_path.parent.mkdir(parents=True, exist_ok=True)
    prefix = existing_text.rstrip("\n")
    full_block = _codex_toml_block(command)
    block = full_block.lstrip("\n") if not prefix else full_block
    new_text = f"{prefix}\n{block}" if prefix else block
    toml_path.write_text(new_text, encoding="utf-8", newline="\n")
    written.append(toml_path)


def _install_json_hook(
    hook_path: Path,
    command: str,
    written: list[Path],
    unchanged: list[Path],
) -> None:
    data: dict[str, Any] = {}
    if hook_path.exists():
        try:
            loaded = json.loads(hook_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PluginInstallError(
                f"无法解析 {hook_path}: {exc}",
                f"请先修复 {hook_path.name} 的 JSON 格式后重试.",
            ) from exc
        if not isinstance(loaded, dict):
            raise PluginInstallError(
                f"{hook_path} 顶层必须是 JSON 对象",
                f"请先修复 {hook_path.name} 后重试.",
            )
        data = cast("dict[str, Any]", loaded)

    hooks_raw = data.get("hooks")
    if hooks_raw is None:
        hooks: dict[str, Any] = {}
        data["hooks"] = hooks
    elif isinstance(hooks_raw, dict):
        hooks = cast("dict[str, Any]", hooks_raw)
    else:
        raise PluginInstallError(
            f"{hook_path} 中的 hooks 必须是对象",
            f"请检查 {hook_path.name} 中的 hooks 字段后重试.",
        )

    ups_raw = hooks.get("UserPromptSubmit")
    if ups_raw is None:
        ups: list[Any] = []
        hooks["UserPromptSubmit"] = ups
    elif isinstance(ups_raw, list):
        ups = cast("list[Any]", ups_raw)
    else:
        raise PluginInstallError(
            f"{hook_path} 中的 UserPromptSubmit 必须是数组",
            f"请检查 {hook_path.name} 中的 UserPromptSubmit 字段后重试.",
        )

    if _has_hook_command(ups, command):
        unchanged.append(hook_path)
        return

    ups.append({"matcher": "", "hooks": [{"type": "command", "command": command}]})
    hook_path.parent.mkdir(parents=True, exist_ok=True)
    hook_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    written.append(hook_path)


NO_ATTRIBUTION: dict[str, Any] = {
    "attribution": {"commit": "", "pr": ""},
    "includeCoAuthoredBy": False,
}
"""The Claude Code project settings that keep it from adding its name to commits and pull
requests. ``includeCoAuthoredBy`` is the older name of ``attribution``."""


def _install_no_attribution(settings_path: Path, written: list[Path], warnings: list[str]) -> None:
    """Merge :data:`NO_ATTRIBUTION` into the project's Claude settings (T-082). A key the file
    already has keeps the user's value; the warning says so."""
    data: dict[str, Any] = {}
    if settings_path.exists():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise PluginInstallError(
                f"无法解析 {settings_path}: {exc}",
                f"请先修复 {settings_path.name} 的 JSON 格式后重试.",
            ) from exc
        if not isinstance(loaded, dict):
            raise PluginInstallError(
                f"{settings_path} 顶层必须是 JSON 对象",
                f"请先修复 {settings_path.name} 后重试.",
            )
        data = cast("dict[str, Any]", loaded)
    added = False
    for key, value in NO_ATTRIBUTION.items():
        if key in data:
            if data[key] != value:
                warnings.append(
                    f"{settings_path} 已有 '{key}' 设置, 已保留你的值; 要让 Claude 不在提交里署名, "
                    "请自己把它改成 "
                    f"{json.dumps(value)}, 或用 --keep-attribution 表示有意保留."
                )
            continue
        data[key] = value
        added = True
    if not added:
        return
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    if settings_path not in written:
        written.append(settings_path)


def _has_hook_command(groups: list[Any], command: str) -> bool:
    for group in groups:
        if not isinstance(group, dict):
            continue
        group_map = cast("dict[str, Any]", group)
        inner = group_map.get("hooks")
        if not isinstance(inner, list):
            continue
        for item in cast("list[Any]", inner):
            if isinstance(item, dict) and cast("dict[str, Any]", item).get("command") == command:
                return True
    return False


@plugin_app.command("install")
def plugin_install(
    harness: Annotated[
        Vendor,
        typer.Option("--harness", help="Target harness: claude, codex, or agy."),
    ],
    project: Annotated[
        Path | None,
        typer.Option("--project", help="Project root directory (defaults to current directory)."),
    ] = None,
    command: Annotated[
        str | None,
        typer.Option(
            "--command",
            help="Command the harness runs to start Orchestra (default: 'orchestra' when it is "
            "installed on PATH, otherwise this installation's absolute path).",
        ),
    ] = None,
    agy_user_mcp: Annotated[
        bool,
        typer.Option(
            "--agy-user-mcp/--no-agy-user-mcp",
            help="agy only: register the MCP server in Antigravity's user-level config with "
            "'agy mcp add' (agy has no project-level MCP file).",
        ),
    ] = True,
    keep_attribution: Annotated[
        bool,
        typer.Option(
            "--keep-attribution",
            help="Claude only: leave the project's commit and pull request attribution "
            "settings alone (by default they are switched off: no Co-Authored-By line).",
        ),
    ] = False,
) -> None:
    """Install Orchestra skills and project-level MCP configuration for a harness (MCP-03)."""
    target = project if project is not None else Path.cwd()
    chosen = command or resolve_orchestra_command()
    try:
        report = install_plugin(target, harness, chosen, keep_attribution=keep_attribution)
    except PluginInstallError as exc:
        typer.echo(f"错误: {exc.reason}\n建议: {exc.hint}", err=True)
        raise typer.Exit(code=1) from None

    # The launcher belongs to the real installation: a caller that names its own command (a
    # test, a custom setup) gets no file outside the project.
    launcher, launcher_note = ensure_posix_launcher() if command is None else (None, None)
    typer.echo(f"已为 {report.harness.value} 安装插件到 {report.project}:")
    typer.echo(f"  启动命令: {chosen}")
    for path in report.written_files:
        typer.echo(f"  + {path.relative_to(report.project)}")
    for path in report.unchanged_files:
        typer.echo(f"  = {path.relative_to(report.project)} (未变化)")
    if launcher is not None:
        typer.echo(f"  Bash 启动脚本: {launcher}")
    if launcher_note is not None:
        typer.echo(f"提示: {launcher_note}")
    for warning in report.warnings:
        typer.echo(f"提示: {warning}")
    tracked = tracked_files(report.project, report.written_files)
    if tracked:
        typer.echo(
            "提示: 这些文件被 git 跟踪, 已改动; 下次合并到主线时 Orchestra 会自动提交它们 "
            "(仅限 skill 文件), 也可以现在自己提交:"
        )
        for path in tracked:
            typer.echo(f"  {path.relative_to(report.project).as_posix()}")
    registered = register_agy_mcp(chosen) if harness is Vendor.AGY and agy_user_mcp else None
    if registered is not None:
        typer.echo(f"  {registered}")
        typer.echo("提示: Antigravity (agy) 没有 hook 机制, 无需配置 UserPromptSubmit hook.")
    elif report.manual_instructions:
        typer.echo("")
        typer.echo(report.manual_instructions)
