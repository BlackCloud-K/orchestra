"""What the Console V2 page changes (W2, :class:`orchestra.kernel.console.ports.ConsoleCommands`).

Each command takes the shared write lock, checks the event against the current state with the
real reducer (``reducers.check``), writes the private body, then emits the one event (ADR-04).
A body is only written once the event is known to apply, and a change that fails to commit puts
the old body back, so the store never claims what the log does not.

Delivery is not done here (13.1): after a message is committed the command hands it to the
:class:`~orchestra.kernel.console.ports.SessionHost` as background tasks, so the HTTP request
and every other conversation go on while a member answers. An interjection waits for the
host's ``steer`` for at most ``steer_wait_seconds``; after that the result is read back from
the message (``ConsoleMessage.steer``) on the next read or on a repeat of the ``client_key``.
"""

import asyncio
import logging
import os
import random
import secrets
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

from orchestra.kernel.clock import Clock
from orchestra.kernel.console.ports import ConsoleBodies, SessionHost
from orchestra.kernel.console.store import ConsoleStore, StoredMember
from orchestra.kernel.console.views import ConsoleViews, unknown_conversation, unknown_member
from orchestra.kernel.console.wake import DEFAULT_SETTLE_SECONDS, DelegationWake
from orchestra.kernel.core import KernelError
from orchestra.kernel.ports import EventSink
from orchestra.kernel.reducers import check
from orchestra.kernel.reducers.console import (
    CONSOLE_ENTRY,
    busy_reason,
    next_conversation_id,
    next_id,
    next_project_id,
    next_round,
)
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.console import (
    ApprovalMode,
    ConversationBody,
    ConversationId,
    ConversationPatch,
    ConversationSummary,
    MemberBody,
    MemberId,
    MemberPatch,
    MemberView,
    MessageBody,
    MessageId,
    PostResult,
    ProjectBody,
    ProjectId,
    ProjectView,
    Quote,
    ReleaseReason,
    RoundMode,
    StoredConversation,
    StoredMessage,
    StoredProject,
    TurnId,
    UploadId,
    conversation_of,
)
from orchestra.schemas.events import UserActor
from orchestra.schemas.payloads import (
    ConsoleApprovalModeSet,
    ConsoleConversationSaved,
    ConsoleHistoryReset,
    ConsoleMemberRemoved,
    ConsoleMemberSaved,
    ConsoleMessagePosted,
    ConsoleProjectSaved,
    ConsoleStopRequested,
    Payload,
    typed_draft,
)

logger = logging.getLogger(__name__)

CONSOLE_USER = UserActor(entry=CONSOLE_ENTRY)
"""The actor of every user event the page writes."""

DEFAULT_CONVERSATION_TITLE = "新对话"
DEFAULT_STEER_WAIT_SECONDS = 2.0


def _invalid(reason: str, hint: str) -> InvalidEventError:
    return InvalidEventError(RejectCode.INVALID_PAYLOAD, reason, hint)


def _same_dir(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _clean(text: str | None) -> str | None:
    if text is None:
        return None
    stripped = text.strip()
    return stripped or None


def _workdir(
    state: KernelState,
    bodies: ConsoleBodies,
    chats_root: Path,
    conversation: ConversationId,
    project: ProjectId | None,
) -> Path:
    """The members' working directory: the project's path, else ``chats_root/<c>``."""
    if project is None:
        return chats_root / conversation
    if project not in state.console.projects:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"project {project} does not exist",
            "Register the directory with POST /console/projects first",
        )
    stored = bodies.read_project(project)
    if stored is None:
        raise InvalidEventError(
            RejectCode.UNKNOWN_OBJECT,
            f"project {project} has no stored directory",
            "Register the directory again",
        )
    return Path(stored.path)


def effective_cwd(
    state: KernelState,
    bodies: ConsoleBodies,
    chats_root: Path,
    conversation: ConversationId,
) -> Path:
    """Effective working directory of ``conversation`` from its committed ``record.project``
    (or ``chats_root/<conversation>`` when ``project`` is ``None``)."""
    record = state.console.conversations.get(conversation)
    if record is None:
        raise unknown_conversation(conversation)
    return _workdir(state, bodies, chats_root, conversation, record.project)


class ConsoleCommandService:
    """:class:`orchestra.kernel.console.ports.ConsoleCommands` (W2). Exact wiring for W6::

        lock = asyncio.Lock()                      # also given to W3 and W7
        store = console_store(state_dir)
        views = ConsoleViews(kernel, store, clock, delegate=..., unavailable=...)
        commands = ConsoleCommandService(
            kernel, store, clock, views=views, chats_root=local_app_data / "Orchestra" / "chats",
            host=host, write_lock=lock,
        )

    ``chats_root``: where a conversation without a project works (``<root>/<conversation>``,
    outside the state directory, 13.6). ``host``: ``None`` until W3 lands (nothing is
    delivered). ``rng``: shuffles a random round once at acceptance (injected in tests).
    ``write_lock``: serialises "next id -> body -> event" with every other console writer;
    the session host and the approval broker must take the same lock for their numbered writes.
    ``on_first_message`` (T-168): called in the background, after the event is committed, with
    the conversation of the first message ever posted in it (the automatic title).
    """

    def __init__(
        self,
        sink: EventSink,
        bodies: ConsoleStore,
        clock: Clock,
        *,
        views: ConsoleViews,
        chats_root: Path,
        host: SessionHost | None = None,
        rng: random.Random | None = None,
        write_lock: asyncio.Lock | None = None,
        steer_wait_seconds: float = DEFAULT_STEER_WAIT_SECONDS,
        on_first_message: Callable[[ConversationId], Coroutine[Any, Any, None]] | None = None,
        wake_settle_seconds: float = DEFAULT_SETTLE_SECONDS,
        state_dir: Path | None = None,
    ) -> None:
        self._sink = sink
        self._bodies = bodies
        self._clock = clock
        self._views = views
        self._chats_root = chats_root
        self._host = host
        self._rng = rng if rng is not None else secrets.SystemRandom()
        self._lock = write_lock if write_lock is not None else asyncio.Lock()
        self._steer_wait = steer_wait_seconds
        self._on_first_message = on_first_message
        self._tasks: set[asyncio.Task[Any]] = set()
        self._commits: set[asyncio.Task[Any]] = set()
        root = getattr(bodies, "root", None)
        self._wake = DelegationWake(
            sink,
            bodies,
            clock,
            lock=self._lock,
            host=host,
            state_dir=state_dir if state_dir is not None else _parent_of(root),
            spawn=self._spawn,
            settle_seconds=wake_settle_seconds,
        )
        subscribe = getattr(sink, "subscribe", None)
        if subscribe is not None:
            subscribe(self._wake.on_event)  # T-181: hand finished delegations back to members

    def _wake_later(self, member: MemberId) -> None:
        self._spawn(self._wake.scan(member), f"delegation-wake {member}")

    def set_awaited_probe(self, awaited: Callable[[str], bool]) -> None:
        """Tell the console which requests a caller is inside ``ask`` / ``ask_get`` for (T-181):
        their results are not handed back as a notice, the call returns them."""
        self._wake.awaited = awaited

    @property
    def write_lock(self) -> asyncio.Lock:
        return self._lock

    # -------------------------------------------------------------- background hand-off

    def _spawn(self, work: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(work, name=name)
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("console hand-off %s failed: %s", task.get_name(), exc, exc_info=exc)

    async def _shielded[T](self, work: Coroutine[Any, Any, T], name: str) -> T:
        """Run a commit (and its one-time hand-off) in an independent task so caller
        cancellation cannot leave a committed event without its state update or hand-off."""
        task = asyncio.create_task(work, name=name)
        self._commits.add(task)
        task.add_done_callback(self._commit_finished)
        return await asyncio.shield(task)

    def _commit_finished(self, task: asyncio.Task[Any]) -> None:
        self._commits.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and not isinstance(exc, InvalidEventError):
            logger.error("console commit %s failed: %s", task.get_name(), exc, exc_info=exc)

    async def settle(self) -> None:
        """Wait until every commit and hand-off started so far has finished (tests, shutdown)."""
        while self._commits or self._tasks:
            pending = [task for task in (*self._commits, *self._tasks) if not task.done()]
            if pending:
                await asyncio.wait(pending)
            else:
                # Done, but their callbacks have not run yet (awaiting finished tasks would
                # not yield to the loop and spin forever).
                await asyncio.sleep(0)

    async def aclose(self) -> None:
        """Cancel the hand-offs still running without cancelling in-flight commits."""
        for task in tuple(self._tasks):
            task.cancel()
        await self.settle()

    # -------------------------------------------------------------- writing

    async def _commit(
        self, payload: Payload, write: Callable[[], None], undo: Callable[[], None] | None = None
    ) -> None:
        """Check ``payload``, run ``write`` (the body), emit; on a failed emit run ``undo``
        only when the event is known not to have been committed."""
        draft = typed_draft(payload, actor=CONSOLE_USER)
        check(self._sink.state, draft)
        write()
        try:
            await self._sink.emit(draft)
        except KernelError:
            raise
        except Exception:
            if undo is not None:
                try:
                    undo()
                except OSError:
                    logger.exception("console: could not put the old body back")
            raise

    # -------------------------------------------------------------- projects

    async def save_project(self, body: ProjectBody) -> ProjectView:
        """Register a directory; the same directory again returns its project (renamed when a
        new title is given)."""
        path = _directory(body.path)
        title = _clean(body.title)

        async def run() -> ProjectId:
            async with self._lock:
                state = self._sink.state
                existing = self._project_at(state, path)
                if existing is not None:
                    project, old = existing
                    if title is None or title == old.title:
                        return project
                    new = StoredProject(title=title, path=old.path)
                else:
                    project = next_project_id(state)
                    old = None
                    new = StoredProject(title=title or path.name or str(path), path=str(path))
                previous = old

                def undo() -> None:
                    if previous is not None:
                        self._bodies.write_project(project, previous)

                await self._commit(
                    ConsoleProjectSaved(project=project),
                    lambda: self._bodies.write_project(project, new),
                    undo,
                )
                return project

        project = await self._shielded(run(), f"save_project {path}")
        return self._views.project(project)

    def _project_at(self, state: KernelState, path: Path) -> tuple[ProjectId, StoredProject] | None:
        for project in sorted(state.console.projects):
            stored = self._bodies.read_project(project)
            if stored is not None and _same_dir(stored.path, str(path)):
                return project, stored
        return None

    # -------------------------------------------------------------- conversations

    async def create_conversation(self, body: ConversationBody) -> ConversationSummary:
        async def run() -> ConversationId:
            async with self._lock:
                state = self._sink.state
                conversation = next_conversation_id(state)
                cwd = _workdir(state, self._bodies, self._chats_root, conversation, body.project)
                stored = StoredConversation(
                    title=_clean(body.title) or DEFAULT_CONVERSATION_TITLE, cwd=str(cwd)
                )
                payload = ConsoleConversationSaved(conversation=conversation, project=body.project)

                def write() -> None:
                    if body.project is None:
                        cwd.mkdir(parents=True, exist_ok=True)
                    self._bodies.write_conversation(conversation, stored)

                await self._commit(payload, write)
                return conversation

        conversation = await self._shielded(run(), "create_conversation")
        return self._views.summary(conversation)

    async def patch_conversation(
        self,
        conversation: ConversationId,
        patch: ConversationPatch,
        *,
        expect_title: str | None = None,
    ) -> ConversationSummary:
        """Rename, hide, or move between projects (PCH-08). Hiding (deleting, T-168) is refused
        while the conversation is busy and releases the processes of its members afterwards.
        ``expect_title``: the change is dropped unless the stored title still is this one (the
        automatic title never overwrites a name the user chose meanwhile). A move is refused
        while the conversation is busy, and when it changes the working directory of members that
        already have a session (first version: no vendor can re-verify its permissions in a
        new directory; start a new conversation there). Same directory: only the group
        changes, no session is rebuilt."""

        async def run() -> tuple[MemberId, ...]:
            async with self._lock:
                state = self._sink.state
                record = state.console.conversations.get(conversation)
                if record is None:
                    raise unknown_conversation(conversation)
                old = self._bodies.read_conversation(conversation)
                old_title = old.title if old is not None else DEFAULT_CONVERSATION_TITLE
                if expect_title is not None and old_title != expect_title:
                    return ()
                project = record.project
                if patch.project is not None:
                    project = None if patch.project == "none" else patch.project
                hidden = record.hidden if patch.hidden is None else patch.hidden
                deleting = hidden and not record.hidden
                if deleting:
                    reason = busy_reason(state, conversation)
                    if reason is not None:
                        raise InvalidEventError(
                            RejectCode.CONFLICT,
                            f"conversation {conversation} cannot be deleted while {reason}",
                            "Wait until it is idle, or stop the running work, then delete it",
                        )
                current_cwd = effective_cwd(state, self._bodies, self._chats_root, conversation)
                cwd = current_cwd
                if project != record.project:
                    reason = busy_reason(state, conversation)
                    if reason is not None:
                        raise InvalidEventError(
                            RejectCode.CONFLICT,
                            f"conversation {conversation} cannot move while {reason}",
                            "Wait until it is idle, or stop the running work, then move it",
                        )
                    target = _workdir(state, self._bodies, self._chats_root, conversation, project)
                    if not _same_dir(str(target), str(current_cwd)):
                        bound = [
                            m for m in record.members if state.console.members[m].generation > 0
                        ]
                        if bound:
                            raise InvalidEventError(
                                RejectCode.CONFLICT,
                                f"moving {conversation} changes its working directory and "
                                f"{bound[0]} already has a session there",
                                "Start a new conversation in the new directory; this one stays "
                                "readable and keeps working in its own directory",
                            )
                        cwd = target
                new = StoredConversation(title=_clean(patch.title) or old_title, cwd=str(cwd))
                if (
                    old is not None
                    and new == old
                    and project == record.project
                    and hidden == record.hidden
                ):
                    return ()

                def write() -> None:
                    if project is None:
                        cwd.mkdir(parents=True, exist_ok=True)
                    self._bodies.write_conversation(conversation, new)

                def undo() -> None:
                    if old is not None:
                        self._bodies.write_conversation(conversation, old)

                await self._commit(
                    ConsoleConversationSaved(
                        conversation=conversation, project=project, hidden=hidden
                    ),
                    write,
                    undo,
                )
                return record.members if deleting else ()

        members = await self._shielded(run(), f"patch_conversation {conversation}")
        if members and self._host is not None:
            self._spawn(self._release_all(members), f"release {conversation}")
        return self._views.summary(conversation)

    async def _release_all(
        self, members: tuple[MemberId, ...], reason: ReleaseReason = ReleaseReason.IDLE
    ) -> None:
        """Close the processes of a deleted conversation's (or a removed) members (the usual
        release path, each one recorded); a member that has none is skipped by the host."""
        host = self._host
        if host is None:
            return
        results = await asyncio.gather(
            *(host.release(m, reason) for m in members), return_exceptions=True
        )
        for member, result in zip(members, results, strict=True):
            if isinstance(result, BaseException):
                logger.warning("could not close the process of %s: %r", member, result)

    # -------------------------------------------------------------- members

    async def add_member(self, conversation: ConversationId, body: MemberBody) -> MemberView:
        async def run() -> MemberId:
            async with self._lock:
                state = self._sink.state
                if conversation not in state.console.conversations:
                    raise unknown_conversation(conversation)
                member = next_id(state, conversation, "m")
                name = _clean(body.name)
                await self._commit(
                    ConsoleMemberSaved(
                        member=member,
                        vendor=body.vendor,
                        model=_clean(body.model),
                        effort=_clean(body.effort),
                    ),
                    lambda: self._bodies.write_member(member, StoredMember(name=name)),
                )
                return member

        member = await self._shielded(run(), f"add_member {conversation}")
        return self._views.member(member)

    async def patch_member(self, member: MemberId, patch: MemberPatch) -> MemberView:
        """Model and effort apply from the member's next turn (one ``member_saved``); a name
        change alone is private and writes no event. A field left out is unchanged; ``null``
        clears it."""
        fields = patch.model_fields_set

        async def run() -> None:
            async with self._lock:
                state = self._sink.state
                record = state.console.members.get(member)
                if record is None:
                    raise unknown_member(member)
                if record.removed:
                    raise InvalidEventError(
                        RejectCode.ILLEGAL_TRANSITION,
                        f"member {member} was removed; it cannot be changed",
                        "Add a new member instead; a removed member does not come back",
                    )
                model = _clean(patch.model) if "model" in fields else record.model
                effort = _clean(patch.effort) if "effort" in fields else record.effort
                old_name = self._bodies.read_member(member) or StoredMember()
                new_name = StoredMember(name=_clean(patch.name)) if "name" in fields else old_name

                def write() -> None:
                    if new_name != old_name:
                        self._bodies.write_member(member, new_name)

                def undo() -> None:
                    if new_name != old_name:
                        self._bodies.write_member(member, old_name)

                if model == record.model and effort == record.effort:
                    write()
                else:
                    await self._commit(
                        ConsoleMemberSaved(
                            member=member, vendor=record.vendor, model=model, effort=effort
                        ),
                        write,
                        undo,
                    )

        await self._shielded(run(), f"patch_member {member}")
        return self._views.member(member)

    async def remove_member(self, member: MemberId) -> None:
        """Write ``console.member_removed`` (refused while the member answers, waits for a
        round or has an open approval), then close its process the usual way (T-179). The
        member stays in the state for the history; its running delegations are not touched."""

        async def run() -> bool:
            async with self._lock:
                state = self._sink.state
                if member not in state.console.members:
                    raise unknown_member(member)
                live = state.console.members[member].live
                await self._commit(ConsoleMemberRemoved(member=member), lambda: None)
                return live

        live = await self._shielded(run(), f"remove_member {member}")
        if live and self._host is not None:
            self._spawn(self._release_all((member,), ReleaseReason.REMOVED), f"release {member}")

    # -------------------------------------------------------------- messages

    async def post(self, conversation: ConversationId, body: MessageBody) -> PostResult:
        """Accept one user message (PCH-03..06). A repeated ``client_key`` returns the first
        result with ``duplicate`` set (nothing is written or handed off again). A random round
        is shuffled here, once, and the order is recorded in the event. A message to a single
        member that is answering (not blind, not stopping) joins that turn and goes to
        ``SessionHost.steer``; any other message opens a round and goes to
        ``SessionHost.deliver`` for each recipient. Both hand-offs run in the background."""

        async def run() -> tuple[MessageId, bool, asyncio.Task[None] | None]:
            async with self._lock:
                state = self._sink.state
                record = state.console.conversations.get(conversation)
                if record is None:
                    raise unknown_conversation(conversation)
                first = record.client_keys.get(body.client_key)
                if first is not None:
                    return first, True, None
                self._check_quotes(state, conversation, body.quotes)
                self._check_attachments(body.attachments)
                joins = _joinable(state, body)
                first_ever = record.last_message == 0
                order = body.recipients
                if body.mode is RoundMode.RANDOM:
                    shuffled = list(order)
                    self._rng.shuffle(shuffled)
                    order = tuple(shuffled)
                message = next_id(state, conversation, "n")
                round_number = (
                    state.console.turns[joins].round
                    if joins is not None
                    else next_round(state, conversation)
                )
                payload = ConsoleMessagePosted(
                    message=message,
                    round=round_number,
                    recipients=order,
                    mode=body.mode,
                    chars=len(body.text),
                    quotes=len(body.quotes),
                    attachments=len(body.attachments),
                    client_key=body.client_key,
                    joins_turn=joins,
                    at=self._clock.now(),
                )
                stored = StoredMessage(
                    text=body.text, quotes=body.quotes, attachments=body.attachments
                )
                await self._commit(payload, lambda: self._bodies.write_message(message, stored))
                if first_ever and self._on_first_message is not None:
                    self._spawn(self._on_first_message(conversation), f"title {conversation}")
                steering: asyncio.Task[None] | None = None
                if self._host is not None:
                    if joins is not None:
                        steering = self._spawn(self._host.steer(joins, message), f"steer {message}")
                        # T-181: results held back (a stop, a restart) join the running turn.
                        self._wake_later(order[0])
                    else:
                        noticed = [(m, await self._wake.hand_over_locked(m)) for m in order]
                        for member in order:
                            self._spawn(
                                self._host.deliver(member, round_number),
                                f"deliver {member}@{round_number}",
                            )
                        for member, placed in noticed:
                            if placed is not None and placed[2] is not None:
                                self._spawn(
                                    self._wake.run_placed(member, placed), f"notice {placed[0]}"
                                )
                return message, False, steering

        message, duplicate, steering = await self._shielded(run(), f"post {conversation}")
        if steering is not None:
            await asyncio.wait({steering}, timeout=self._steer_wait)
        return self._result(message, duplicate=duplicate)

    def _result(self, message: MessageId, *, duplicate: bool) -> PostResult:
        record = self._sink.state.console.messages[message]
        return PostResult(
            message=message,
            round=record.round,
            order=record.recipients,
            steer=record.steer,
            duplicate=duplicate,
        )

    def _check_quotes(
        self, state: KernelState, conversation: ConversationId, quotes: tuple[Quote, ...]
    ) -> None:
        """A quote points at a public message of this conversation with its true author and
        round; a sealed blind answer cannot be quoted (13.4: the event only counts quotes)."""
        for quote in quotes:
            quoted = state.console.messages.get(quote.message)
            if quoted is None or conversation_of(quote.message) != conversation:
                raise InvalidEventError(
                    RejectCode.UNKNOWN_OBJECT,
                    f"the quoted message {quote.message} is not in {conversation}",
                    "Quote a message of this conversation",
                )
            if quoted.sealed:
                raise InvalidEventError(
                    RejectCode.ILLEGAL_TRANSITION,
                    f"{quote.message} is a blind answer that is not revealed yet",
                    "Quote it after every member of its round has answered",
                )
            if quoted.author != quote.author or quoted.round != quote.round:
                raise _invalid(
                    f"the quote names {quote.author} in round {quote.round}, but "
                    f"{quote.message} is {quoted.author} in round {quoted.round}",
                    "Read the conversation again and quote from it",
                )

    def _check_attachments(self, attachments: tuple[UploadId, ...]) -> None:
        if len(set(attachments)) != len(attachments):
            raise _invalid("an attachment is named twice", "Attach each file once")
        for upload in attachments:
            if self._bodies.upload_path(upload) is None:
                raise InvalidEventError(
                    RejectCode.UNKNOWN_OBJECT,
                    f"attachment {upload} was not uploaded",
                    "Upload it with POST /console/uploads first",
                )

    # -------------------------------------------------------------- turns and members

    async def stop(self, turn: TurnId) -> None:
        """Record the stop and hand it to the session host in the background (sending the stop
        is not the end of the turn: the host ends it, or marks it unconfirmed)."""

        async def run() -> None:
            async with self._lock:
                await self._sink.emit(
                    typed_draft(ConsoleStopRequested(turn=turn), actor=CONSOLE_USER)
                )
                if self._host is not None:
                    self._spawn(self._host.stop(turn), f"stop {turn}")

        await self._shielded(run(), f"stop {turn}")

    async def resend_history(self, member: MemberId) -> None:
        """The member's cursor goes back to 0: its next package carries everything public."""

        async def run() -> None:
            async with self._lock:
                await self._sink.emit(
                    typed_draft(ConsoleHistoryReset(member=member), actor=CONSOLE_USER)
                )

        await self._shielded(run(), f"resend_history {member}")

    async def set_approval_mode(
        self, conversation: ConversationId | None, mode: ApprovalMode | None
    ) -> None:
        """Write ``console.approval_mode_set`` (T-158): the global default (``conversation``
        ``None``, ``mode`` required) or one conversation's own mode (``mode`` ``None`` follows
        the default). Nothing is restarted here: the session host compares each member's
        process with the effective mode before the member's next turn."""

        async def run() -> None:
            async with self._lock:
                state = self._sink.state
                if conversation is not None and conversation not in state.console.conversations:
                    raise unknown_conversation(conversation)
                await self._sink.emit(
                    typed_draft(
                        ConsoleApprovalModeSet(conversation=conversation, mode=mode),
                        actor=CONSOLE_USER,
                    )
                )

        await self._shielded(run(), f"set_approval_mode {conversation or 'global'}")


def _parent_of(root: object) -> Path | None:
    """The personal state directory of a store rooted at ``<state dir>/console``."""
    return root.parent if isinstance(root, Path) else None


def _joinable(state: KernelState, body: MessageBody) -> TurnId | None:
    """The running turn a message joins (PCH-06): one recipient, answering, not stopping, not a
    blind round. Anything else opens a new round."""
    if body.mode is not RoundMode.SINGLE:
        return None
    member = state.console.members.get(body.recipients[0])
    if member is None or member.active_turn is None:
        return None
    turn = state.console.turns[member.active_turn]
    conversation = state.console.conversations[conversation_of(turn.id)]
    if turn.stopping or conversation.rounds[turn.round].mode is RoundMode.BLIND:
        return None
    return turn.id


def _directory(raw: str) -> Path:
    path = Path(raw.strip()).expanduser()
    if not path.is_absolute():
        raise _invalid(f"{raw!r} is not an absolute path", "Give the full path of the directory")
    resolved = path.resolve()
    if not resolved.is_dir():
        raise _invalid(
            f"{resolved} is not an existing directory", "Create the directory, then register it"
        )
    return resolved
