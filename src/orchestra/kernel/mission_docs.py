"""The mission's documents, ``.orchestra/missions/<M>/docs/`` (T-071).

The commander (a hosted brain has no access to ``.orchestra/``) keeps its plan, research notes
and the long briefs of work orders there, through the kernel. ``requirements.md`` is the one name
that lives elsewhere (``missions/<M>/requirements.md``, PRJ-06) and that the review rule governs;
:func:`is_requirements` names it so the command layer can send a write of it down that path.
Everything here only touches files; the events are the command layer's business.
"""

import asyncio
import re
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from orchestra.schemas.common import MissionId

REQUIREMENTS = "requirements.md"
MAX_DOC_BYTES = 200_000
"""One document's size cap, in bytes of UTF-8."""
MAX_DOCS = 200
"""How many documents a mission may keep."""
DOCS_DIR = "docs"
WORKSPACE_DOCS = "docs"
"""Where a work order's referenced documents are copied inside its workspace, below
``.orchestra-task/`` (the executor cannot read ``.orchestra/``)."""

_SEGMENT = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9_-])?"
_NAME = re.compile(rf"^{_SEGMENT}(?:/{_SEGMENT})?$")
_RESERVED = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
MAX_NAME = 100


class DocError(ValueError):
    """A document name or text the kernel refuses; the message names the next step (NFR-20)."""


@dataclass(frozen=True, slots=True)
class DocInfo:
    name: str
    size: int
    sha256: str


def check_name(name: str) -> str:
    """The name if it is a simple relative one: letters, digits, ``-``, ``_`` and ``.``, with at
    most one level of folder. Anything that could leave the folder (``..``, an absolute path, a
    drive letter, a backslash) or that Windows treats specially is refused."""
    problem: str | None = None
    if not name or len(name) > MAX_NAME:
        problem = f"must be 1 to {MAX_NAME} characters long"
    elif "\\" in name or ":" in name or name.startswith("/"):
        problem = "must not hold a backslash, a drive letter or an absolute path"
    elif ".." in name.split("/"):
        problem = "must not climb out of the folder with '..'"
    elif _NAME.fullmatch(name) is None:
        problem = (
            "may hold letters, digits, '-', '_' and '.' only, with at most one level of folder, "
            "and must start and end with a letter, a digit or '_'/'-'"
        )
    elif any(part.split(".", 1)[0].upper() in _RESERVED for part in name.split("/")):
        problem = "is a name Windows reserves"
    if problem is not None:
        raise DocError(
            f"the document name {name!r} {problem}. Use a name like 'plan.md' or 'notes/api.md'"
        )
    return name


def encode(text: str) -> bytes:
    """The text as stored: UTF-8, LF, one final newline. Raises :class:`DocError` when it is too
    big or holds a NUL (a binary file does not belong here)."""
    if "\x00" in text:
        raise DocError("the text holds a NUL character; only text documents are kept")
    data = (text.replace("\r\n", "\n").replace("\r", "\n").rstrip("\n") + "\n").encode("utf-8")
    if len(data) > MAX_DOC_BYTES:
        raise DocError(
            f"the text is {len(data)} bytes; a document is at most {MAX_DOC_BYTES}. "
            "Split it into several documents"
        )
    return data


def is_requirements(name: str) -> bool:
    return name == REQUIREMENTS


def docs_root(root: Path, mission: MissionId) -> Path:
    """``root`` is the project's ``.orchestra`` directory."""
    return root / "missions" / mission / DOCS_DIR


def _path(root: Path, mission: MissionId, name: str) -> Path:
    check_name(name)
    if is_requirements(name):
        return root / "missions" / mission / REQUIREMENTS
    return docs_root(root, mission) / name


async def write_doc(root: Path, mission: MissionId, name: str, data: bytes) -> str:
    """Write the document (replacing an earlier one) and return the digest of its bytes."""
    path = _path(root, mission, name)

    def put() -> None:
        if not path.exists() and len(_walk(root, mission)) >= MAX_DOCS:
            raise DocError(
                f"the mission already keeps {MAX_DOCS} documents. Reuse a name, or ask the user "
                "to clear out old ones"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_name(f".part-{path.name}")
        part.write_bytes(data)
        part.replace(path)

    await asyncio.to_thread(put)
    return sha256(data).hexdigest()


async def read_doc(root: Path, mission: MissionId, name: str) -> str | None:
    """The document's text, or ``None`` when there is none by that name."""
    path = _path(root, mission, name)
    try:
        data = await asyncio.to_thread(path.read_bytes)
    except OSError:
        return None
    return data.decode("utf-8", errors="replace")


def _walk(root: Path, mission: MissionId) -> list[DocInfo]:
    found: list[DocInfo] = []
    base = docs_root(root, mission)
    if base.is_dir():
        for path in sorted(base.rglob("*")):
            relative = path.relative_to(base).as_posix()
            if path.is_file() and not path.name.startswith(".") and _NAME.fullmatch(relative):
                found.append(_info(relative, path))
    requirements = root / "missions" / mission / REQUIREMENTS
    if requirements.is_file():
        found.insert(0, _info(REQUIREMENTS, requirements))
    return found


def _info(name: str, path: Path) -> DocInfo:
    data = path.read_bytes()
    return DocInfo(name=name, size=len(data), sha256=sha256(data).hexdigest())


async def list_docs(root: Path, mission: MissionId) -> tuple[DocInfo, ...]:
    return tuple(await asyncio.to_thread(_walk, root, mission))


def docs_prefix(mission: MissionId) -> str:
    """The path a work order names a document by in ``inputs.files``."""
    return f".orchestra/missions/{mission}/{DOCS_DIR}/"


def workspace_copy(mission: MissionId, entry: str) -> str | None:
    """Where the document named by ``entry`` (an ``inputs.files`` item) is copied to inside the
    workspace, relative to its root, or ``None`` when the entry is not a mission document."""
    prefix = docs_prefix(mission)
    if entry.replace("\\", "/").startswith(prefix):
        return f".orchestra-task/{WORKSPACE_DOCS}/{entry.replace(chr(92), '/')[len(prefix) :]}"
    return None


async def copy_inputs(
    root: Path, mission: MissionId, entries: tuple[str, ...], worktree: Path
) -> tuple[str, ...]:
    """Copy the mission documents a work order names in ``inputs.files`` into its workspace and
    return the entries that could not be copied (a bad name, or no such document). The files
    land below ``.orchestra-task/``, which is never committed."""
    missing: list[str] = []
    for entry in entries:
        target = workspace_copy(mission, entry)
        if target is None:
            continue
        name = entry.replace("\\", "/")[len(docs_prefix(mission)) :]
        try:
            text = await read_doc(root, mission, name)
        except DocError:
            text = None
        if text is None:
            missing.append(entry)
            continue
        destination = worktree / target

        def put(path: Path = destination, body: str = text) -> None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8", newline="\n")

        await asyncio.to_thread(put)
    return tuple(missing)
