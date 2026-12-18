"""The console's preferences, kept by the kernel per project (T-078).

The console used to keep them in the browser's ``localStorage``, which belongs to one address:
a kernel that restarts on another port lost every acknowledgement, panel size and fold. They now
live in one JSON file under the project's ``.orchestra/`` directory. They are not state: no
event is written for them. The file is replaced atomically and never grows past
:data:`PREFS_MAX_BYTES`.
"""

import json
import logging
import threading
from pathlib import Path
from typing import cast

from pydantic import JsonValue

log = logging.getLogger(__name__)

PREFS_FILE = "console-prefs.json"
PREFS_TMP = "console-prefs.json.tmp"
PREFS_MAX_BYTES = 256 * 1024


class PrefsTooLargeError(Exception):
    """The preferences would be larger than the limit; nothing was written."""

    def __init__(self, size: int) -> None:
        self.reason = (
            f"the preferences would take {size} bytes, over the {PREFS_MAX_BYTES} byte limit"
        )
        self.hint = "Send fewer or smaller values; the console keeps its small settings only"
        super().__init__(f"{self.reason}. {self.hint}")


class PrefsStore:
    """Reads and updates the preferences file of one project."""

    def __init__(self, project: Path) -> None:
        self._dir = project / ".orchestra"
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._dir / PREFS_FILE

    def read(self) -> dict[str, JsonValue] | None:
        """The saved values, or ``None`` when nothing was saved (or the file is unreadable)."""
        with self._lock:
            return self._load()

    def update(
        self, values: dict[str, JsonValue], remove: tuple[str, ...] = ()
    ) -> dict[str, JsonValue]:
        """Set ``values`` and drop the keys in ``remove``; returns the whole document.

        Raises :class:`PrefsTooLargeError` (nothing written) past the size limit.
        """
        with self._lock:
            merged = dict(self._load() or {})
            merged.update(values)
            for key in remove:
                merged.pop(key, None)
            data = json.dumps(merged, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            if len(data) > PREFS_MAX_BYTES:
                raise PrefsTooLargeError(len(data))
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = self._dir / PREFS_TMP
            tmp.write_bytes(data)
            tmp.replace(self.path)
            return merged

    def _load(self) -> dict[str, JsonValue] | None:
        try:
            loaded: object = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError) as exc:
            log.warning("Cannot read %s: %s. The console starts with defaults.", self.path, exc)
            return None
        if not isinstance(loaded, dict):
            log.warning("%s is not a JSON object. The console starts with defaults.", self.path)
            return None
        found: dict[str, JsonValue] = {}
        for key, value in cast("dict[object, JsonValue]", loaded).items():
            found[str(key)] = value
        return found
