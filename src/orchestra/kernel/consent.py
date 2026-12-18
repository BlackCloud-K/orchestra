"""Checking that the words a brain records as the user's answer are the user's (T-064).

A brain that records an approval in the user's name (``approval_record``) passes the user's
answer verbatim. For a brain the kernel hosts, the kernel can see the conversation, so it checks
that the answer is one of the user's latest messages of that conversation, whole. This
is pure: events in, a verdict out.
"""

from collections import deque
from collections.abc import Iterable

from orchestra.schemas.events import Event, EventType
from orchestra.schemas.payloads import DEFAULT_THREAD_ID

RECENT_USER_MESSAGES = 6
"""How many of the user's latest messages in a conversation an answer may come from."""


def normalize(text: str) -> str:
    """``text`` as compared: case folded, any run of whitespace a single space."""
    return " ".join(text.split()).casefold()


def recent_user_texts(
    events: Iterable[Event], thread: str, limit: int = RECENT_USER_MESSAGES
) -> tuple[str, ...]:
    """The text of the user's latest ``limit`` messages in ``thread``, oldest first."""
    latest: deque[str] = deque(maxlen=limit)
    for event in events:
        if event.type is not EventType.CHAT_MESSAGE:
            continue
        payload = event.payload
        if payload.get("author") != "user":
            continue
        if payload.get("thread", DEFAULT_THREAD_ID) != thread:
            continue
        text = payload.get("text")
        if isinstance(text, str):
            latest.append(text)
    return tuple(latest)


def answer_is_users(answer: str, texts: Iterable[str]) -> bool:
    """Whether ``answer`` is one of the user's messages, whole (ignoring case and spacing).

    A part is not enough: "同意" is part of "不同意".
    """
    wanted = normalize(answer)
    return bool(wanted) and any(wanted == normalize(text) for text in texts)
