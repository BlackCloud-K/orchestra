"""Naming a console conversation (T-168): a short title made by the cheapest model.

* :func:`title_choices` lists the models to try: agy's ``hydrogen`` first (T-171), then
  :func:`choose_title_model`, the cheapest Claude model from the directory (never a cautious
  model, the lowest tier, the lowest effort). Naming never reads agy's quota.
* What can run here decides, not who is in the conversation (T-190, the user's call after
  T-184): agy and Claude are asked when their drivers exist and their pools are not paused.
  With neither usable, or both failing for the automatic title, the title is made locally from
  the first message (:func:`~orchestra.kernel.brains.local_title`), no model called. Codex never
  names: its tools cannot be switched off.
* :class:`DriverTitleRunner` is the one-shot call: a bare session (no tools, no Orchestra MCP
  server) in an empty temporary directory, closed afterwards. It is no ask and no delegation:
  nothing of it is written to the event log. Tests inject a runner built on ``FakeDriver``.
* :class:`TitleService` makes the name, either on request (``:suggest-title``) or once in the
  background after the first message of a conversation that still has the default title. The
  new title goes through the ordinary rename (``patch_conversation``), so the page sees it in
  the usual event stream. The prompt and the model's answer are never logged.
"""

import asyncio
import logging
import tempfile
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from orchestra.drivers.base import (
    Driver,
    ErrorEvent,
    RateLimitError,
    SessionSpec,
    TurnCompleted,
    TurnInput,
)
from orchestra.kernel.brains import (
    TITLE_INSTRUCTIONS,
    TITLE_SEED_CHARS,
    TITLE_TASK,
    TITLE_TIMEOUT,
    clean_title,
    local_title,
)
from orchestra.kernel.console.commands import DEFAULT_CONVERSATION_TITLE
from orchestra.kernel.console.ports import ConsoleBodies
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.ports import EventSink
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import USER_AUTHOR, ConversationId, TitleResult, conversation_of

log = logging.getLogger(__name__)

TITLE_VENDORS: tuple[Vendor, ...] = (Vendor.CLAUDE, Vendor.AGY)
"""The vendors that can name, in the order they are tried. Their drivers honour a bare session;
Codex's does not (it would keep its shell tools), so it is never asked."""

TITLE_PREFERRED: tuple[Vendor, str] = (Vendor.AGY, "hydrogen")
"""The model that names first (T-171): agy's Hydrogen at its lowest effort. A fixed key of the
model directory, never read from the user's own configuration. When agy cannot be asked, the
directory has no such model or the naming fails, the cheapest Claude model (below) names."""

LOCAL_TITLE_KEY = "local"
"""The ``model`` of a title made without a model (no member's vendor can name)."""

_FAILED_HINT = "The old title is kept; rename it by hand or try again later"


class TitleError(Exception):
    """Naming ended with a status the route reports as an ``ApiError`` (NFR-20)."""

    def __init__(self, status: int, code: str, reason: str, hint: str) -> None:
        super().__init__(f"{reason}. {hint}")
        self.status = status
        self.code = code
        self.reason = reason
        self.hint = hint


@dataclass(frozen=True, slots=True)
class TitleChoice:
    """Which model names: the vendor, the directory key (shown to the page), the model id the
    CLI is started with and the thinking effort (``None``: the CLI's own)."""

    vendor: Vendor
    key: str
    model: str
    effort: str | None


def choose_title_model(
    directory: ModelDirectory,
    usable: Callable[[Vendor], bool],
    vendors: tuple[Vendor, ...] = TITLE_VENDORS,
) -> TitleChoice | None:
    """The cheapest model of the first usable vendor: not cautious, lowest tier (a model
    without a tier after the ones with one), lowest effort. ``None``: no vendor can name."""
    for vendor in vendors:
        if not usable(vendor):
            continue
        calm = [m for m in directory.listing(vendor).models if not m.cautious]
        if not calm:
            continue
        best = min(calm, key=lambda m: (m.tier if m.tier is not None else 10**6, m.key))
        efforts = directory.efforts(vendor, best.key)
        return TitleChoice(vendor, best.key, best.id, efforts[0] if efforts else None)
    return None


def title_choices(
    directory: ModelDirectory,
    usable: Callable[[Vendor], bool],
) -> list[TitleChoice]:
    """The models to try, in order: :data:`TITLE_PREFERRED` when its vendor is usable and the
    directory lists it, then :func:`choose_title_model` (once, and never the same model twice).
    Empty: no vendor can name."""
    out: list[TitleChoice] = []
    vendor, key = TITLE_PREFERRED
    if usable(vendor):
        listed = {m.key: m for m in directory.listing(vendor).models}
        model = listed.get(key)
        if model is not None:
            efforts = directory.efforts(vendor, key)
            out.append(TitleChoice(vendor, key, model.id, efforts[0] if efforts else None))
    fallback = choose_title_model(directory, usable)
    if fallback is not None and all(
        (c.vendor, c.key) != (fallback.vendor, fallback.key) for c in out
    ):
        out.append(fallback)
    return out


class TitleRunner(Protocol):
    """One question to a model in a throw-away session; returns the answer text."""

    async def __call__(
        self, vendor: Vendor, model: str, effort: str | None, prompt: str
    ) -> str: ...


class DriverTitleRunner:
    """:class:`TitleRunner` on drivers: a bare session in an empty temporary directory (no
    project rules are read either), closed whatever happens. Calls are one at a time, so two
    namings never share a per-task folder of a driver."""

    def __init__(self, drivers: Mapping[Vendor, Driver]) -> None:
        self._drivers = drivers
        self._lock = asyncio.Lock()

    def has(self, vendor: Vendor) -> bool:
        return vendor in self._drivers

    async def __call__(self, vendor: Vendor, model: str, effort: str | None, prompt: str) -> str:
        driver = self._drivers[vendor]
        async with self._lock:
            with tempfile.TemporaryDirectory(
                prefix="orchestra-title-", ignore_cleanup_errors=True
            ) as empty:
                spec = SessionSpec(
                    task=TITLE_TASK,
                    worktree=Path(empty),
                    model=model,
                    effort=effort,
                    instructions=TITLE_INSTRUCTIONS,
                    bare=True,
                )
                session = await driver.open(spec)
                try:
                    turn = await driver.send(session, TurnInput(text=prompt))
                    events = driver.events(session)
                    try:
                        async for event in events:
                            if isinstance(event, TurnCompleted) and event.turn.id == turn.id:
                                return event.text
                            if isinstance(event, ErrorEvent) and (
                                event.turn is None or event.turn.id == turn.id
                            ):
                                error = event.error
                                if isinstance(error, RateLimitError):
                                    raise TitleError(
                                        502,
                                        "title_failed",
                                        "the model is rate limited",
                                        _FAILED_HINT,
                                    )
                                raise TitleError(
                                    502,
                                    "title_failed",
                                    f"the CLI reported: {_short(str(error.raw))}",
                                    _FAILED_HINT,
                                )
                    finally:
                        aclose = getattr(events, "aclose", None)
                        if aclose is not None:
                            await aclose()
                    raise TitleError(
                        502, "title_failed", "the model ended without an answer", _FAILED_HINT
                    )
                finally:
                    with suppress(Exception):
                        await driver.close(session)


def _short(text: str, limit: int = 200) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


Rename = Callable[[ConversationId, str, str | None], Awaitable[None]]
"""``(conversation, title, expect)``: rename through ``patch_conversation``; with ``expect`` the
rename is dropped when the stored title is no longer that one."""


class TitleService:
    """Makes titles. ``rename`` is the ordinary rename path; ``usable`` says whether a vendor
    can be asked now (it has a driver and is not paused)."""

    def __init__(
        self,
        sink: EventSink,
        bodies: ConsoleBodies,
        directory: ModelDirectory,
        *,
        runner: TitleRunner,
        rename: Rename,
        usable: Callable[[Vendor], bool],
        timeout: float = TITLE_TIMEOUT,
    ) -> None:
        self._sink = sink
        self._bodies = bodies
        self._directory = directory
        self._runner = runner
        self._rename = rename
        self._usable = usable
        self._timeout = timeout
        self._running: set[ConversationId] = set()

    # -------------------------------------------------------------- reading

    def _first_user_text(self, conversation: ConversationId) -> str | None:
        messages = [
            m
            for m in self._sink.state.console.messages.values()
            if m.author == USER_AUTHOR and conversation_of(m.id) == conversation
        ]
        if not messages:
            return None
        first = min(messages, key=lambda m: m.seq)
        try:
            stored = self._bodies.read_message(first.id)
        except Exception:
            log.warning(
                "could not read the first message of %s for its title", conversation, exc_info=True
            )
            return None
        return stored.text if stored is not None else None

    def _stored_title(self, conversation: ConversationId) -> str | None:
        try:
            body = self._bodies.read_conversation(conversation)
        except Exception:
            log.warning("could not read the title of %s", conversation, exc_info=True)
            return None
        return body.title if body is not None else None

    # -------------------------------------------------------------- naming

    async def suggest(self, conversation: ConversationId) -> TitleResult:
        """Name ``conversation`` now and write the title (``:suggest-title``)."""
        record = self._sink.state.console.conversations.get(conversation)
        if record is None or record.hidden:
            raise TitleError(
                404,
                "not_found",
                f"conversation {conversation} does not exist or was deleted",
                "Pick a conversation from GET /console/conversations",
            )
        text = self._first_user_text(conversation)
        if text is None:
            raise TitleError(
                409,
                "conflict",
                f"conversation {conversation} has no message from you yet",
                "Say something first; the title is made from your first message",
            )
        if conversation in self._running:
            raise TitleError(
                409,
                "conflict",
                f"conversation {conversation} is already being named",
                "Wait a moment; the new title appears when it is done",
            )
        title, key = await self._make(conversation, text)
        await self._rename(conversation, title, None)
        return TitleResult(title=title, model=key)

    async def auto(self, conversation: ConversationId) -> None:
        """After the first message: name a conversation that still has the default title.
        Never raises; a failure is one warning and the title stays."""
        if self._stored_title(conversation) != DEFAULT_CONVERSATION_TITLE:
            return
        text = self._first_user_text(conversation)
        if text is None or conversation in self._running:
            return
        try:
            try:
                title, _ = await self._make(conversation, text)
            except TitleError as exc:
                # No model could name it (not installed, paused, failed): a local title beats
                # the default one; ":suggest-title" can still ask a model later.
                log.warning("could not name %s: %s", conversation, exc.reason)
                title = local_title(text)
                if not title:
                    return
            # Dropped if the user renamed it meanwhile (checked again under the write lock).
            await self._rename(conversation, title, DEFAULT_CONVERSATION_TITLE)
        except Exception:
            log.warning("could not name %s", conversation, exc_info=True)

    async def _make(self, conversation: ConversationId, text: str) -> tuple[str, str]:
        choices = title_choices(self._directory, self._usable)
        if not choices:
            local = local_title(text)
            if local:
                return local, LOCAL_TITLE_KEY
            raise TitleError(
                503,
                "no_vendor",
                "neither Claude nor agy can run here and the first message has no text",
                "Rename it by hand",
            )
        prompt = f"Conversation opening:\n\nUser: {text[:TITLE_SEED_CHARS]}\n\nTitle:"
        self._running.add(conversation)
        try:
            for choice in choices[:-1]:
                try:
                    return await self._ask(choice, prompt)
                except TitleError as exc:
                    log.info("naming with %s failed: %s", choice.key, exc.reason)
            return await self._ask(choices[-1], prompt)
        finally:
            self._running.discard(conversation)

    async def _ask(self, choice: TitleChoice, prompt: str) -> tuple[str, str]:
        try:
            raw = await asyncio.wait_for(
                self._runner(choice.vendor, choice.model, choice.effort, prompt),
                self._timeout,
            )
        except TitleError:
            raise
        except TimeoutError as exc:
            raise TitleError(
                502,
                "title_failed",
                f"{choice.vendor.value} ({choice.key}) did not answer in "
                f"{self._timeout:.0f} seconds",
                _FAILED_HINT,
            ) from exc
        except Exception as exc:
            raise TitleError(
                502,
                "title_failed",
                f"{choice.vendor.value} ({choice.key}) could not name the conversation: "
                f"{_short(str(exc) or type(exc).__name__)}",
                _FAILED_HINT,
            ) from exc
        title = clean_title(raw)
        if not title:
            raise TitleError(
                502,
                "title_failed",
                f"{choice.vendor.value} ({choice.key}) answered with no usable title",
                _FAILED_HINT,
            )
        return title, choice.key
