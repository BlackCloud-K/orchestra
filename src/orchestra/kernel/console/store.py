"""The private store of the personal Console V2 (W2, architecture 13.4, T-130).

Everything the events must not carry lives here, under ``<personal state dir>/console/``:
texts, titles, paths, member display names, delivery packages, approval details, partial
answers and uploaded files. Each file is written atomically in UTF-8 *before* the event that
names it, so a crash between the two leaves at most an unreferenced file that the next write
of the same id replaces.

Layout (formats in :mod:`orchestra.schemas.console` plus :class:`StoredMember`)::

    projects/<project>.json            StoredProject
    conversations/<conversation>.json  StoredConversation
    members/<member>.json              StoredMember
    messages/<conversation>/<message>.json  StoredMessage
    turns/<turn>.partial.json          StoredPartial
    turns/<turn>.package.json          DeliveryPackage
    approvals/<approval>.json          ApprovalPrompt
    uploads/<upload>/<file name>       the uploaded bytes
"""

import contextlib
import logging
import re
import secrets
import uuid
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Protocol

from pydantic import BaseModel, ValidationError

from orchestra.kernel.console.ports import ConsoleBodies
from orchestra.schemas.common import FrozenModel
from orchestra.schemas.console import (
    ApprovalPrompt,
    ApprovalRef,
    ConversationId,
    DeliveryPackage,
    MemberId,
    MessageId,
    ProjectId,
    StoredConversation,
    StoredMessage,
    StoredPartial,
    StoredProject,
    TurnId,
    UploadId,
    conversation_of,
)

logger = logging.getLogger(__name__)

CONSOLE_DIR = "console"
"""The store's folder under the personal state directory."""

DEFAULT_MAX_UPLOAD_BYTES = 50 * 1024 * 1024

_PATTERNS = {
    "project": re.compile(r"^P-\d{4,}$"),
    "conversation": re.compile(r"^C-\d{4,}$"),
    "member": re.compile(r"^C-\d{4,}\.m\d+$"),
    "message": re.compile(r"^C-\d{4,}\.n\d+$"),
    "turn": re.compile(r"^C-\d{4,}\.t\d+$"),
    "approval": re.compile(r"^C-\d{4,}\.a\d+$"),
    "upload": re.compile(r"^U-[0-9a-f]{16}$"),
}
_UNSAFE_NAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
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
_MAX_NAME = 120


class StoredMember(FrozenModel):
    """``members/<member>.json``: what the page calls a member. Not in an event (a name is
    text the user typed). Proposed for ``schemas/console.py`` (W0)."""

    name: str | None = None


class ConsoleStore(ConsoleBodies, Protocol):
    """:class:`ConsoleBodies` plus the member display name, which ``MemberBody.name`` needs and
    the W0 port does not cover yet. W2's commands and views take this."""

    def write_member(self, member: MemberId, body: StoredMember) -> None: ...
    def read_member(self, member: MemberId) -> StoredMember | None: ...


class ConsoleStoreError(Exception):
    """A stored file is unreadable or an id is malformed; the message says why and what next."""


class UploadTooLargeError(ConsoleStoreError):
    """An upload is over the store's limit (W6: 413)."""


def _checked(kind: str, object_id: str) -> str:
    if not _PATTERNS[kind].fullmatch(object_id):
        raise ConsoleStoreError(
            f"{object_id!r} is not a {kind} id; use the id the console gave out"
        )
    return object_id


def safe_file_name(name: str) -> str:
    """The last path segment of ``name``, without characters Windows refuses, never a device
    name, at most 120 characters; ``file`` when nothing is left."""
    last = PurePosixPath(name.replace("\\", "/")).name
    cleaned = _UNSAFE_NAME.sub("_", last).strip(" .")
    if not cleaned:
        return "file"
    if cleaned.split(".", 1)[0].upper() in _RESERVED:
        cleaned = f"_{cleaned}"
    if len(cleaned) > _MAX_NAME:
        stem, dot, suffix = cleaned.rpartition(".")
        if dot and 0 < len(suffix) < 16 and stem:
            cleaned = f"{stem[: _MAX_NAME - len(suffix) - 1]}.{suffix}"
        else:
            cleaned = cleaned[:_MAX_NAME]
    return cleaned


def _write_atomic(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        tmp.write_bytes(data)
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


class FileConsoleStore:
    """The file store of :class:`ConsoleStore` under ``root`` (``<state dir>/console``).

    ``new_upload_id`` makes the 16 hex digits of an upload id (tests inject it); the default
    is random. Reads return ``None`` for a missing file and raise :class:`ConsoleStoreError`
    for a damaged one. Synchronous and small: callers on the event loop call it directly.
    """

    def __init__(
        self,
        root: Path,
        *,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
        new_upload_id: Callable[[], str] | None = None,
    ) -> None:
        self._root = root
        self._max_upload = max_upload_bytes
        self._new_upload_id = new_upload_id or (lambda: secrets.token_hex(8))

    @property
    def root(self) -> Path:
        return self._root

    # -------------------------------------------------------------- generic

    def _write(self, path: Path, body: BaseModel) -> None:
        _write_atomic(path, body.model_dump_json(indent=2).encode("utf-8"))

    def _read[M: BaseModel](self, path: Path, model: type[M]) -> M | None:
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ConsoleStoreError(
                f"cannot read {path}: {exc}; check the file's permissions and the disk"
            ) from exc
        try:
            return model.model_validate_json(raw)
        except ValidationError as exc:
            raise ConsoleStoreError(
                f"{path} is damaged ({exc.error_count()} error(s)); restore it from a backup "
                f"or remove it to show the object without its text"
            ) from exc

    # -------------------------------------------------------------- objects

    def _project(self, project: ProjectId) -> Path:
        return self._root / "projects" / f"{_checked('project', project)}.json"

    def write_project(self, project: ProjectId, body: StoredProject) -> None:
        self._write(self._project(project), body)

    def read_project(self, project: ProjectId) -> StoredProject | None:
        return self._read(self._project(project), StoredProject)

    def _conversation(self, conversation: ConversationId) -> Path:
        return self._root / "conversations" / f"{_checked('conversation', conversation)}.json"

    def write_conversation(self, conversation: ConversationId, body: StoredConversation) -> None:
        self._write(self._conversation(conversation), body)

    def read_conversation(self, conversation: ConversationId) -> StoredConversation | None:
        return self._read(self._conversation(conversation), StoredConversation)

    def _member(self, member: MemberId) -> Path:
        return self._root / "members" / f"{_checked('member', member)}.json"

    def write_member(self, member: MemberId, body: StoredMember) -> None:
        self._write(self._member(member), body)

    def read_member(self, member: MemberId) -> StoredMember | None:
        return self._read(self._member(member), StoredMember)

    def _message(self, message: MessageId) -> Path:
        checked = _checked("message", message)
        return self._root / "messages" / conversation_of(checked) / f"{checked}.json"

    def write_message(self, message: MessageId, body: StoredMessage) -> None:
        self._write(self._message(message), body)

    def read_message(self, message: MessageId) -> StoredMessage | None:
        return self._read(self._message(message), StoredMessage)

    def _turn(self, turn: TurnId, kind: str) -> Path:
        return self._root / "turns" / f"{_checked('turn', turn)}.{kind}.json"

    def write_partial(self, turn: TurnId, body: StoredPartial) -> None:
        self._write(self._turn(turn, "partial"), body)

    def read_partial(self, turn: TurnId) -> StoredPartial | None:
        return self._read(self._turn(turn, "partial"), StoredPartial)

    def write_package(self, turn: TurnId, package: DeliveryPackage) -> None:
        self._write(self._turn(turn, "package"), package)

    def read_package(self, turn: TurnId) -> DeliveryPackage | None:
        return self._read(self._turn(turn, "package"), DeliveryPackage)

    def _approval(self, approval: ApprovalRef) -> Path:
        return self._root / "approvals" / f"{_checked('approval', approval)}.json"

    def write_approval(self, approval: ApprovalRef, prompt: ApprovalPrompt) -> None:
        self._write(self._approval(approval), prompt)

    def read_approval(self, approval: ApprovalRef) -> ApprovalPrompt | None:
        return self._read(self._approval(approval), ApprovalPrompt)

    # -------------------------------------------------------------- uploads

    def save_upload(self, name: str, data: bytes) -> UploadId:
        """Store ``data`` as ``name`` (cleaned by :func:`safe_file_name`) under a new id."""
        if len(data) > self._max_upload:
            raise UploadTooLargeError(
                f"the attachment is {len(data)} bytes, over the limit of {self._max_upload}; "
                f"attach a smaller file or put it in the working directory and name its path"
            )
        file_name = safe_file_name(name)
        for _ in range(8):
            upload = _checked("upload", f"U-{self._new_upload_id()}")
            folder = self._root / "uploads" / upload
            try:
                folder.mkdir(parents=True)
            except FileExistsError:
                continue
            _write_atomic(folder / file_name, data)
            return upload
        raise ConsoleStoreError(
            "could not find a free upload id after 8 tries; check the uploads folder"
        )

    def upload_path(self, upload: UploadId) -> Path | None:
        if not _PATTERNS["upload"].fullmatch(upload):
            return None
        folder = self._root / "uploads" / upload
        if not folder.is_dir():
            return None
        files = sorted(p for p in folder.iterdir() if p.is_file() and not p.name.endswith(".tmp"))
        return files[0] if files else None


def console_store(
    state_dir: Path, *, max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES
) -> FileConsoleStore:
    """The store of a personal state directory (``<state dir>/console``)."""
    return FileConsoleStore(state_dir / CONSOLE_DIR, max_upload_bytes=max_upload_bytes)
