"""``orchestra setup``: register the personal ``orchestra`` MCP server at user level (T-092).

One entry per vendor, all pointing to ``orchestra mcp --personal --harness <vendor>``:

* Claude Code: ``claude mcp add --scope user`` (user scope lives in ``~/.claude.json``, or
  ``$CLAUDE_CONFIG_DIR/.claude.json``, top-level ``mcpServers``).
* Codex: ``codex mcp add`` (always user level: ``$CODEX_HOME/config.toml``, ``[mcp_servers]``).
* agy: ``agy mcp add`` (user level: ``~/.gemini/config/mcp_config.json``; ``--gemini_dir``
  moves it).

Writes go through each vendor's own CLI. The configuration files are only read: for the
preview, the conflict check and the check after writing. Before any write the whole file is
copied to ``<config>/setup-backups/``. The preview shows Orchestra's own entry and only the
**names** of other servers. A different existing ``orchestra`` entry is a conflict: it is
replaced only with ``--replace``. ``--uninstall`` removes only what setup wrote (recorded in
``<config>/setup.json``) or what equals it, and leaves anything else in place. Nothing here
touches a project's own ``.mcp.json``, ``.codex/config.toml`` or skills.

``--notify-hooks`` (off by default) also writes the result-notification hooks of Codex and agy
into their user-level hooks files (see ``setup_hooks``); it does not go through a vendor CLI.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path
from typing import Annotated, Any, Literal, cast

import typer
from pydantic import ValidationError

from orchestra.autostart import (
    AUTOSTART_NAME,
    AutostartError,
    AutostartStore,
    RunKeyStore,
    autostart_command,
)
from orchestra.cli.common import echo_json
from orchestra.cli.plugin import resolve_orchestra_command
from orchestra.cli.setup_hooks import (
    HOOK_VENDORS,
    HookFileError,
    HooksPlan,
    hooks_file_for,
    plan_install,
    plan_not_applicable,
    plan_uninstall,
    write_hooks_file,
)
from orchestra.drivers.agy.launch import AgyNotFoundError, locate_agy
from orchestra.drivers.process import NO_WINDOW
from orchestra.kernel.config import default_config_dir
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    AutostartRecord,
    AutostartSetup,
    EntryState,
    HookSetup,
    InstalledSkill,
    NotifyHooksRecord,
    RegisteredEntry,
    SetupAction,
    SetupRecord,
    SetupReport,
    VendorSetup,
)

SERVER_NAME = "orchestra"
SETUP_RECORD_FILE = "setup.json"
BACKUP_DIR = "setup-backups"
CLI_TIMEOUT_SECONDS = 60.0
SKILL_NAME = "orchestra"


def personal_entry_args(vendor: Vendor) -> list[str]:
    """The arguments of the personal entry for ``vendor``."""
    return ["mcp", "--personal", "--harness", vendor.value]


class SetupError(Exception):
    def __init__(self, reason: str, hint: str) -> None:
        self.reason = reason
        self.hint = hint
        super().__init__(f"{reason}. 建议: {hint}")


@dataclass(frozen=True)
class CliResult:
    returncode: int
    stdout: str
    stderr: str


CliRunner = Callable[[Sequence[str], Mapping[str, str]], CliResult]
"""Runs a vendor CLI with extra environment variables."""


def run_cli(argv: Sequence[str], extra_env: Mapping[str, str]) -> CliResult:
    """Run a vendor CLI without a window and without stdin."""
    env = {**os.environ, **extra_env}
    try:
        done = subprocess.run(  # noqa: S603 - argv list, no shell
            list(argv),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=CLI_TIMEOUT_SECONDS,
            check=False,
            creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return CliResult(returncode=-1, stdout="", stderr=str(exc))
    return CliResult(done.returncode, done.stdout or "", done.stderr or "")


@dataclass
class SetupDeps:
    """Everything setup touches outside its own files, injectable for tests."""

    which: Callable[[str], str | None] = shutil.which
    run: CliRunner = run_cli
    autostart: AutostartStore = field(default_factory=RunKeyStore)
    now: Callable[[], datetime] = lambda: datetime.now(UTC)
    environ: Mapping[str, str] = field(default_factory=lambda: dict(os.environ))
    home: Path = field(default_factory=Path.home)
    executable: str = sys.executable


@dataclass(frozen=True)
class VendorTarget:
    """Where one vendor keeps its user-level MCP servers and how its CLI is told about it."""

    vendor: Vendor
    config_file: Path
    skills_dir: Path | None
    """The user-level skills folder; ``None`` where it is not verified."""
    env: Mapping[str, str]
    cli_flags: tuple[str, ...]
    method: str
    scope: str


@dataclass(frozen=True)
class SetupOptions:
    config_dir: Path
    command: str
    vendors: tuple[Vendor, ...]
    apply: bool = False
    uninstall: bool = False
    replace: bool = False
    autostart: bool = False
    skill: bool = False
    notify_hooks: bool = False
    claude_config_dir: Path | None = None
    codex_home: Path | None = None
    agy_dir: Path | None = None


def vendor_target(vendor: Vendor, options: SetupOptions, deps: SetupDeps) -> VendorTarget:
    """Where ``vendor`` keeps its user-level configuration (an explicit folder wins, then the
    vendor's own environment variable, then its default under the home folder)."""
    if vendor is Vendor.CLAUDE:
        base = options.claude_config_dir or _env_path(deps.environ, "CLAUDE_CONFIG_DIR")
        if base is not None:
            return VendorTarget(
                vendor,
                base / ".claude.json",
                base / "skills",
                {"CLAUDE_CONFIG_DIR": str(base)},
                (),
                "claude mcp add --scope user",
                "user",
            )
        return VendorTarget(
            vendor,
            deps.home / ".claude.json",
            deps.home / ".claude" / "skills",
            {},
            (),
            "claude mcp add --scope user",
            "user",
        )
    if vendor is Vendor.CODEX:
        explicit = options.codex_home or _env_path(deps.environ, "CODEX_HOME")
        base = explicit or deps.home / ".codex"
        return VendorTarget(
            vendor,
            base / "config.toml",
            base / "skills",
            {"CODEX_HOME": str(base)} if explicit is not None else {},
            (),
            "codex mcp add",
            "user (config.toml)",
        )
    base = options.agy_dir or deps.home / ".gemini"
    return VendorTarget(
        vendor,
        base / "config" / "mcp_config.json",
        None,
        {},
        ("--gemini_dir", str(base)) if options.agy_dir is not None else (),
        "agy mcp add",
        "user (mcp_config.json)",
    )


def _env_path(environ: Mapping[str, str], name: str) -> Path | None:
    value = environ.get(name, "").strip()
    return Path(value) if value else None


# ---------------------------------------------------------------------------- reading


class UnreadableConfigError(Exception):
    pass


def read_servers(target: VendorTarget) -> dict[str, dict[str, Any]]:
    """The MCP servers in the vendor's user-level file (``{}`` when it does not exist)."""
    path = target.config_file
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as exc:
        raise UnreadableConfigError(f"无法读取 {path}: {exc.strerror or exc}") from exc
    if not text.strip():
        return {}
    try:
        data: object = tomllib.loads(text) if path.suffix == ".toml" else json.loads(text)
    except (tomllib.TOMLDecodeError, json.JSONDecodeError) as exc:
        raise UnreadableConfigError(f"{path} 不是有效的 {path.suffix[1:]} 文件") from exc
    if not isinstance(data, dict):
        raise UnreadableConfigError(f"{path} 的顶层不是对象")
    key = "mcp_servers" if target.vendor is Vendor.CODEX else "mcpServers"
    servers = cast("dict[str, object]", data).get(key, {})
    if not isinstance(servers, dict):
        raise UnreadableConfigError(f"{path} 里的 {key} 不是对象")
    return {
        str(name): cast("dict[str, Any]", value) if isinstance(value, dict) else {}
        for name, value in cast("dict[object, object]", servers).items()
    }


_ALLOWED_ENTRY_KEYS = frozenset({"command", "args", "type", "env"})


def entry_matches(entry: Mapping[str, Any], command: str, args: Sequence[str]) -> bool:
    """Whether ``entry`` starts exactly ``command args`` over stdio with no extra settings."""
    if set(entry) - _ALLOWED_ENTRY_KEYS:
        return False
    if entry.get("command") != command:
        return False
    if list(cast("list[object]", entry.get("args") or [])) != list(args):
        return False
    if entry.get("type", "stdio") != "stdio" or entry.get("url"):
        return False
    return not entry.get("env")


# ---------------------------------------------------------------------------- record


def record_path(config_dir: Path) -> Path:
    return config_dir / SETUP_RECORD_FILE


def load_record(config_dir: Path) -> SetupRecord:
    path = record_path(config_dir)
    try:
        return SetupRecord.model_validate_json(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return SetupRecord()
    except (OSError, ValidationError, ValueError) as exc:
        raise SetupError(
            f"setup 记录 {path} 无法读取: {exc}",
            "确认没有手改过它; 删除它后, 卸载只会移除与 Orchestra 默认条目完全相同的条目",
        ) from exc


def save_record(config_dir: Path, record: SetupRecord) -> None:
    path = record_path(config_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(record.model_dump_json(indent=2) + "\n", encoding="utf-8", newline="\n")
    tmp.replace(path)


def backup_file(config_dir: Path, vendor: Vendor, path: Path, now: datetime) -> Path | None:
    """Copy ``path`` whole into Orchestra's own backup folder before a vendor CLI rewrites it."""
    if not path.is_file():
        return None
    folder = config_dir / BACKUP_DIR
    folder.mkdir(parents=True, exist_ok=True)
    stamp = now.strftime("%Y%m%dT%H%M%S%fZ")
    target = folder / f"{stamp}-{vendor.value}-{path.name}"
    n = 1
    while target.exists():
        target = folder / f"{stamp}-{n}-{vendor.value}-{path.name}"
        n += 1
    shutil.copy2(path, target)
    return target


# ---------------------------------------------------------------------------- skills


def personal_skill_text() -> str:
    return files("orchestra.defaults").joinpath("personal", "SKILL.md").read_text(encoding="utf-8")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


SkillState = Literal["absent", "ours", "conflict", "not_requested"]


def _skill_state(path: Path, recorded: InstalledSkill | None) -> SkillState:
    if not path.is_file():
        return "absent"
    try:
        current = _sha(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return "conflict"
    if current == _sha(personal_skill_text()):
        return "ours"
    if recorded is not None and recorded.sha256 == current:
        return "ours"
    return "conflict"


# ---------------------------------------------------------------------------- planning


@dataclass
class _VendorWork:
    target: VendorTarget
    cli_argv: tuple[str, ...] | None
    entry: EntryState
    entry_value: dict[str, Any] | None
    others: tuple[str, ...]
    action: SetupAction
    detail: str | None = None
    backup: Path | None = None
    skill_path: Path | None = None
    skill: SkillState = "not_requested"
    skill_action: SetupAction = "none"
    hooks: HooksPlan | None = None


def locate_vendor_cli(vendor: Vendor, deps: SetupDeps) -> tuple[str, ...] | None:
    if vendor is Vendor.AGY:
        try:
            local = _env_path(deps.environ, "LOCALAPPDATA") or deps.home / "AppData" / "Local"
            return locate_agy(deps.which, local_app_data=local).argv
        except AgyNotFoundError:
            return None
    found = deps.which(vendor.value)
    return (found,) if found is not None else None


def _plan_vendor(
    vendor: Vendor, options: SetupOptions, deps: SetupDeps, record: SetupRecord
) -> _VendorWork:
    target = vendor_target(vendor, options, deps)
    cli = locate_vendor_cli(vendor, deps)
    args = personal_entry_args(vendor)
    try:
        servers = read_servers(target)
    except UnreadableConfigError as exc:
        return _VendorWork(
            target, cli, "unreadable", None, (), "blocked", f"{exc}; 修好该文件后再运行"
        )
    others = tuple(sorted(name for name in servers if name != SERVER_NAME))
    value = servers.get(SERVER_NAME)
    recorded = record.entries.get(vendor)
    if value is None:
        entry: EntryState = "absent"
    elif entry_matches(value, options.command, args):
        entry = "ours"
    else:
        entry = "conflict"
    work = _VendorWork(target, cli, entry, value, others, "none")
    if options.uninstall:
        _plan_uninstall(work, recorded)
    else:
        _plan_install(work, options)
    if work.action in {"add", "replace", "remove"} and cli is None:
        work.detail = f"没有找到 {vendor.value} 命令, 无法用它的 CLI 写入; 安装后再运行"
        work.action = "blocked"
    _plan_skill(work, options, record.skills.get(vendor))
    return work


def _plan_install(work: _VendorWork, options: SetupOptions) -> None:
    if work.entry == "absent":
        work.action = "add"
    elif work.entry == "ours":
        work.action = "keep"
        work.detail = "已是 Orchestra 个人入口, 无需改动"
    elif options.replace:
        work.action = "replace"
        work.detail = "已有不同的 orchestra 条目, 将先备份整份配置再替换"
    else:
        work.action = "blocked"
        work.detail = "已有不同的 orchestra 条目 (冲突); 确认替换请加 --replace (会先备份)"


def _plan_uninstall(work: _VendorWork, recorded: RegisteredEntry | None) -> None:
    if work.entry == "absent":
        work.action = "none"
        return
    if recorded is None:
        work.action = "keep"
        work.detail = "没有 setup 安装记录, 无法确认所有权, 保留不动"
        return
    if Path(recorded.config_file) != work.target.config_file:
        work.action = "keep"
        work.detail = "配置文件路径与安装记录不一致, 无法确认所有权, 保留不动"
        return
    value = work.entry_value or {}
    if entry_matches(value, recorded.command, recorded.args):
        work.action = "remove"
    else:
        work.action = "keep"
        work.detail = "这个 orchestra 条目不是 setup 写入的 (或已被改过), 保留不动"


def _plan_skill(work: _VendorWork, options: SetupOptions, recorded: InstalledSkill | None) -> None:
    wanted = options.skill or (options.uninstall and recorded is not None)
    if not wanted:
        return
    if work.target.skills_dir is None:
        work.skill_action = "skipped"
        return
    path = work.target.skills_dir / SKILL_NAME / "SKILL.md"
    work.skill_path = path
    work.skill = _skill_state(path, recorded)
    if options.uninstall:
        work.skill_action = "remove" if work.skill == "ours" else "none"
        if work.skill == "conflict":
            work.skill_action = "keep"
    elif work.skill == "absent":
        work.skill_action = "add"
    elif work.skill == "ours":
        work.skill_action = "keep"
    else:
        work.skill_action = "replace" if options.replace else "blocked"


# ---------------------------------------------------------------------------- applying


def _cli_argv(work: _VendorWork, verb: Literal["add", "remove"], command: str) -> list[str]:
    if work.cli_argv is None:
        raise SetupError(f"没有找到 {work.target.vendor.value} 命令", "安装后再运行")
    vendor = work.target.vendor
    argv = [*work.cli_argv, *work.target.cli_flags, "mcp", verb]
    if vendor is Vendor.CLAUDE:
        argv += ["--scope", "user"]
    argv.append(SERVER_NAME)
    if verb == "add":
        argv += ["--", command, *personal_entry_args(vendor)]
    return argv


def _run_checked(
    work: _VendorWork, verb: Literal["add", "remove"], command: str, deps: SetupDeps
) -> None:
    argv = _cli_argv(work, verb, command)
    result = deps.run(argv, work.target.env)
    if result.returncode == 0:
        return
    tail = (result.stderr or result.stdout).strip().splitlines()[-1:] or ["(无输出)"]
    saved = f"; 改动前的配置已备份在 {work.backup}" if work.backup else ""
    raise SetupError(
        f"`{work.target.vendor.value} mcp {verb} {SERVER_NAME}` 失败 "
        f"(退出码 {result.returncode}): {tail[0][:300]}",
        f"手动运行同一命令查看详情{saved}",
    )


def _apply_vendor(
    work: _VendorWork, options: SetupOptions, deps: SetupDeps, record: SetupRecord
) -> SetupRecord:
    vendor = work.target.vendor
    if work.action not in {"add", "replace", "remove"}:
        return record
    work.backup = backup_file(options.config_dir, vendor, work.target.config_file, deps.now())
    if work.action in {"replace", "remove"}:
        _run_checked(work, "remove", options.command, deps)
    if work.action in {"add", "replace"}:
        _run_checked(work, "add", options.command, deps)
    try:
        servers = read_servers(work.target)
    except UnreadableConfigError as exc:
        raise SetupError(f"写入后无法读取配置: {exc}", f"备份在 {work.backup}") from exc
    entries = dict(record.entries)
    if work.action == "remove":
        if SERVER_NAME in servers:
            raise SetupError(
                f"{vendor.value} 的 orchestra 条目移除后仍在 {work.target.config_file}",
                "手动运行 `" + " ".join(_cli_argv(work, "remove", options.command)) + "`",
            )
        entries.pop(vendor, None)
    else:
        written = servers.get(SERVER_NAME)
        args = personal_entry_args(vendor)
        if written is None or not entry_matches(written, options.command, args):
            raise SetupError(
                f"{vendor.value} CLI 报告成功, 但 {work.target.config_file} 里的 orchestra "
                "条目与预期不同",
                "运行 `orchestra setup` 查看当前状态",
            )
        entries[vendor] = RegisteredEntry(
            command=options.command,
            args=tuple(args),
            config_file=str(work.target.config_file),
            installed_at=deps.now(),
        )
    return record.model_copy(update={"entries": entries})


def _apply_skill(
    work: _VendorWork, options: SetupOptions, deps: SetupDeps, record: SetupRecord
) -> SetupRecord:
    path = work.skill_path
    vendor = work.target.vendor
    if path is None or work.skill_action not in {"add", "replace", "remove"}:
        return record
    skills = dict(record.skills)
    if work.skill_action == "remove":
        path.unlink(missing_ok=True)
        if path.parent.is_dir() and not any(path.parent.iterdir()):
            path.parent.rmdir()
        skills.pop(vendor, None)
    else:
        backup_file(options.config_dir, vendor, path, deps.now())
        text = personal_skill_text()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        skills[vendor] = InstalledSkill(path=str(path), sha256=_sha(text))
    return record.model_copy(update={"skills": skills})


# ---------------------------------------------------------------------------- notify hooks


def _plan_hooks(
    vendor: Vendor, options: SetupOptions, deps: SetupDeps, record: SetupRecord
) -> HooksPlan | None:
    """The notify hooks (Codex and agy only); ``None`` when nothing asks for them."""
    recorded = record.hooks.get(vendor)
    if not options.notify_hooks and not (options.uninstall and recorded is not None):
        return None
    if vendor not in HOOK_VENDORS:
        return plan_not_applicable(vendor)
    file = hooks_file_for(vendor_target(vendor, options, deps).config_file)
    if options.uninstall:
        return plan_uninstall(vendor, file, deps.executable, recorded)
    return plan_install(vendor, file, deps.executable, recorded)


def _apply_hooks(
    work: _VendorWork, options: SetupOptions, deps: SetupDeps, record: SetupRecord
) -> SetupRecord:
    plan = work.hooks
    vendor = work.target.vendor
    if plan is None or plan.file is None or plan.action == "blocked":
        return record
    hooks = dict(record.hooks)
    if plan.new_data is not None:
        path = plan.file
        try:
            plan.backup = write_hooks_file(
                path,
                plan.new_data,
                lambda p: backup_file(options.config_dir, vendor, p, deps.now()),
            )
        except HookFileError as exc:
            raise SetupError(
                str(exc), "运行 `orchestra setup --notify-hooks` 查看当前状态"
            ) from exc
        if not options.uninstall:
            hooks[vendor] = NotifyHooksRecord(
                file=str(path), events=plan.recorded_after, installed_at=deps.now()
            )
    if options.uninstall and plan.drop_record:
        hooks.pop(vendor, None)
    return record.model_copy(update={"hooks": hooks})


# ---------------------------------------------------------------------------- autostart


@dataclass
class _AutostartWork:
    location: str
    current: str | None
    wanted: str | None
    ours: bool
    action: SetupAction
    detail: str | None = None


def _plan_autostart(
    options: SetupOptions, deps: SetupDeps, record: SetupRecord
) -> _AutostartWork | None:
    recorded = record.autostart
    if not options.autostart and not (options.uninstall and recorded is not None):
        return None
    location = f"{deps.autostart.location}\\{AUTOSTART_NAME}"
    try:
        current = deps.autostart.read(AUTOSTART_NAME)
    except AutostartError as exc:
        return _AutostartWork(location, None, None, ours=False, action="blocked", detail=exc.reason)
    wanted: str | None = None
    if not options.uninstall:
        try:
            wanted = autostart_command(options.config_dir, executable=deps.executable)
        except AutostartError as exc:
            return _AutostartWork(
                location, current, None, ours=False, action="blocked", detail=exc.reason
            )
    ours = current is not None and (
        current == wanted or (recorded is not None and current == recorded.value)
    )
    work = _AutostartWork(location, current, wanted, ours=ours, action="none")
    if options.uninstall:
        if current is None:
            work.action = "none"
        elif ours:
            work.action = "remove"
        else:
            work.action = "keep"
            work.detail = "该启动项不是 setup 写入的 (或已被改过), 保留不动"
    elif current is None:
        work.action = "add"
    elif current == wanted:
        work.action = "keep"
    elif ours or options.replace:
        work.action = "replace"
    else:
        work.action = "blocked"
        work.detail = "同名启动项已存在且内容不同; 确认替换请加 --replace"
    return work


def _apply_autostart(
    work: _AutostartWork | None, deps: SetupDeps, record: SetupRecord
) -> SetupRecord:
    if work is None or work.action not in {"add", "replace", "remove"}:
        return record
    if work.action == "remove":
        deps.autostart.delete(AUTOSTART_NAME)
        return record.model_copy(update={"autostart": None})
    if work.wanted is None:
        return record
    deps.autostart.write(AUTOSTART_NAME, work.wanted)
    return record.model_copy(
        update={
            "autostart": AutostartRecord(
                name=AUTOSTART_NAME, value=work.wanted, installed_at=deps.now()
            )
        }
    )


# ---------------------------------------------------------------------------- the run


def run_setup(options: SetupOptions, deps: SetupDeps) -> SetupReport:
    """Preview (default) or apply / uninstall. Returns what was found and done."""
    record = load_record(options.config_dir)
    works = [_plan_vendor(v, options, deps, record) for v in options.vendors]
    for work in works:
        work.hooks = _plan_hooks(work.target.vendor, options, deps, record)
    auto = _plan_autostart(options, deps, record)
    errors: list[str] = []
    if options.apply:
        for work in works:
            try:
                record = _apply_vendor(work, options, deps, record)
                record = _apply_skill(work, options, deps, record)
            except (SetupError, OSError) as exc:
                work.detail = str(exc)
                work.action = "blocked"
                errors.append(str(exc))
            try:
                record = _apply_hooks(work, options, deps, record)
            except (SetupError, OSError) as exc:
                if work.hooks is not None:
                    work.hooks.action = "blocked"
                    work.hooks.detail = str(exc)
                errors.append(str(exc))
            save_record(options.config_dir, record)
        try:
            record = _apply_autostart(auto, deps, record)
        except AutostartError as exc:
            if auto is not None:
                auto.action = "blocked"
                auto.detail = exc.reason
            errors.append(str(exc))
        save_record(options.config_dir, record)
    if options.uninstall:
        mode: Literal["preview", "apply", "uninstall-preview", "uninstall"] = (
            "uninstall" if options.apply else "uninstall-preview"
        )
    else:
        mode = "apply" if options.apply else "preview"
    blocked = any(
        w.action == "blocked"
        or w.skill_action == "blocked"
        or (w.hooks is not None and w.hooks.action == "blocked")
        for w in works
    ) or (auto is not None and auto.action == "blocked")
    return SetupReport(
        mode=mode,
        command=options.command,
        args_template=("mcp", "--personal", "--harness", "<vendor>"),
        vendors=tuple(_vendor_view(w, options) for w in works),
        autostart=_autostart_view(auto),
        record=str(record_path(options.config_dir)),
        ok=not blocked and not errors,
    )


def _vendor_view(work: _VendorWork, options: SetupOptions) -> VendorSetup:
    value = work.entry_value if work.entry in {"ours", "conflict"} else None
    command = value.get("command") if value is not None else None
    raw_args = value.get("args") if value is not None else None
    return VendorSetup(
        vendor=work.target.vendor,
        method=work.target.method,
        scope=work.target.scope,
        config_file=str(work.target.config_file),
        cli=" ".join(work.cli_argv) if work.cli_argv else None,
        entry=work.entry,
        entry_command=command if isinstance(command, str) else None,
        entry_args=tuple(str(a) for a in cast("list[object]", raw_args))
        if isinstance(raw_args, list)
        else (),
        other_servers=work.others,
        action=work.action,
        detail=work.detail,
        backup=str(work.backup) if work.backup else None,
        skill_path=str(work.skill_path) if work.skill_path else None,
        skill=work.skill if (options.skill or work.skill_path) else "not_requested",
        skill_action=work.skill_action,
        hooks=work.hooks.view() if work.hooks is not None else None,
    )


def _autostart_view(work: _AutostartWork | None) -> AutostartSetup | None:
    if work is None:
        return None
    return AutostartSetup(
        location=work.location,
        installed=work.current is not None,
        ours=work.ours,
        action=work.action,
        command=work.wanted,
        detail=work.detail,
    )


# ---------------------------------------------------------------------------- output

_ACTION_TEXT: dict[str, str] = {
    "none": "无需改动",
    "add": "添加",
    "replace": "替换",
    "remove": "移除",
    "keep": "保留",
    "blocked": "未执行",
    "skipped": "跳过",
}


def _format_hooks(h: HookSetup, *, applied: bool) -> list[str]:
    verb = _ACTION_TEXT[h.action]
    if not applied and h.action in {"add", "replace", "remove"}:
        verb = "将" + verb
    lines = [f"    结果通知钩子: {verb}" + (f" ({h.file})" if h.file else "")]
    if h.command_template:
        lines.append(f"      命令: {h.command_template}")
    for e in h.events:
        extra = f": {e.detail}" if e.detail else ""
        lines.append(f"      {e.event}: {_ACTION_TEXT[e.action]}{extra}")
    if h.detail:
        lines.append(f"      说明: {h.detail}")
    if h.backup:
        lines.append(f"      备份: {h.backup}")
    lines.extend(f"      注意: {n}" for n in h.notes)
    return lines


def format_report(report: SetupReport) -> str:
    applied = report.mode in {"apply", "uninstall"}
    head = {
        "preview": "预览 (未改动任何文件; 加 --apply 执行)",
        "apply": "已执行",
        "uninstall-preview": "卸载预览 (未改动任何文件; 加 --apply 执行)",
        "uninstall": "已卸载",
    }[report.mode]
    lines = [f"orchestra setup: {head}"]
    lines.append(f"  个人入口: {report.command} {' '.join(report.args_template)}")
    for v in report.vendors:
        verb = _ACTION_TEXT[v.action] if applied else "将" + _ACTION_TEXT[v.action]
        if v.action in {"none", "keep", "blocked", "skipped"}:
            verb = _ACTION_TEXT[v.action]
        lines.append(f"- {v.vendor.value}: {verb}  [{v.method}, 作用域 {v.scope}]")
        lines.append(f"    配置: {v.config_file}")
        lines.append(f"    CLI: {v.cli or '未找到'}")
        entry = {
            "absent": "无",
            "ours": "Orchestra 个人入口",
            "conflict": "冲突 (已有不同的 orchestra 条目)",
            "unreadable": "无法读取",
        }[v.entry]
        lines.append(f"    orchestra 条目: {entry}")
        if v.entry_command is not None:
            lines.append(f"      现有: {v.entry_command} {' '.join(v.entry_args)}")
        names = ", ".join(v.other_servers) if v.other_servers else "无"
        lines.append(f"    其他 MCP 服务器 (仅名称, 不受影响): {names}")
        if v.detail:
            lines.append(f"    说明: {v.detail}")
        if v.backup:
            lines.append(f"    备份: {v.backup}")
        if v.skill_path or v.skill_action == "skipped":
            where = v.skill_path or "agy 的用户级 skill 目录未经验证, 不写"
            lines.append(f"    Skill: {_ACTION_TEXT[v.skill_action]} ({where})")
        if v.hooks is not None:
            lines.extend(_format_hooks(v.hooks, applied=applied))
    if report.autostart is not None:
        a = report.autostart
        lines.append(f"- 登录自启: {_ACTION_TEXT[a.action]} [{a.location}]")
        if a.command:
            lines.append(f"    命令: {a.command}")
        if a.detail:
            lines.append(f"    说明: {a.detail}")
    lines.append(
        "项目里已有的 .mcp.json / .codex/config.toml / skills 不受影响; 在这些项目里项目级 "
        "orchestra 条目优先于用户级条目."
    )
    if not report.ok:
        lines.append("有未执行的项目, 见上面的说明.")
    return "\n".join(lines)


def setup_command(  # noqa: PLR0917 - one parameter per CLI flag
    ctx: typer.Context,
    apply: Annotated[
        bool, typer.Option("--apply", help="Make the changes (default: preview).")
    ] = False,
    uninstall: Annotated[
        bool, typer.Option("--uninstall", help="Remove what setup wrote (with --apply).")
    ] = False,
    replace: Annotated[
        bool, typer.Option("--replace", help="Replace a different existing orchestra entry.")
    ] = False,
    autostart: Annotated[
        bool, typer.Option("--autostart", help="Also start the personal service at login.")
    ] = False,
    skill: Annotated[bool, typer.Option("--skill", help="Also install the short skill.")] = False,
    notify_hooks: Annotated[
        bool,
        typer.Option(
            "--notify-hooks",
            help="Also install result-notification hooks for Codex and agy (off by default).",
        ),
    ] = False,
    vendor: Annotated[
        list[Vendor] | None, typer.Option("--vendor", help="Only this vendor (repeatable).")
    ] = None,
    command: Annotated[
        str | None, typer.Option("--command", help="Command that starts Orchestra.")
    ] = None,
    config_dir: Annotated[
        Path | None, typer.Option("--config-dir", help="Orchestra configuration directory.")
    ] = None,
    claude_config_dir: Annotated[
        Path | None, typer.Option("--claude-config-dir", help="Claude Code config folder.")
    ] = None,
    codex_home: Annotated[
        Path | None, typer.Option("--codex-home", help="Codex home folder (CODEX_HOME).")
    ] = None,
    agy_dir: Annotated[
        Path | None, typer.Option("--agy-dir", help="agy (Gemini) folder (--gemini_dir).")
    ] = None,
    as_json: Annotated[bool, typer.Option("--json", help="Print JSON.")] = False,
) -> None:
    """Preview, install or uninstall the user-level personal entry in Claude Code, Codex and
    agy (preview unless --apply)."""
    obj = ctx.obj
    deps = obj if isinstance(obj, SetupDeps) else SetupDeps()
    options = SetupOptions(
        config_dir=config_dir if config_dir is not None else default_config_dir(),
        command=command or resolve_orchestra_command(which=deps.which),
        vendors=tuple(vendor) if vendor else tuple(Vendor),
        apply=apply,
        uninstall=uninstall,
        replace=replace,
        autostart=autostart,
        skill=skill,
        notify_hooks=notify_hooks,
        claude_config_dir=claude_config_dir,
        codex_home=codex_home,
        agy_dir=agy_dir,
    )
    try:
        report = run_setup(options, deps)
    except SetupError as exc:
        typer.echo(f"错误: {exc.reason}\n建议: {exc.hint}", err=True)
        raise typer.Exit(code=1) from None
    if as_json:
        echo_json(report)
    else:
        typer.echo(format_report(report))
    if options.apply and not report.ok:
        raise typer.Exit(code=1)
