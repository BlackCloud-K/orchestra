"""What changed in a working directory during one run, from two read-only ``git status`` looks.

A look before the run and a look after it are compared: the difference is "the changes in the
working directory during the run". Other writers in the same folder are counted too; the
receipt says so. Only paths and short status codes are kept, never contents. Nothing here
writes to the repository, and every failure (no git, not a work tree, a timeout) means "no
look": the receipt then leaves the changes out without an error.
"""

import asyncio
import logging
import shutil
import subprocess
from pathlib import Path

from orchestra.drivers.process import NO_WINDOW
from orchestra.schemas.personal import FileChange

log = logging.getLogger(__name__)

GIT_TIMEOUT_SECONDS = 20.0
"""A look at a very large work tree may be slow; it is cut off rather than awaited."""
MAX_STORED = 200
"""At most this many changed paths are kept per request; the total is kept as well."""
GONE = "--"
"""Status of a path that was listed before the run and no longer is (committed, reverted or
cleaned during the run)."""

Look = dict[str, str]
"""Path to its two-letter ``--porcelain`` status code."""


def _parse(raw: bytes) -> Look:
    """The entries of ``git status --porcelain -z``: ``XY path`` NUL-separated; a rename or
    copy is followed by its original path as an entry of its own."""
    look: Look = {}
    entries = raw.decode("utf-8", errors="replace").split("\0")
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4 or entry[2] != " ":
            continue
        code, path = entry[:2], entry[3:]
        if code[0] in "RC" or code[1] in "RC":
            index += 1  # the original path of a rename
        look[path] = code
    return look


def _status(cwd: Path) -> Look | None:
    git = shutil.which("git")
    if git is None or not cwd.is_dir():
        return None
    if not any((folder / ".git").exists() for folder in (cwd, *cwd.parents)):
        return None  # no repository above it: skip the child process altogether
    try:
        done = subprocess.run(  # noqa: S603 - fixed read-only command, no shell
            [git, "status", "--porcelain", "-z", "--untracked-files=all"],
            cwd=cwd,
            capture_output=True,
            check=False,
            timeout=GIT_TIMEOUT_SECONDS,
            creationflags=NO_WINDOW,
            env=_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if done.returncode != 0:
        return None
    return _parse(done.stdout)


def _env() -> dict[str, str]:
    import os  # noqa: PLC0415

    # Never take the index lock: this look must not write to the repository.
    return {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}


async def look(cwd: Path) -> Look | None:
    """One read-only look at ``cwd``, or ``None`` when it is not a git work tree or git fails."""
    try:
        return await asyncio.to_thread(_status, cwd)
    except Exception:
        log.warning("could not look at the git state of %s", cwd, exc_info=True)
        return None


def changes_between(before: Look, after: Look) -> tuple[tuple[FileChange, ...], int]:
    """The paths whose status differs between two looks (at most :data:`MAX_STORED`, sorted),
    and how many there are in all. Pure.

    A file already modified before the run and modified again keeps its status code, so it is
    not seen; that limit is part of the receipt's wording."""
    found = [FileChange(path=p, status=s) for p, s in after.items() if before.get(p) != s]
    found.extend(FileChange(path=p, status=GONE) for p in before if p not in after)
    found.sort(key=lambda c: c.path)
    return tuple(found[:MAX_STORED]), len(found)
