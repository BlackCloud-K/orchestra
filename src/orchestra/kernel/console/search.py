"""Search over the public chat of the console (T-176).

The source is the kernel state plus the private store: the state says which messages exist,
which conversations are hidden and which answers are still sealed (an unrevealed blind round);
the store holds their text. A sealed message is never read, so its text cannot reach a result,
and a hidden conversation is skipped whole. The ``console/history/*.md`` files are not used:
they exist only for conversations that delivered a package to a member, so they would miss
conversations (and lag behind the store), and they are rewritten by the turn runner.

Delegation prompts and answers are not messages and are not searched. Matching is a
case-insensitive substring match; nothing is indexed. :func:`plan_search` is cheap and runs on
the event loop; :func:`run_search` reads files and belongs in a worker thread.
"""

import logging
import re
from dataclasses import dataclass

from pydantic import AwareDatetime

from orchestra.kernel.console.store import ConsoleStore, ConsoleStoreError
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.console import (
    SERVICE_AUTHOR,
    USER_AUTHOR,
    ConversationId,
    MessageId,
    ProjectId,
    SearchConversationHit,
    SearchMessageHit,
    SearchResult,
    conversation_of,
)

logger = logging.getLogger(__name__)

MAX_QUERY_CHARS = 200
MAX_LIMIT = 50
DEFAULT_LIMIT = 20
SNIPPET_CONTEXT = 40
"""Characters kept on each side of the match."""
MAX_MATCH_CHARS = 120
"""A longer match is cut in the snippet (the query itself is at most ``MAX_QUERY_CHARS``)."""

_SPACES = re.compile(r"\s+")


@dataclass(frozen=True, slots=True)
class MessageRef:
    id: MessageId
    seq: int
    round: int
    at: AwareDatetime | None
    author: str
    author_vendor: str | None


@dataclass(frozen=True, slots=True)
class SearchPlan:
    """What may be searched, taken from the state: public messages only, newest first."""

    conversations: tuple[tuple[ConversationId, ProjectId | None], ...]
    messages: tuple[MessageRef, ...]


def plan_search(state: KernelState) -> SearchPlan:
    c = state.console
    visible = {r.id: r.project for r in c.conversations.values() if not r.hidden}
    refs = [
        MessageRef(
            id=m.id,
            seq=m.seq,
            round=m.round,
            at=m.at,
            author=m.author,
            author_vendor=member.vendor.value if (member := c.members.get(m.author)) else None,
        )
        for m in c.messages.values()
        if not m.sealed and conversation_of(m.id) in visible
    ]
    refs.sort(key=lambda r: (r.seq, r.id), reverse=True)
    return SearchPlan(
        conversations=tuple(sorted(visible.items(), reverse=True)), messages=tuple(refs)
    )


def _fold(text: str) -> str:
    return _SPACES.sub(" ", text)


def snippet(text: str, pattern: re.Pattern[str]) -> tuple[str, str, str] | None:
    """``(before, match, after)`` around the first match of ``pattern`` in ``text``."""
    found = pattern.search(text)
    if found is None:
        return None
    start, end = found.span()
    head = _fold(text[max(0, start - SNIPPET_CONTEXT) : start])
    if start - SNIPPET_CONTEXT > 0:
        head = "…" + head
    match = _fold(text[start : min(end, start + MAX_MATCH_CHARS)])
    tail_end = min(end, start + MAX_MATCH_CHARS) + SNIPPET_CONTEXT
    tail = _fold(text[min(end, start + MAX_MATCH_CHARS) : tail_end])
    if tail_end < len(text):
        tail += "…"
    return head, match, tail


def run_search(
    plan: SearchPlan,
    bodies: ConsoleStore,
    query: str,
    limit: int,
) -> SearchResult:
    """Titles and message texts of ``plan`` that contain ``query``, at most ``limit`` each."""
    needle = query.strip()[:MAX_QUERY_CHARS]
    if not needle:
        return SearchResult(query="")
    limit = max(1, min(limit, MAX_LIMIT))
    pattern = re.compile(re.escape(needle), re.IGNORECASE)
    titles: dict[ConversationId, str] = {}
    names: dict[str, str] = {}

    def title_of(conversation: ConversationId) -> str:
        if conversation not in titles:
            try:
                body = bodies.read_conversation(conversation)
            except ConsoleStoreError as exc:
                logger.warning("console search: %s", exc)
                body = None
            titles[conversation] = body.title if body is not None else conversation
        return titles[conversation]

    conversations = tuple(
        SearchConversationHit(id=cid, title=title_of(cid), project=project)
        for cid, project in plan.conversations
        if pattern.search(title_of(cid))
    )[:limit]

    hits: list[SearchMessageHit] = []
    more = False
    for ref in plan.messages:
        try:
            body = bodies.read_message(ref.id)
        except ConsoleStoreError as exc:
            logger.warning("console search: %s", exc)
            continue
        if body is None:
            continue
        parts = snippet(body.text, pattern)
        if parts is None:
            continue
        if len(hits) >= limit:
            more = True
            break
        conversation = conversation_of(ref.id)
        hits.append(
            SearchMessageHit(
                conversation=conversation,
                conversation_title=title_of(conversation),
                message=ref.id,
                seq=ref.seq,
                round=ref.round,
                at=ref.at,
                author=ref.author,
                author_label=_label(ref, bodies, names),
                before=parts[0],
                match=parts[1],
                after=parts[2],
            )
        )
    return SearchResult(
        query=needle, conversations=conversations, messages=tuple(hits), more_messages=more
    )


def _label(ref: MessageRef, bodies: ConsoleStore, cache: dict[str, str]) -> str:
    if ref.author == USER_AUTHOR:
        return "用户"
    if ref.author == SERVICE_AUTHOR:
        return "Orchestra"
    if ref.author in cache:
        return cache[ref.author]
    name: str | None = None
    try:
        stored = bodies.read_member(ref.author)
        name = stored.name if stored is not None else None
    except ConsoleStoreError:
        name = None
    label = name or ref.author_vendor or ref.author
    cache[ref.author] = label
    return label
