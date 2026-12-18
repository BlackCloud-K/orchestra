"""Project files for the console: safe reads under ``.orchestra/`` and uploads (CON-02/03)."""

import re
import secrets
from datetime import datetime
from pathlib import Path

from orchestra.schemas.api import UploadKind

WORK_DIR = ".orchestra"
UPLOAD_DIR = "uploads"
MAX_NAME_LENGTH = 100
_ILLEGAL = re.compile(r'[<>:"/\|?*\x00-\x1f\x7f]')
_KINDS: dict[str, UploadKind] = {
    **dict.fromkeys(("png", "jpg", "jpeg", "gif", "webp"), "image"),
    "pdf": "pdf",
    **dict.fromkeys(("csv", "tsv", "xlsx", "xls"), "table"),
    **dict.fromkeys(
        (
            "txt", "md", "json", "yaml", "yml", "toml", "py", "js", "ts", "html", "css", "xml",
            "log", "ini", "rs", "go", "java", "c", "h", "cpp", "sh", "ps1", "sql",
        ),
        "text",
    ),
}  # fmt: skip


def resolve_readable(project: Path, relative: str) -> Path | None:
    """The file at ``relative`` if it resolves inside ``<project>/.orchestra``, else ``None``."""
    if not relative or "\x00" in relative:
        return None
    candidate = Path(relative)
    if candidate.is_absolute() or candidate.drive or candidate.root:
        return None
    try:
        root = (project / WORK_DIR).resolve()
        target = (project / candidate).resolve()
    except (OSError, ValueError):
        return None
    return target if target.is_relative_to(root) else None


def sanitize_name(raw: str) -> str:
    """Base name only, no characters Windows rejects, at most ``MAX_NAME_LENGTH`` long."""
    base = raw.replace("\\", "/").rsplit("/", 1)[-1]
    base = _ILLEGAL.sub("_", base).strip(" .")
    if not base:
        return "upload"
    if len(base) > MAX_NAME_LENGTH:
        stem, dot, ext = base.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            base = stem[: MAX_NAME_LENGTH - len(ext) - 1] + "." + ext
        else:
            base = base[:MAX_NAME_LENGTH]
    return base


def kind_of(name: str, media_type: str) -> UploadKind:
    ext = name.rpartition(".")[2].lower() if "." in name else ""
    if ext in _KINDS:
        return _KINDS[ext]
    base = media_type.split(";", 1)[0].strip().lower()
    if base.startswith("image/"):
        return "image"
    if base == "application/pdf":
        return "pdf"
    if base.startswith("text/"):
        return "text"
    return "other"


def upload_target(project: Path, name: str, now: datetime) -> Path:
    """A fresh path ``.orchestra/uploads/<YYYYMMDD>/<8 hex>-<name>``; the folder is created."""
    folder = project / WORK_DIR / UPLOAD_DIR / now.strftime("%Y%m%d")
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{secrets.token_hex(4)}-{name}"
