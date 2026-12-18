"""Optional notify hooks for Codex and agy (``orchestra setup --notify-hooks``, T-122).

The hook command is ``<python> -m orchestra.hooknotify --harness <codex|agy> --event <event>``
(defined by T-121; this module only writes the command line into the vendor's user-level hooks
file and never imports it):

* Codex: ``<CODEX_HOME>/hooks.json``, ``{"hooks": {"<Event>": [{"matcher"?, "hooks": [E]}]}}``.
  Changed hooks run only after the user trusts them with ``/hooks`` in Codex; setup neither
  trusts them nor writes any trust record.
* agy: ``<agy dir>/config/hooks.json``, ``{"orchestra-notify": {"<Event>": [E]}}``. The
  user-level location comes from the documentation and is not verified against a real agy.

``E`` is ``{"type": "command", "command": ..., "timeout": ...}``. Everything else in the file is
kept as it is; an unparseable file is never rewritten. Uninstalling removes only entries that
still equal what setup recorded.
"""

import copy
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

from orchestra.cli.plugin import shell_free_path
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    HookEventRecord,
    HookEventSetup,
    HookSetup,
    HookState,
    NotifyHooksRecord,
    SetupAction,
)

HOOKS_FILE_NAME = "hooks.json"
HOOK_MODULE = "orchestra.hooknotify"
AGY_GROUP = "orchestra-notify"
CODEX_TIMEOUT_SECONDS = 20
AGY_TIMEOUT_SECONDS = 10

HOOK_VENDORS = (Vendor.CODEX, Vendor.AGY)

_CODEX_EVENTS: tuple[tuple[str, str | None], ...] = (
    ("UserPromptSubmit", None),
    ("PostToolUse", ".*"),
    ("Stop", None),
)
_AGY_EVENTS = ("PreInvocation", "Stop")

COST_NOTE = (
    "PostToolUse / PreInvocation 每次触发都会多运行一个进程, 约 0.2 秒 (具体以实测为准); "
    "Stop 钩子会让发起方多续写一轮, 额外消耗发起方的额度"
)
CODEX_TRUST_NOTE = (
    "新增或改动的钩子要在 Codex 里输入 /hooks 信任后才会运行; setup 不替你信任, "
    "也不写 config.toml 里的任何信任记录"
)
AGY_LOCATION_NOTE = "agy 用户级钩子文件的位置来自官方文档, 尚未实测"
CLAUDE_NOTE = "Claude Code 走 MCP Tasks 通知结果, 不需要也不安装钩子"


class HookFileError(Exception):
    """The hooks file cannot be used as it is; the message says why and what to do."""


# ---------------------------------------------------------------------------- wanted entries


def hooks_file_for(config_file: Path) -> Path:
    """The user-level hooks file next to a vendor's MCP configuration file."""
    return config_file.parent / HOOKS_FILE_NAME


def hook_command(executable: str, vendor: Vendor, event: str) -> str:
    python = shell_free_path(Path(executable))
    return f"{python} -m {HOOK_MODULE} --harness {vendor.value} --event {event}"


def command_template(executable: str, vendor: Vendor) -> str:
    return hook_command(executable, vendor, "<event>")


def wanted_events(vendor: Vendor, executable: str) -> tuple[HookEventRecord, ...]:
    if vendor is Vendor.CODEX:
        return tuple(
            HookEventRecord(
                event=event,
                command=hook_command(executable, vendor, event),
                timeout=CODEX_TIMEOUT_SECONDS,
                matcher=matcher,
            )
            for event, matcher in _CODEX_EVENTS
        )
    return tuple(
        HookEventRecord(
            event=event,
            command=hook_command(executable, vendor, event),
            timeout=AGY_TIMEOUT_SECONDS,
        )
        for event in _AGY_EVENTS
    )


def _entry(rec: HookEventRecord) -> dict[str, Any]:
    return {"type": "command", "command": rec.command, "timeout": rec.timeout}


def _item(vendor: Vendor, rec: HookEventRecord) -> dict[str, Any]:
    """What goes into an event's list: a group for Codex, the entry itself for agy."""
    if vendor is not Vendor.CODEX:
        return _entry(rec)
    group: dict[str, Any] = {}
    if rec.matcher is not None:
        group["matcher"] = rec.matcher
    group["hooks"] = [_entry(rec)]
    return group


# ---------------------------------------------------------------------------- reading


class _DuplicateKeyError(ValueError):
    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """An object of a hooks file; a key twice in one object is refused, since rewriting the
    file would keep only the last of them (M2 integration review, item 6)."""
    found: dict[str, Any] = {}
    for key, value in pairs:
        if key in found:
            raise _DuplicateKeyError(key)
        found[key] = value
    return found


def read_hooks_file(path: Path) -> dict[str, Any]:
    """The parsed hooks file (``{}`` when it is missing or empty)."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise HookFileError(f"无法读取 {path}: {exc}. 建议: 检查文件权限后重试") from exc
    if not text.strip():
        return {}
    try:
        data: object = json.loads(text, object_pairs_hook=_unique_keys)
    except json.JSONDecodeError as exc:
        raise HookFileError(
            f"{path} 不是有效的 JSON ({exc.msg}). 建议: 先修好该文件再运行, setup 不会改写它"
        ) from exc
    except _DuplicateKeyError as exc:
        raise HookFileError(
            f"{path} 的同一个对象里键 {exc.key!r} 出现了不止一次, 改写会丢掉其中一份. "
            "建议: 合并或删掉重复的键后再运行, setup 不会改写它"
        ) from exc
    if not isinstance(data, dict):
        raise HookFileError(f"{path} 的顶层不是对象. 建议: 先修好该文件再运行, setup 不会改写它")
    return cast("dict[str, Any]", data)


def _container_key(vendor: Vendor) -> str:
    return "hooks" if vendor is Vendor.CODEX else AGY_GROUP


def _container(vendor: Vendor, data: dict[str, Any], path: Path, *, create: bool) -> dict[str, Any]:
    key = _container_key(vendor)
    found = data.get(key)
    if found is None:
        if not create:
            return {}
        fresh: dict[str, Any] = {}
        data[key] = fresh
        return fresh
    if not isinstance(found, dict):
        raise HookFileError(f"{path} 里的 {key} 不是对象. 建议: 先修好该文件再运行")
    return cast("dict[str, Any]", found)


def _items(container: dict[str, Any], event: str, path: Path) -> list[Any] | None:
    found = container.get(event)
    if found is None:
        return None
    if not isinstance(found, list):
        raise HookFileError(f"{path} 里 {event} 的值不是数组. 建议: 先修好该文件再运行")
    return cast("list[Any]", found)


def _items_or_new(container: dict[str, Any], event: str, path: Path) -> list[Any]:
    found = _items(container, event, path)
    if found is not None:
        return found
    fresh: list[Any] = []
    container[event] = fresh
    return fresh


def _commands(vendor: Vendor, items: list[Any]) -> list[str]:
    """The command of every hook in an event's list."""
    hooks: list[Any] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        body = cast("dict[str, Any]", item)
        if vendor is Vendor.CODEX:
            inner = body.get("hooks")
            if isinstance(inner, list):
                hooks.extend(cast("list[Any]", inner))
        else:
            hooks.append(body)
    found: list[str] = []
    for hook in hooks:
        if isinstance(hook, dict):
            command = cast("dict[str, Any]", hook).get("command")
            if isinstance(command, str):
                found.append(command)
    return found


def _find_exact(vendor: Vendor, items: list[Any], rec: HookEventRecord) -> int | None:
    wanted = _item(vendor, rec)
    for index, item in enumerate(items):
        if item == wanted:
            return index
    return None


def _looks_ours(vendor: Vendor, items: list[Any]) -> bool:
    return any(HOOK_MODULE in command for command in _commands(vendor, items))


def _state(
    vendor: Vendor, data: dict[str, Any], file: Path, recorded: NotifyHooksRecord | None
) -> tuple[HookState, str | None]:
    """Where the file stands against the setup record."""
    container = _container(vendor, data, file, create=False)
    if recorded is None:
        for event, value in container.items():
            if isinstance(value, list) and _looks_ours(vendor, cast("list[Any]", value)):
                return "mismatch", f"文件里有 Orchestra 的钩子命令 ({event}), 但没有 setup 记录"
        return "not_installed", None
    if Path(recorded.file) != file:
        return "mismatch", f"安装记录里的钩子文件是 {recorded.file}, 与现在的 {file} 不一致"
    missing: list[str] = []
    for rec in recorded.events:
        items = _items(container, rec.event, file)
        if items is None or _find_exact(vendor, items, rec) is None:
            missing.append(rec.event)
    if missing:
        return "mismatch", f"记录里的条目不在文件里或已被改动: {', '.join(missing)}"
    return "installed", None


def hooks_state(
    vendor: Vendor, file: Path, recorded: NotifyHooksRecord | None
) -> tuple[HookState, str | None]:
    """The state of the notify hooks for ``orchestra doctor --personal``. Reads one file."""
    if vendor not in HOOK_VENDORS:
        return "not_applicable", CLAUDE_NOTE
    try:
        data = read_hooks_file(file)
        return _state(vendor, data, file, recorded)
    except HookFileError as exc:
        return "unreadable", str(exc)


# ---------------------------------------------------------------------------- planning


@dataclass
class HooksPlan:
    vendor: Vendor
    file: Path | None
    state: HookState
    action: SetupAction
    template: str | None = None
    events: list[HookEventSetup] = field(default_factory=list[HookEventSetup])
    detail: str | None = None
    backup: Path | None = None
    new_data: dict[str, Any] | None = None
    """The whole file to write; ``None``: nothing to write."""
    recorded_after: tuple[HookEventRecord, ...] = ()
    drop_record: bool = False
    """After an uninstall: forget the setup record of this vendor's hooks."""

    def view(self) -> HookSetup:
        notes: tuple[str, ...]
        if self.vendor is Vendor.CODEX:
            notes = (COST_NOTE, CODEX_TRUST_NOTE)
        elif self.vendor is Vendor.AGY:
            notes = (COST_NOTE, AGY_LOCATION_NOTE)
        else:
            notes = (CLAUDE_NOTE,)
        return HookSetup(
            file=str(self.file) if self.file else None,
            state=self.state,
            action=self.action,
            command_template=self.template,
            events=tuple(self.events),
            detail=self.detail,
            backup=str(self.backup) if self.backup else None,
            notes=notes,
        )


def plan_not_applicable(vendor: Vendor) -> HooksPlan:
    return HooksPlan(vendor, None, "not_applicable", "skipped", detail=CLAUDE_NOTE)


def _blocked(
    vendor: Vendor, file: Path, template: str, exc: HookFileError, state: HookState
) -> HooksPlan:
    return HooksPlan(vendor, file, state, "blocked", template, detail=str(exc))


def plan_install(
    vendor: Vendor, file: Path, executable: str, recorded: NotifyHooksRecord | None
) -> HooksPlan:
    """Add what is missing, keep what is there. Nothing is written here."""
    template = command_template(executable, vendor)
    try:
        data = read_hooks_file(file)
        state, state_detail = _state(vendor, data, file, recorded)
        data = copy.deepcopy(data)
        container = _container(vendor, data, file, create=True)
        same_file = recorded is not None and Path(recorded.file) == file
        prior = {r.event: r for r in recorded.events} if recorded and same_file else {}
        after = dict(prior)
        events: list[HookEventSetup] = []
        for rec in wanted_events(vendor, executable):
            items = _items_or_new(container, rec.event, file)
            if rec.command in _commands(vendor, items):
                events.append(HookEventSetup(event=rec.event, action="keep", detail="已有相同命令"))
                continue
            old = prior.get(rec.event)
            index = _find_exact(vendor, items, old) if old is not None else None
            if index is not None:
                items[index] = _item(vendor, rec)
                events.append(
                    HookEventSetup(
                        event=rec.event, action="replace", detail="替换 setup 之前写入的条目"
                    )
                )
            else:
                items.append(_item(vendor, rec))
                events.append(HookEventSetup(event=rec.event, action="add", detail=rec.command))
            after[rec.event] = rec
    except HookFileError as exc:
        return _blocked(vendor, file, template, exc, "unreadable")
    changed = any(e.action in {"add", "replace"} for e in events)
    action: SetupAction = "keep"
    if any(e.action == "replace" for e in events):
        action = "replace"
    elif changed:
        action = "add"
    return HooksPlan(
        vendor,
        file,
        state,
        action,
        template,
        events,
        detail=state_detail if state == "mismatch" else None,
        new_data=data if changed else None,
        recorded_after=tuple(after.values()),
    )


def plan_uninstall(
    vendor: Vendor, file: Path, executable: str, recorded: NotifyHooksRecord | None
) -> HooksPlan:
    """Remove the recorded entries that are still exactly as written. Nothing is written here."""
    template = command_template(executable, vendor)
    if recorded is None:
        return HooksPlan(
            vendor,
            file,
            "not_installed",
            "none",
            template,
            detail="没有 setup 的钩子安装记录, 不改动文件里的钩子",
        )
    if Path(recorded.file) != file:
        return HooksPlan(
            vendor,
            file,
            "mismatch",
            "keep",
            template,
            detail=f"钩子文件路径与安装记录 ({recorded.file}) 不一致, 无法确认所有权, 保留不动",
        )
    try:
        data = read_hooks_file(file)
        state, _ = _state(vendor, data, file, recorded)
        data = copy.deepcopy(data)
        container = _container(vendor, data, file, create=False)
        events: list[HookEventSetup] = []
        removed = False
        for rec in recorded.events:
            items = _items(container, rec.event, file)
            index = _find_exact(vendor, items, rec) if items is not None else None
            if items is not None and index is not None:
                del items[index]
                removed = True
                events.append(HookEventSetup(event=rec.event, action="remove"))
                if not items:
                    del container[rec.event]
            elif items is not None and _looks_ours(vendor, items):
                events.append(
                    HookEventSetup(
                        event=rec.event,
                        action="keep",
                        detail="条目已被改动 (不再与 setup 写入的完全一致), 保留不动",
                    )
                )
            else:
                events.append(
                    HookEventSetup(event=rec.event, action="none", detail="条目已不在文件里")
                )
        if removed and not container:
            data.pop(_container_key(vendor), None)
    except HookFileError as exc:
        return _blocked(vendor, file, template, exc, "unreadable")
    action: SetupAction = "none"
    if removed:
        action = "remove"
    elif any(e.action == "keep" for e in events):
        action = "keep"
    return HooksPlan(
        vendor,
        file,
        state,
        action,
        template,
        events,
        new_data=data if removed else None,
        drop_record=True,
    )


# ---------------------------------------------------------------------------- writing


def write_hooks_file(
    path: Path, data: dict[str, Any], backup: Callable[[Path], Path | None]
) -> Path | None:
    """Back the file up, write ``data`` and read it back. Returns the backup, if any."""
    saved = backup(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".orchestra-tmp")
    tmp.write_text(
        json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n"
    )
    tmp.replace(path)
    if read_hooks_file(path) != data:
        raise HookFileError(f"写入后 {path} 的内容与预期不同. 建议: 备份在 {saved}, 请检查该文件")
    return saved
