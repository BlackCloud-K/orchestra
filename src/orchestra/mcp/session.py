"""Harness session identification and per-session state for the MCP proxy (AUT-01, 3.8)."""

from collections.abc import Mapping
from typing import cast

from orchestra.schemas.common import Vendor

CLAUDE_SESSION_ENV = "CLAUDE_CODE_SESSION_ID"
CODEX_META_KEY = "x-codex-turn-metadata"
AGY_META_KEY = "antigravity.google/conversation_id"


def extract_session_id(
    harness: Vendor,
    *,
    meta: Mapping[str, object] | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Extract the harness-native session id without trusting model arguments (AUT-01).

    Returns ``None`` when unavailable; callers treat ``None`` as an unknown session and omit
    ``X-Orchestra-Session``.
    """
    if harness is Vendor.CLAUDE:
        if env is None:
            return None
        raw = env.get(CLAUDE_SESSION_ENV)
        return raw.strip() if isinstance(raw, str) and raw.strip() else None

    if meta is None:
        return None

    if harness is Vendor.CODEX:
        turn_meta = meta.get(CODEX_META_KEY)
        if not isinstance(turn_meta, Mapping):
            return None
        turn_map = cast("Mapping[str, object]", turn_meta)
        raw = turn_map.get("session_id")
        return raw.strip() if isinstance(raw, str) and raw.strip() else None

    # Vendor.AGY
    raw = meta.get(AGY_META_KEY)
    return raw.strip() if isinstance(raw, str) and raw.strip() else None


class SessionStore:
    """In-memory per-session seat tokens and ``/pending`` cursors.

    Seat tokens are never logged or returned in tool outputs.
    """

    def __init__(self) -> None:
        self._tokens: dict[str, str] = {}
        self._cursors: dict[str | None, int] = {}

    def get_token(self, session_id: str | None) -> str | None:
        if session_id is None:
            return None
        return self._tokens.get(session_id)

    def set_token(self, session_id: str | None, token: str) -> None:
        if session_id is not None and token:
            self._tokens[session_id] = token

    def clear_token(self, session_id: str | None) -> None:
        if session_id is not None:
            self._tokens.pop(session_id, None)

    def get_cursor(self, session_id: str | None) -> int:
        return self._cursors.get(session_id, 0)

    def advance_cursor(self, session_id: str | None, latest_seq: int) -> None:
        current = self._cursors.get(session_id, 0)
        if latest_seq > current:
            self._cursors[session_id] = latest_seq
