"""The conversation history file members may read (T-164, architecture 13).

One Markdown file per conversation under ``<state dir>/console/history/``: every public
message in order, never a sealed (unrevealed blind) one. :func:`render_history` and
:func:`with_history_pointer` are pure; :func:`write_history` is the effect, called by the turn
runner after the events it depends on are written and before the package is sent.
"""

import contextlib
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from orchestra.kernel.console.delivery import author_label
from orchestra.schemas.console import (
    ConversationId,
    DeliveryPackage,
    PublicMessage,
    UploadId,
)

HISTORY_DIR = "history"
"""The folder name under the console store root."""


def history_file(history_dir: Path, conversation: ConversationId) -> Path:
    return history_dir / f"{conversation}.md"


def render_history(
    conversation: ConversationId,
    messages: Sequence[PublicMessage],
    attachment_path: Callable[[UploadId], Path | None],
    names: Mapping[str, str] | None = None,
) -> str:
    """The Markdown of ``conversation``'s public messages; sealed messages are left out."""
    lines = [
        f"# 群聊记录 {conversation}",
        "",
        "这是本对话全部已公开的消息, 按顺序排列; 尚未揭晓的盲答不在其中. 只读, 请勿修改.",
    ]
    for message in sorted(messages, key=lambda m: m.seq):
        if message.sealed or message.audience is not None:
            continue  # T-181: a delegation notice is for one member, not for the record
        lines += [
            "",
            f"### 第 {message.round} 轮 · {author_label(message.author, names)} · {message.id}",
            "",
        ]
        for quote in message.quotes:
            lines.append(f"> 引用 {quote.message} ({author_label(quote.author, names)})")
        lines.append(message.text)
        if message.attachments:
            shown = [
                str(path) if (path := attachment_path(att)) is not None else att
                for att in message.attachments
            ]
            lines += ["", "附件: " + ", ".join(shown)]
    return "\n".join(lines) + "\n"


def needs_history_pointer(package: DeliveryPackage, *, fresh_session: bool) -> bool:
    """Whether the member may lack context: the package left older messages out, or the member
    starts a new (not resumed) session after an earlier one was lost (``fresh_session``)."""
    return bool(package.omitted) or fresh_session


def with_history_pointer(package: DeliveryPackage, path: Path) -> DeliveryPackage:
    """``package`` with a leading line that names the history file (no history is copied)."""
    note = (
        f"[提示: 本对话的完整公开记录保存在 {path} . 如需更早的上下文, 可以读取该文件; "
        "该文件只读, 不要修改.]"
    )
    return package.model_copy(update={"text": f"{note}\n\n{package.text}"})


def write_history(path: Path, text: str) -> None:
    """Replace ``path`` atomically (temporary file, then rename), UTF-8 with LF."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        tmp.replace(path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink()
