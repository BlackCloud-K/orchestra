"""What the ``UserPromptSubmit`` hook of a native Claude Code tells the model (T-084, B6).

The hook's standard output goes into the model's context, so it says something only when there
is news: an approval waiting for the user, a work order that finished, failed or asked since the
last notice, an unattended run that started or ended. The composing is pure; the cursor (what
was already said) is a small JSON file per session below the Orchestra configuration directory.
"""

import hashlib
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from orchestra.schemas.api import StatusView
from orchestra.schemas.events import Event, EventType

log = logging.getLogger(__name__)

CURSOR_DIR = "hook-cursors"
MAX_LINES = 3
MAX_TASKS_SHOWN = 4

TASK_EVENTS = {
    EventType.TASK_VERIFIED: "完成",
    EventType.TASK_FAILED: "失败",
    EventType.TASK_BLOCKED: "提出了问题",
}


class Cursor(BaseModel):
    """What the hook has already told this session."""

    model_config = ConfigDict(extra="ignore")

    seq: int = 0
    approvals: tuple[str, ...] = ()
    """The approvals that were waiting at the last notice (each is announced once)."""


@dataclass(frozen=True, slots=True)
class Notice:
    lines: tuple[str, ...]
    cursor: Cursor


def cursor_path(config_dir: Path, session_key: str) -> Path:
    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:24]
    return config_dir / CURSOR_DIR / f"{digest}.json"


def load_cursor(path: Path) -> Cursor | None:
    """The saved cursor; ``None`` when there is none or it cannot be read."""
    try:
        return Cursor.model_validate_json(path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError):
        return None


def save_cursor(path: Path, cursor: Cursor) -> None:
    """Write the cursor; a failure is logged, never raised (the hook must not fail)."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(cursor.model_dump(mode="json")), encoding="utf-8", newline="\n")
    except OSError:
        log.debug("could not save the hook cursor %s", path, exc_info=True)


def _task_line(events: Sequence[Event]) -> str | None:
    by_word: dict[str, list[str]] = {}
    for event in events:
        word = TASK_EVENTS.get(event.type)
        task = event.payload.get("task")
        if word is None or not isinstance(task, str):
            continue
        found = by_word.setdefault(word, [])
        if task not in found:
            found.append(task)
    if not by_word:
        return None
    parts: list[str] = []
    for word, tasks in by_word.items():
        shown = "、".join(tasks[:MAX_TASKS_SHOWN])
        more = f" 等 {len(tasks)} 个" if len(tasks) > MAX_TASKS_SHOWN else ""
        parts.append(f"{shown}{more} {word}")
    return f"[Orchestra] 工单进展: {'; '.join(parts)}。用 `orchestra wait` 查看详情。"


def _unattended_line(events: Sequence[Event]) -> str | None:
    last = [
        e.type
        for e in events
        if e.type in (EventType.UNATTENDED_STARTED, EventType.UNATTENDED_ENDED)
    ]
    if not last:
        return None
    if last[-1] is EventType.UNATTENDED_ENDED:
        return "[Orchestra] 无人值守运行已结束, 早报在控制台里。"
    return "[Orchestra] 无人值守运行已开始。"


def compose(status: StatusView, events: Sequence[Event], cursor: Cursor | None) -> Notice:
    """The notice for this prompt and the cursor to save. Without a cursor (the first prompt of
    the session) only the approvals still waiting are mentioned."""
    waiting = tuple(str(a.id) for a in status.pending_approvals)
    known: set[str] = set(cursor.approvals) if cursor is not None else set()
    fresh = [a for a in waiting if a not in known]
    lines: list[str] = []
    if fresh:
        lines.append(
            f"[Orchestra] 有 {len(waiting)} 项审批在等用户处理, 用户可在控制台或 "
            "`orchestra status` 里看到。"
        )
    next_seq = status.seq
    if cursor is not None:
        mine = [e for e in events if e.seq > cursor.seq]
        for line in (_task_line(mine), _unattended_line(mine)):
            if line is not None:
                lines.append(line)
        next_seq = mine[-1].seq if mine else cursor.seq
    return Notice(tuple(lines[:MAX_LINES]), Cursor(seq=next_seq, approvals=waiting))
