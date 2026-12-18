"""The personal request queue and its executor (T-093, COOP-08/16/17/22/23).

A light queue inside the personal kernel: requests wait in the order they were accepted, start
when their vendor has a free slot (``concurrency`` of ``config.yaml``) and its quota is not
paused, and each runs in a session of its own on one of the three vendor drivers set up as
delegates. Nothing of the project machinery is used: no job manager, no effect runner, no git.

Every state change is an event written before the action it stands for (ADR-04): the request
is accepted (its message already in the private store), started, then the target is opened;
the final event is written after the result file. The log holds ids, statuses, models and
lengths only; logs here carry the id, the vendor, the status and lengths, never text or paths.
"""

import asyncio
import contextlib
import dataclasses
import logging
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Generator, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

from orchestra.drivers.base import (
    Driver,
    DriverEvent,
    ErrorEvent,
    Progress,
    RateLimitError,
    Session,
    SessionSpec,
    ToolStep,
    Turn,
    TurnCompleted,
    TurnInput,
)
from orchestra.drivers.delegate import DelegateModelError, DelegateObservation, DelegateObserver
from orchestra.drivers.process import get_process_start_token
from orchestra.kernel.clock import Clock
from orchestra.kernel.config import AskDefaultsError, load_ask_defaults
from orchestra.kernel.console.ports import ParentResolver
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects import worktree_changes
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.personal_asks import (
    AGY_NUDGE,
    INTERRUPTED_HINT,
    INTERRUPTED_REASON,
    MCP_ENTRY,
    NEW_ASK,
    AskError,
    AskPrivateRequest,
    AskPrivateResult,
    ModelLookup,
    NoticeEntry,
    TurnOutcome,
    answer_of,
    build_receipt,
    can_see,
    claimable,
    classify_denied,
    continue_error,
    input_hash,
    judge,
    next_ask_ids,
    not_visible,
    notice_is_complete,
    notice_text,
    public_denied,
    read_request,
    read_result,
    resolve_model,
    to_item,
    to_summary,
    undelivered,
    wait_done,
    write_request,
    write_result,
)
from orchestra.kernel.reducers import InvalidEventError
from orchestra.kernel.reducers.asks import key_of
from orchestra.kernel.reducers.state import AskRecord, KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConcurrencyConfig
from orchestra.schemas.events import Event, EventDraft, EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskCancelRequested,
    AskDelivered,
    AskFinished,
    AskProgress,
    AskStarted,
    typed_draft,
)
from orchestra.schemas.personal import (
    TERMINAL_ASK_STATUSES,
    AskCancelResponse,
    AskClaimResponse,
    AskDefaults,
    AskId,
    AskItem,
    AskListResponse,
    AskRequest,
    AskSource,
    AskStatus,
    ClaimPhase,
    DeniedAction,
    FileChange,
    ModelReport,
)

log = logging.getLogger(__name__)

KERNEL = KernelActor()
CANCEL_GRACE_SECONDS = 10.0
"""How long a cancelled turn may take to stop after the interrupt before its session is
closed (which ends the process)."""
OBSERVE_TIMEOUT_SECONDS = 30.0
PROGRESS_INTERVAL = timedelta(seconds=5)
DETAIL_LIMIT = 2000
SAID_LIMIT = 1_000_000
"""At most this much of what a target said before an early end is kept as a partial answer."""


def kill_process_tree(pid: int) -> None:
    """End ``pid`` and its children (an orphaned delegate found at restart)."""
    if sys.platform == "win32":
        subprocess.run(  # noqa: S603 - fixed system tool, integer pid, no shell
            ["taskkill", "/PID", str(pid), "/T", "/F"],  # noqa: S607
            capture_output=True,
            check=False,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=15,
        )
    else:
        import os  # noqa: PLC0415
        import signal  # noqa: PLC0415

        # The delegate CLIs are started in a session of their own (``spawn_cli``), so the pid
        # is also the id of the group holding its children.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
            else:
                os.kill(pid, signal.SIGKILL)


@dataclass(frozen=True, slots=True)
class Accepted:
    """What a submission was accepted as: ``fresh`` is false for a retried request key."""

    request_key: str
    ids: tuple[AskId, ...]
    fresh: bool


@dataclass(slots=True)
class _Running:
    task: asyncio.Task[None]
    cancel: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True, slots=True)
class _RunContext:
    ask_id: AskId
    target: Vendor
    driver: Driver
    cancel: asyncio.Event
    deadline: float | None
    limit_minutes: float | None


async def _reap(task: "asyncio.Task[object]", grace: float | None = None) -> None:
    """Cancel ``task``, a helper of the caller, and wait (at most ``grace`` seconds, if given)
    for it to end; its result or error is left for the caller to read.

    Unlike ``with suppress(CancelledError): await task``, this never swallows a cancellation
    of the caller itself: ``asyncio.wait`` neither raises the helper's outcome nor hides the
    caller's. Swallowing it let a request outlive the service's stop and wait for its model
    forever, so the service never finished stopping (M2 integration review, item 0)."""
    task.cancel()
    await asyncio.wait({task}, timeout=grace)


async def _finish_on_cancel[T](operation: Coroutine[object, object, T]) -> T:
    """Let a started commit finish even if the caller is cancelled."""
    task = asyncio.create_task(operation)
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await task
        raise


class AskService:
    """Accepts, schedules, runs, waits for and cancels personal requests."""

    def __init__(
        self,
        kernel: Kernel,
        drivers: Mapping[Vendor, Driver],
        *,
        state_dir: Path,
        clock: Clock,
        concurrency: ConcurrencyConfig,
        env: Mapping[str, str],
        default_cwd: Path,
        directory: ModelDirectory | None = None,
        max_runtime: timedelta | None = None,
        cancel_grace: float = CANCEL_GRACE_SECONDS,
        observe_timeout: float = OBSERVE_TIMEOUT_SECONDS,
        start_token: Callable[[int], int | None] = get_process_start_token,
        kill: Callable[[int], None] = kill_process_tree,
        new_key: Callable[[], str] | None = None,
        extra_dirs: Sequence[Path] = (),
        resolve_parent: ParentResolver | None = None,
        ensure_quota: Callable[[Vendor], Awaitable[None]] | None = None,
    ) -> None:
        self._kernel = kernel
        self._drivers = dict(drivers)
        self._state_dir = state_dir
        self._clock = clock
        self._concurrency = concurrency
        self._env = dict(env)
        self._default_cwd = default_cwd
        self._directory = directory
        self._max_runtime = max_runtime
        self._cancel_grace = cancel_grace
        self._observe_timeout = observe_timeout
        self._start_token = start_token
        self._kill = kill
        self._new_key = new_key or (lambda: f"auto-{uuid.uuid4().hex}")
        self._resolve_parent = resolve_parent
        self._ensure_quota = ensure_quota
        self._extra_dirs = tuple(extra_dirs)
        """Folders the user allowed beyond the MCP caller's own working directory (COOP-16)."""
        self._accept_lock = asyncio.Lock()
        self._schedule_lock = asyncio.Lock()
        self._cancel_lock = asyncio.Lock()
        self._deliver_lock = asyncio.Lock()
        """Makes reading what is not delivered yet and recording its delivery one step, so two
        claims (or a claim and an ``ask_get``) never hand over the same result twice."""
        self._wake = asyncio.Event()
        self._changed = asyncio.Event()
        self._awaited: dict[AskId, int] = {}
        """Requests a caller is inside ``ask``/``ask_get`` for right now (T-181): the console
        leaves their results to that call instead of handing them back as a notice."""
        self._running: dict[AskId, _Running] = {}
        self._lingering: dict[AskId, tuple[Vendor, Driver, Session]] = {}
        self._stopping = False

    # ------------------------------------------------------------------ events

    async def on_event(self, event: Event, _state: KernelState) -> None:
        """Wake the scheduler and the waiters on every committed event (a quota pause that
        ends, a request that is accepted or finished)."""
        if event.type is EventType.ASK_CANCEL_REQUESTED:
            ask_id = event.payload.get("id")
            if isinstance(ask_id, str):
                running = self._running.get(ask_id)
                if running is not None:
                    running.cancel.set()
        self._wake.set()
        if event.type.value.startswith("ask."):
            changed, self._changed = self._changed, asyncio.Event()
            changed.set()

    async def _commit(self, draft: EventDraft) -> Event:
        return await _finish_on_cancel(self._kernel.emit(draft))

    # ------------------------------------------------------------------ restart

    async def recover(self) -> None:
        """At start: every request that was running becomes ``interrupted`` and is never
        dispatched again (COOP-22). Its process is ended only when its pid still belongs to the
        same process (pid plus creation time); a reused pid is left alone. Queued requests
        were never started, so they simply wait for the scheduler."""
        for record in list(self._kernel.state.asks.values()):
            if record.status is not AskStatus.RUNNING:
                continue
            if record.pid is not None and record.pid_token is not None:
                await self._end_orphan(record)
            await self._finish(
                record.id,
                AskStatus.INTERRUPTED,
                reason=INTERRUPTED_REASON,
                hint=INTERRUPTED_HINT,
            )

    async def _end_orphan(self, record: AskRecord) -> None:
        """End the leftover process of ``record`` if its pid still names the same process. A
        failure to check or to end it is logged and the restart goes on (T-094)."""
        assert record.pid is not None  # noqa: S101 - checked by the caller
        try:
            token = await asyncio.to_thread(self._start_token, record.pid)
            if token is not None and token == record.pid_token:
                log.info("ending the orphaned process of personal request %s", record.id)
                await asyncio.to_thread(self._kill, record.pid)
        except Exception as exc:  # noqa: BLE001 - one leftover process must not stop the start
            log.warning(
                "could not end the leftover process of personal request %s (%s); end it with "
                "the task manager if it still runs",
                record.id,
                type(exc).__name__,
            )

    # ------------------------------------------------------------------ submit

    def _lookup(self, vendor: Vendor, names: tuple[str | None, ...]) -> dict[str, ModelLookup]:
        if self._directory is None:
            return {}
        return {
            name: ModelLookup(self._directory.option(vendor, name))
            for name in names
            if name is not None
        }

    async def submit(
        self, request: AskRequest, source: AskSource, *, host_cwd: str | None = None
    ) -> Accepted:
        """Accept ``request`` (COOP-08): a retried ``request_key`` with the same input returns
        the original ids and dispatches nothing; another input under it is refused. The message
        is in the private store before the acceptance event is written.

        ``host_cwd`` is the working directory of the MCP caller's harness, from its proxy (never
        a tool argument): an MCP request's ``cwd`` must lie inside it or inside one of the
        ``extra_dirs`` (COOP-16). A continuation (``continue_from``, COOP-24) keeps the earlier
        request's target, model, effort and directory."""
        anonymous_mcp = source.entry == MCP_ENTRY and source.session is None
        key = request.request_key or self._new_key()
        if request.continue_from is not None:
            digest = input_hash(request, request.cwd or "")
            await self._prune_lingering()
        else:
            mcp_default = host_cwd if source.entry == MCP_ENTRY else None
            cwd_value = request.cwd or mcp_default or str(self._default_cwd)
            digest = input_hash(request, str(Path(cwd_value)))
        scope_key = key_of(source.key_scope(), key)
        async with self._accept_lock:
            batch = None if anonymous_mcp else self._kernel.state.ask_keys.get(scope_key)
            if batch is not None:
                if batch.input_hash != digest:
                    raise AskError(
                        409,
                        "request_key_conflict",
                        f"request key {key!r} was already used for a different request",
                        "Retry with exactly the same input to get the original ids, or use a "
                        "new request_key for a new request",
                    )
                return Accepted(key, batch.ids, fresh=False)
            if request.continue_from is not None:
                ids = next_ask_ids(self._kernel.state.asks, 1)
                item, private = await self._continuation(ids[0], request, source, host_cwd)
                items = [item]
            else:
                ids, items, private = await self._fresh(request, source, host_cwd)
            for ask_id in ids:
                await _finish_on_cancel(
                    asyncio.to_thread(write_request, self._state_dir, ask_id, private)
                )
            # Bind only fresh acceptances. The reducer rechecks ownership at commit time.
            parent = self._resolve_parent(source) if self._resolve_parent is not None else None
            payload = AskAccepted(
                parent=parent,
                wake=parent is not None,  # T-181: the console hands a member's results back
                request_key=key,
                source=source,
                input_hash=digest,
                items=tuple(items),
                at=self._clock.now(),
            )
            await self._commit(typed_draft(payload, actor=UserActor(entry=source.entry)))
        log.info(
            "accepted personal request %s for %s (%d chars)",
            ",".join(ids),
            ",".join(i.target.value for i in items),
            len(request.prompt),
        )
        self._wake.set()
        return Accepted(key, ids, fresh=True)

    async def _fresh(
        self, request: AskRequest, source: AskSource, host_cwd: str | None
    ) -> tuple[tuple[AskId, ...], list[AcceptedAsk], AskPrivateRequest]:
        """The items of a request that opens new sessions."""
        cwd = self._cwd(request.cwd, source, host_cwd)
        defaults = await self._defaults(request)
        vendors = request.vendors()
        items: list[AcceptedAsk] = []
        ids = next_ask_ids(self._kernel.state.asks, len(vendors))
        for ask_id, vendor in zip(ids, vendors, strict=True):
            self._need_driver(vendor)
            choice = defaults.default_models.get(vendor)
            lookup = self._lookup(vendor, (request.model, choice.model if choice else None))
            model = resolve_model(vendor, request.model, defaults, lookup)
            effort = request.effort
            if effort is None and choice is not None and self._directory is not None:
                effort = self._directory.usable_effort(vendor, model.resolved, choice.effort)
            items.append(
                AcceptedAsk(
                    id=ask_id,
                    target=vendor,
                    model=model,
                    effort=effort,
                    prompt_chars=len(request.prompt),
                )
            )
        return (
            ids,
            items,
            AskPrivateRequest(
                prompt=request.prompt,
                cwd=str(cwd),
                host_cwd=host_cwd if source.entry == MCP_ENTRY else None,
            ),
        )

    def _need_driver(self, vendor: Vendor) -> None:
        if vendor not in self._drivers:
            raise AskError(
                503,
                "target_unavailable",
                f"the personal service has no {vendor.value} driver",
                "Restart the personal service; `orchestra doctor --personal` checks it",
            )

    async def _continuation(
        self, ask_id: AskId, request: AskRequest, source: AskSource, host_cwd: str | None
    ) -> tuple[AcceptedAsk, AskPrivateRequest]:
        """The item of a continuation (COOP-24), or :class:`AskError` when the earlier session
        may not be continued now or the request asks for another target, model, effort or
        directory than the earlier one used."""
        original_id = request.continue_from
        assert original_id is not None  # noqa: S101 - checked by the caller
        vendors = request.vendors()
        error = continue_error(
            self._kernel.state, original_id, source, vendors[0] if vendors else None
        )
        if error is not None:
            raise error
        original = self._kernel.state.asks[original_id]
        self._check_not_lingering(original)
        earlier = await asyncio.to_thread(read_request, self._state_dir, original_id)
        if earlier is None:
            raise AskError(
                409,
                "continue_refused",
                f"the message and working directory of {original_id} are missing from the "
                "personal store",
                NEW_ASK[0].upper() + NEW_ASK[1:],
            )
        mismatch = self._mismatch(request, original, earlier)
        if mismatch is not None:
            raise AskError(
                422,
                "continue_mismatch",
                f"a continuation keeps the {mismatch} of {original_id}, and this one differs",
                f"Omit {mismatch} to keep the earlier one, or {NEW_ASK}",
            )
        cwd = self._cwd(earlier.cwd, source, host_cwd)
        self._need_driver(original.target)
        item = AcceptedAsk(
            id=ask_id,
            target=original.target,
            model=ModelReport(requested=original.model.requested, resolved=original.model.resolved),
            effort=original.effort,
            prompt_chars=len(request.prompt),
            continue_from=original_id,
        )
        return item, AskPrivateRequest(
            prompt=request.prompt,
            cwd=str(cwd),
            host_cwd=host_cwd if source.entry == MCP_ENTRY else None,
        )

    def _mismatch(
        self, request: AskRequest, original: AskRecord, earlier: AskPrivateRequest
    ) -> str | None:
        """The first of model, effort and cwd that ``request`` names differently from the
        earlier request, if any. A model matches by name or by what the directory resolves it
        to."""
        if request.model is not None:
            known = {original.model.requested, original.model.resolved} - {None}
            found = self._lookup(original.target, (request.model,)).get(request.model)
            resolved = found.option.id if found is not None and found.option else None
            if request.model not in known and (resolved is None or resolved not in known):
                return "model"
        if request.effort is not None and request.effort != original.effort:
            return "effort"
        if request.cwd is not None and not _same_dir(request.cwd, earlier.cwd):
            return "cwd"
        return None

    def _lingers(self, target: Vendor, session: str | None) -> bool:
        return any(
            vendor is target and live.id == session
            for vendor, _driver, live in self._lingering.values()
        )

    def _check_not_lingering(self, original: AskRecord) -> None:
        if self._lingers(original.target, original.session):
            raise AskError(
                409,
                "session_busy",
                "a turn of that session may still be running on the target's side",
                f"Wait a little, then continue from {original.id} again",
            )

    def _cwd(self, raw: str | None, source: AskSource, host_cwd: str | None) -> Path:
        """The working directory of a new request. For the MCP entry it must lie inside the
        caller's harness directory or a folder the user allowed (COOP-16); the CLI is the user
        typing, so any existing folder goes."""
        mcp = source.entry == MCP_ENTRY
        if mcp and host_cwd is None:
            raise AskError(
                422,
                "host_cwd_missing",
                "the MCP proxy did not say its session's working directory, so the folders the "
                "target may work in are unknown",
                "Restart the agent session so its Orchestra MCP proxy is current, then ask again",
            )
        if raw is None:
            path = Path(host_cwd) if mcp and host_cwd is not None else self._default_cwd
        else:
            path = Path(raw)
        if not path.is_absolute() or not path.is_dir():
            raise AskError(
                422,
                "invalid_request",
                "cwd is not an existing absolute directory",
                "Give the full path of an existing folder, or omit cwd",
            )
        if mcp and host_cwd is not None and not self._authorized(path, Path(host_cwd)):
            raise AskError(
                403,
                "cwd_not_authorized",
                "cwd is outside this session's working directory and the folders the user "
                "allowed for delegates",
                "Omit cwd or give a folder inside the session's working directory; only the "
                "user can allow other folders, in the Orchestra configuration",
            )
        return path

    def _authorized(self, path: Path, host: Path) -> bool:
        target = path.resolve()
        return any(target.is_relative_to(root.resolve()) for root in (host, *self._extra_dirs))

    async def _defaults(self, request: AskRequest) -> AskDefaults:
        if request.model is not None:
            return AskDefaults()
        try:
            return await asyncio.to_thread(load_ask_defaults, self._state_dir)
        except AskDefaultsError as exc:
            raise AskError(422, "invalid_request", exc.reason, exc.hint) from exc

    # ------------------------------------------------------------------ read

    def _visible(self, ask_id: str, viewer: AskSource) -> AskRecord:
        record = self._kernel.state.asks.get(ask_id)
        if record is None or not can_see(record.source, viewer):
            raise not_visible(ask_id, viewer)
        return record

    def check_visible(self, ids: tuple[str, ...], viewer: AskSource) -> None:
        for ask_id in ids:
            self._visible(ask_id, viewer)

    async def item(self, ask_id: str, viewer: AskSource) -> AskItem:
        record = self._visible(ask_id, viewer)
        return await self._item_of(record)

    async def receipt_item(self, ask_id: str) -> AskItem:
        """Build an ``AskItem`` for a request just accepted in the same submission."""
        return await self._item_of(self._kernel.state.asks[ask_id])

    async def _item_of(self, record: AskRecord) -> AskItem:
        result = None
        if record.status in TERMINAL_ASK_STATUSES:
            result = await asyncio.to_thread(read_result, self._state_dir, record.id)
        return to_item(record, result, state=self._kernel.state, now=self._clock.now())

    def list(self, viewer: AskSource) -> AskListResponse:
        records = sorted(
            (r for r in self._kernel.state.asks.values() if can_see(r.source, viewer)),
            key=lambda r: (r.accepted_seq, int(r.id.removeprefix("Q-"))),
            reverse=True,
        )
        return AskListResponse(items=tuple(to_summary(r) for r in records))

    @contextlib.contextmanager
    def awaiting(self, ids: Iterable[str]) -> Generator[None]:
        """Mark ``ids`` as waited for by a call in progress (T-181): :meth:`is_awaited`."""
        held = tuple(ids)
        for ask_id in held:
            self._awaited[ask_id] = self._awaited.get(ask_id, 0) + 1
        try:
            yield
        finally:
            for ask_id in held:
                left = self._awaited.get(ask_id, 0) - 1
                if left > 0:
                    self._awaited[ask_id] = left
                else:
                    self._awaited.pop(ask_id, None)

    def is_awaited(self, ask_id: str) -> bool:
        """Whether a caller is inside ``ask`` / ``ask_get`` for ``ask_id`` now."""
        return ask_id in self._awaited

    async def wait(
        self, ids: tuple[str, ...], until: Literal["any", "all"], seconds: float
    ) -> bool:
        """Wait up to ``seconds`` for ``until`` to hold. Cancelling the wait (the caller went
        away) ends only the wait; the requests go on."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + seconds
        while True:
            changed = self._changed
            if wait_done(self._kernel.state, ids, until):
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(remaining):
                    await changed.wait()

    # ------------------------------------------------------------------ delivery

    async def mark_delivered(self, ids: Sequence[str], viewer: AskSource) -> None:
        """Record that ``viewer`` was just handed the final results of ``ids`` (COOP-26): one
        ``ask.delivered`` for those of its own MCP session not delivered yet, nothing for any
        other caller or when nothing is new. A failure is logged and never fails the answer the
        caller already has."""
        async with self._deliver_lock:
            fresh = undelivered(self._kernel.state, ids, viewer)
            if fresh:
                await self._record_delivery(fresh, "delivered", viewer)

    async def claim(self, viewer: AskSource, phase: ClaimPhase) -> AskClaimResponse:
        """Hand a notify hook of ``viewer``'s MCP session its finished results not handed over
        yet (COOP-26, :func:`claimable`), as one notice, after recording them as noticed
        (``working``) or delivered (``turn_end``, or ``working`` when the notice holds every
        result whole) in one event. Empty when nothing is new, or
        when the record could not be written (``ask_get`` still reads every result)."""
        async with self._deliver_lock:
            records = claimable(self._kernel.state, viewer, phase)
            if not records:
                return AskClaimResponse()
            entries: list[NoticeEntry] = []
            for record in records:
                request = await asyncio.to_thread(read_request, self._state_dir, record.id)
                result = await asyncio.to_thread(read_result, self._state_dir, record.id)
                receipt = build_receipt(
                    record, result, state=self._kernel.state, now=self._clock.now()
                )
                entries.append(NoticeEntry(record, request, result, receipt))
            ids = tuple(r.id for r in records)
            text = notice_text(entries, phase)
            whole = phase == "turn_end" or notice_is_complete(entries)
            level = "delivered" if whole else "notified"
            if not await self._record_delivery(ids, level, viewer):
                return AskClaimResponse()
        return AskClaimResponse(ids=ids, text=text)

    async def _record_delivery(
        self,
        ids: tuple[AskId, ...],
        level: Literal["notified", "delivered"],
        viewer: AskSource,
    ) -> bool:
        payload = AskDelivered(ids=ids, level=level, source=viewer, at=self._clock.now())
        try:
            await self._commit(typed_draft(payload, actor=KERNEL))
        except InvalidEventError as exc:
            log.warning("could not record %s as %s (%s)", ",".join(ids), level, exc.reason)
            return False
        log.info("personal request %s %s to its session", ",".join(ids), level)
        return True

    # ------------------------------------------------------------------ cancel

    async def cancel(self, ask_id: str, viewer: AskSource) -> AskCancelResponse:
        """Stop one request. A queued one ends at once; a running one is interrupted and is
        ``cancelled`` only once the stop is confirmed. No file is ever deleted."""
        record = self._visible(ask_id, viewer)
        async with self._schedule_lock:
            record = self._kernel.state.asks[ask_id]
            if record.status is AskStatus.QUEUED:
                await self._finish(
                    ask_id,
                    AskStatus.CANCELLED,
                    reason="cancelled before it started; nothing was sent to the target",
                )
                return AskCancelResponse(item=await self.item(ask_id, viewer), cancelled=True)
        async with self._cancel_lock:
            record = await self._request_stop(ask_id, viewer)
        if record.status in TERMINAL_ASK_STATUSES:
            return AskCancelResponse(
                item=await self.item(ask_id, viewer),
                cancelled=False,
                note=f"it had already ended as {record.status.value}; that status stays",
            )
        running = self._running.get(ask_id)
        if running is not None:
            running.cancel.set()
        return AskCancelResponse(
            item=await self.item(ask_id, viewer),
            cancelled=False,
            note=(
                "the stop was asked for; it is reported as cancelled once the target has "
                "stopped. Files it wrote are kept. Check with ask_get"
            ),
        )

    async def _request_stop(self, ask_id: AskId, viewer: AskSource) -> AskRecord:
        """Record the stop of a running request once; the state is read again here, so a cancel
        racing another cancel or the request's own end never writes a second stop or a second
        end (T-094). Returns the record as it then stands."""
        record = self._kernel.state.asks[ask_id]
        if record.status is not AskStatus.RUNNING or record.cancel_requested:
            return record
        try:
            await self._commit(
                typed_draft(
                    AskCancelRequested(id=ask_id, source=viewer),
                    actor=UserActor(entry=viewer.entry),
                )
            )
        except InvalidEventError:  # it ended between the read and the write: its end stays
            log.info("personal request %s ended before its stop was recorded", ask_id)
        return self._kernel.state.asks[ask_id]

    # ------------------------------------------------------------------ scheduler

    async def run(self) -> None:
        """Start queued requests as slots free up, until cancelled; then end the running ones
        (their sessions are closed, which ends the delegate processes, COOP-22)."""
        try:
            while True:
                self._wake.clear()
                await self._schedule()
                await self._wake.wait()
        finally:
            self._stopping = True
            tasks = [r.task for r in self._running.values()]
            for task in tasks:
                task.cancel()
            for task in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task

    def _limit(self, vendor: Vendor) -> int:
        return int(getattr(self._concurrency, vendor.value))

    async def _prune_lingering(self) -> None:
        for ask_id, (_vendor, driver, session) in list(self._lingering.items()):
            obs = await self._observe(driver, session, final=False)
            if not obs.turn_active:
                self._lingering.pop(ask_id, None)

    async def _schedule(self) -> None:
        await self._prune_lingering()
        async with self._schedule_lock:
            state = self._kernel.state
            now = self._clock.now()
            busy: dict[Vendor, int] = {}
            for ask_id in self._running:
                record = state.asks.get(ask_id)
                if record is not None:
                    busy[record.target] = busy.get(record.target, 0) + 1
            for vendor, _driver, _session in self._lingering.values():
                busy[vendor] = busy.get(vendor, 0) + 1
            total = sum(busy.values())
            queued = sorted(
                (r for r in state.asks.values() if r.status is AskStatus.QUEUED),
                key=lambda r: r.accepted_seq,
            )
            for record in queued:
                if total >= self._concurrency.total:
                    return
                vendor = record.target
                if busy.get(vendor, 0) >= self._limit(vendor):
                    continue
                pool = state.vendors.get(vendor)
                if pool is not None and pool.paused_until is not None and pool.paused_until > now:
                    continue
                await self._commit(typed_draft(AskStarted(id=record.id, at=now), actor=KERNEL))
                running = _Running(task=asyncio.create_task(self._guarded_run(record.id)))
                self._running[record.id] = running
                busy[vendor] = busy.get(vendor, 0) + 1
                total += 1

    async def _guarded_run(self, ask_id: AskId) -> None:
        try:
            await self._run_one(ask_id)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the request fails; the service goes on
            log.error(  # noqa: TRY400 - no traceback: it may carry the request's text
                "personal request %s failed inside the service: %s", ask_id, type(exc).__name__
            )
            record = self._kernel.state.asks.get(ask_id)
            if record is not None and record.status not in TERMINAL_ASK_STATUSES:
                await self._finish(
                    ask_id,
                    AskStatus.FAILED,
                    reason=f"the personal service failed while running it ({type(exc).__name__})",
                    hint="Ask again; if it keeps failing, look at the service's log",
                )
        finally:
            self._running.pop(ask_id, None)
            self._wake.set()

    # ------------------------------------------------------------------ one request

    def _is_cancelled(self, ask_id: AskId, cancel: asyncio.Event) -> bool:
        record = self._kernel.state.asks.get(ask_id)
        return cancel.is_set() or (record is not None and record.cancel_requested)

    def _deadline_and_minutes(self) -> tuple[float | None, float | None]:
        if self._max_runtime is None:
            return None, None
        limit = self._max_runtime.total_seconds()
        return asyncio.get_running_loop().time() + limit, limit / 60

    @staticmethod
    def _remaining(deadline: float | None) -> float | None:
        if deadline is None:
            return None
        return max(0.0, deadline - asyncio.get_running_loop().time())

    async def _close_bounded(self, driver: Driver, session: Session) -> None:
        with contextlib.suppress(Exception):
            async with asyncio.timeout(self._cancel_grace):
                await driver.close(session)

    async def _start_session(
        self,
        ctx: _RunContext,
        starter: Callable[[], Coroutine[object, object, Session]],
    ) -> tuple[Session | None, TurnOutcome | None, str | None]:
        """Start (or resume, for A1) a session while honouring cancellation and ``deadline``."""
        if self._is_cancelled(ctx.ask_id, ctx.cancel):
            return None, TurnOutcome("cancelled"), None
        remaining = self._remaining(ctx.deadline)
        if remaining is not None and remaining <= 0:
            return None, TurnOutcome("timed_out", limit_minutes=ctx.limit_minutes), None

        start_task = asyncio.create_task(starter())
        stopper = asyncio.create_task(ctx.cancel.wait())
        timed_out = False
        try:
            try:
                async with asyncio.timeout(remaining):
                    await asyncio.wait({start_task, stopper}, return_when=asyncio.FIRST_COMPLETED)
            except TimeoutError:
                timed_out = True
            finally:
                await _reap(stopper)

            if not start_task.done():
                await _reap(start_task, self._cancel_grace)
            if start_task.done() and not start_task.cancelled():
                try:
                    session = start_task.result()
                except DelegateModelError as exc:
                    return None, TurnOutcome("error", model_not_found=True), str(exc)
                except Exception as exc:  # noqa: BLE001 - the CLI did not start
                    return None, TurnOutcome("start_failed"), str(exc)
                if not self._is_cancelled(ctx.ask_id, ctx.cancel) and not timed_out:
                    return session, None, None
                await self._close_bounded(ctx.driver, session)
        except asyncio.CancelledError:
            await _reap(start_task, self._cancel_grace)
            if start_task.done() and not start_task.cancelled() and not start_task.exception():
                # opened just as the service stopped: nothing will send to it, close it now
                await self._close_bounded(ctx.driver, start_task.result())
            raise
        ended: Literal["cancelled", "timed_out"] = "timed_out" if timed_out else "cancelled"
        mins = ctx.limit_minutes if timed_out else None
        return None, TurnOutcome(ended, limit_minutes=mins), None

    def _spec(self, ask_id: AskId, record: AskRecord, private: AskPrivateRequest) -> SessionSpec:
        """The one spec of a request's session, opened or resumed alike (COOP-16/24): the
        directory of its private request, its model and effort, the delegate environment. The
        drivers apply their own permissions and recursion guards to it each time."""
        return SessionSpec(
            task=ask_id,
            worktree=Path(private.cwd),
            model=record.model.resolved or "",
            effort=record.effort,
            env=self._env,
        )

    async def _continue_refusal(self, record: AskRecord) -> AskError | None:
        """The preconditions of a continuation, checked again just before it resumes."""
        assert record.continue_from is not None  # noqa: S101 - checked by the caller
        await self._prune_lingering()
        error = continue_error(
            self._kernel.state, record.continue_from, record.source, record.target, itself=record.id
        )
        if error is None and self._lingers(record.target, record.session):
            error = AskError(
                409,
                "session_busy",
                "a turn of that session may still be running on the target's side",
                f"Wait a little, then continue from {record.continue_from} again",
            )
        return error

    async def _ensure_agy_quota(self, target: Vendor) -> None:
        if target is Vendor.AGY and self._ensure_quota is not None:
            await self._ensure_quota(Vendor.AGY)

    async def _run_one(self, ask_id: AskId) -> None:
        record = self._kernel.state.asks[ask_id]
        driver = self._drivers[record.target]
        private = await asyncio.to_thread(read_request, self._state_dir, ask_id)
        if private is None:
            await self._finish(
                ask_id,
                AskStatus.FAILED,
                reason="its message is missing from the personal store",
                hint="Ask again",
            )
            return
        if record.source.entry == MCP_ENTRY:
            if private.host_cwd is None:
                await self._finish(
                    ask_id,
                    AskStatus.FAILED,
                    reason="its original authorized directory was not recorded, so it cannot be "
                    "verified safely after restart",
                    hint="Ask again from the current session so its working directory can be "
                    "checked",
                )
                return
            if not self._authorized(Path(private.cwd), Path(private.host_cwd)):
                await self._finish(
                    ask_id,
                    AskStatus.FAILED,
                    reason="its working directory is no longer authorized for delegates",
                    hint="Ask again from an authorized directory; only the user can allow extra "
                    "folders in the Orchestra configuration",
                )
                return
        spec = self._spec(ask_id, record, private)
        resume_id = record.session if record.continue_from is not None else None
        if record.continue_from is not None:
            refusal = await self._continue_refusal(record)
            if refusal is not None or resume_id is None:
                await self._finish(
                    ask_id,
                    AskStatus.FAILED,
                    reason=refusal.reason if refusal else "it has no session to continue",
                    hint=refusal.hint if refusal else NEW_ASK[0].upper() + NEW_ASK[1:],
                )
                return
        before = await worktree_changes.look(Path(private.cwd))
        running = self._running.get(ask_id)
        cancel = running.cancel if running is not None else asyncio.Event()
        deadline, limit_minutes = self._deadline_and_minutes()
        ctx = _RunContext(ask_id, record.target, driver, cancel, deadline, limit_minutes)
        await self._ensure_agy_quota(record.target)
        if resume_id is not None:
            sid = resume_id
            # Only ever resume: a session that cannot be resumed fails, never opens anew.
            session, early, detail = await self._start_session(
                ctx, lambda: driver.resume(sid, spec)
            )
        else:
            session, early, detail = await self._start_session(ctx, lambda: driver.open(spec))
        if session is None:
            assert early is not None  # noqa: S101 - _start_session always returns an outcome
            await self._end(ask_id, record, early, detail, before=before, cwd=Path(private.cwd))
            return
        if resume_id is not None and session.id != resume_id:
            await self._close_bounded(driver, session)
            await self._finish(
                ask_id,
                AskStatus.FAILED,
                reason="the target resumed another session than the one asked for, so it was "
                "closed and nothing was sent; no new session is used in its place",
                hint=f"To go on, {NEW_ASK} (the earlier work stays in the working directory)",
            )
            return
        outcome = TurnOutcome("lost")
        detail = None
        try:
            outcome, detail = await self._turn(ctx, session, private.prompt)
            if self._should_nudge(ctx, outcome):
                second, detail = await self._turn(
                    ctx, session, AGY_NUDGE, counts=(outcome.chars, outcome.steps)
                )
                outcome = _combined(outcome, second)
        finally:
            await self._close_bounded(driver, session)
        await self._end(
            ask_id,
            self._kernel.state.asks[ask_id],
            outcome,
            detail,
            before=before,
            cwd=Path(private.cwd),
        )

    def _should_nudge(self, ctx: _RunContext, outcome: TurnOutcome) -> bool:
        """Whether an agy turn that ended without an answer after its driver refused an
        approval gets the one automatic follow-up in the same session (T-106): agy ends such a
        turn silently. Never after a cancel, a stop, the time limit, or an answer."""
        if ctx.target is not Vendor.AGY or outcome.ended != "completed":
            return False
        if judge(outcome, None).status is AskStatus.SUCCEEDED:
            return False
        denied = classify_denied(ctx.target, outcome.denied)
        if not any(d.kind == "no_approval" for d in denied):
            return False
        if self._stopping or self._is_cancelled(ctx.ask_id, ctx.cancel):
            return False
        remaining = self._remaining(ctx.deadline)
        return remaining is None or remaining > 0

    async def _send_turn(
        self,
        ctx: _RunContext,
        session: Session,
        prompt: str,
    ) -> tuple[Turn | None, bool, str | None]:
        """Send ``prompt`` while honouring cancellation and ``deadline``. Returns
        ``(turn, timed_out, error_detail)``; ``turn is None`` means sending failed or timed out
        before returning a turn handle."""
        send_task = asyncio.create_task(ctx.driver.send(session, TurnInput(text=prompt)))
        stopper = asyncio.create_task(ctx.cancel.wait())
        timed_out = False
        try:
            try:
                async with asyncio.timeout(self._remaining(ctx.deadline)):
                    await asyncio.wait({send_task, stopper}, return_when=asyncio.FIRST_COMPLETED)
            except TimeoutError:
                timed_out = True
            finally:
                await _reap(stopper)

            if not send_task.done():
                await _reap(send_task, self._cancel_grace)
            if send_task.done() and not send_task.cancelled():
                try:
                    return send_task.result(), timed_out, None
                except Exception as exc:  # noqa: BLE001 - whether the target got it is unknown
                    return None, timed_out, str(exc)
        except asyncio.CancelledError:
            await _reap(send_task, self._cancel_grace)
            raise
        return None, timed_out, None

    async def _turn(
        self,
        ctx: _RunContext,
        session: Session,
        prompt: str,
        *,
        counts: tuple[int, int] = (0, 0),
    ) -> tuple[TurnOutcome, str | None]:
        """One turn of ``prompt``; ``counts`` (chars, steps) are what earlier turns of the same
        request produced, so its progress keeps adding up."""
        if self._is_cancelled(ctx.ask_id, ctx.cancel):
            return TurnOutcome("cancelled"), None
        remaining = self._remaining(ctx.deadline)
        if remaining is not None and remaining <= 0:
            return TurnOutcome("timed_out", limit_minutes=ctx.limit_minutes), None
        await self._report_process(ctx.ask_id, ctx.driver, session)
        if self._is_cancelled(ctx.ask_id, ctx.cancel):
            return TurnOutcome("cancelled"), None
        turn, timed_out, send_error = await self._send_turn(ctx, session, prompt)
        if turn is None:
            await self._close_bounded(ctx.driver, session)
            observation = await self._observe(ctx.driver, session, final=True)
            if observation.turn_active:
                self._lingering[ctx.ask_id] = (ctx.target, ctx.driver, session)
            return _outcome(_Seen(ended="unsent"), observation), send_error

        await self._report_process(ctx.ask_id, ctx.driver, session)
        seen = _Seen(chars=counts[0], steps=counts[1])
        consumer = asyncio.create_task(self._consume(ctx.ask_id, ctx.driver, session, turn, seen))
        stopper = asyncio.create_task(ctx.cancel.wait())
        try:
            if self._is_cancelled(ctx.ask_id, ctx.cancel) or timed_out:
                await self._stop(ctx, session, turn, consumer, seen, timed_out=timed_out)
            else:
                try:
                    async with asyncio.timeout(self._remaining(ctx.deadline)):
                        await asyncio.wait({consumer, stopper}, return_when=asyncio.FIRST_COMPLETED)
                except TimeoutError:
                    timed_out = True
                finally:
                    stopper.cancel()
                if consumer.done():
                    seen = consumer.result()
                else:
                    await self._stop(ctx, session, turn, consumer, seen, timed_out=timed_out)
        finally:
            stopper.cancel()
            consumer.cancel()  # the service stopping: the reader goes with the turn
        observation = await self._observe(ctx.driver, session, final=True)
        minutes = ctx.limit_minutes if timed_out else None
        return _outcome(seen, observation, minutes), seen.detail

    async def _stop(
        self,
        ctx: _RunContext,
        session: Session,
        turn: Turn,
        consumer: "asyncio.Task[_Seen]",
        seen: "_Seen",
        *,
        timed_out: bool,
    ) -> None:
        """Interrupt a turn the caller cancelled, or that ran past the time limit, and wait
        (bounded) for it to stop; a turn that will not stop has its session closed, which ends
        its process. ``cancelled`` / ``timed_out`` only when the stop is confirmed (the turn
        ended, or the close succeeded and no turn remains active on a shared server); otherwise
        the outcome is unknown (``lost``). A turn that finished with an answer before the stop
        took effect keeps it. Every wait here is bounded by ``cancel_grace``: nothing waits
        forever on a target that stopped answering (T-094)."""
        stopped: Literal["cancelled", "timed_out"] = "timed_out" if timed_out else "cancelled"
        try:
            async with asyncio.timeout(self._cancel_grace):
                await ctx.driver.interrupt(session, turn)
        except Exception:  # noqa: BLE001 - an interrupt that fails or hangs: the close follows
            log.info("the interrupt of a personal request's turn did not return")
        try:
            async with asyncio.timeout(self._cancel_grace):
                await asyncio.shield(consumer)
        except TimeoutError:
            await _reap(consumer)
            try:
                async with asyncio.timeout(self._cancel_grace):
                    await ctx.driver.close(session)
            except Exception:  # noqa: BLE001 - the stop is not confirmed: the outcome is unknown
                log.warning("a stopped personal request's session did not close")
                seen.ended = "lost"
                seen.text = ""
                return
            observation = await self._observe(ctx.driver, session, final=True)
            if observation.turn_active:
                self._lingering[ctx.ask_id] = (ctx.target, ctx.driver, session)
                seen.ended = "lost"
                seen.text = ""
                return
        if seen.ended == "completed" and seen.text.strip():
            return
        seen.ended = stopped

    async def _report_process(self, ask_id: AskId, driver: Driver, session: Session) -> None:
        observation = await self._observe(driver, session, final=False)
        record = self._kernel.state.asks.get(ask_id)
        if record is None or record.status is not AskStatus.RUNNING:
            return
        pid = observation.pid
        if pid is not None and pid == record.pid and record.session == session.id:
            return
        token = await asyncio.to_thread(self._start_token, pid) if pid is not None else None
        await self._commit(
            typed_draft(
                AskProgress(
                    id=ask_id,
                    session=session.id,
                    pid=pid,
                    pid_token=token,
                    chars=record.chars,
                    steps=record.steps,
                ),
                actor=KERNEL,
            )
        )

    async def _observe(
        self, driver: Driver, session: Session, *, final: bool
    ) -> DelegateObservation:
        if not isinstance(driver, DelegateObserver):
            return DelegateObservation()
        try:
            async with asyncio.timeout(self._observe_timeout):
                return await driver.observe(session, final=final)
        except Exception:  # what cannot be observed is unknown, never guessed
            log.warning("could not read what the delegate session observed", exc_info=True)
            return DelegateObservation()

    async def _consume(
        self, ask_id: AskId, driver: Driver, session: Session, turn: Turn, seen: "_Seen"
    ) -> "_Seen":
        """Read the turn's events into ``seen`` (shared, so a turn that is stopped keeps what
        it produced) until it ends."""
        last = self._clock.now()
        async for event in driver.events(session):
            if _note(seen, event, turn):
                return seen
            now = self._clock.now()
            if (seen.chars or seen.steps) and now - last >= PROGRESS_INTERVAL:
                last = now
                await self._commit(
                    typed_draft(
                        AskProgress(id=ask_id, chars=seen.chars, steps=seen.steps), actor=KERNEL
                    )
                )
        return seen

    async def _end(
        self,
        ask_id: AskId,
        record: AskRecord,
        outcome: TurnOutcome,
        detail: str | None,
        *,
        before: worktree_changes.Look | None = None,
        cwd: Path | None = None,
    ) -> None:
        outcome = dataclasses.replace(
            outcome, denied=classify_denied(record.target, outcome.denied)
        )
        verdict = judge(
            outcome,
            record.model.requested or record.model.resolved,
            ask_id=ask_id,
            resumed=record.continue_from is not None,
        )
        answer = answer_of(outcome, verdict)
        if detail is not None:
            detail = detail[:DETAIL_LIMIT]
        changes: tuple[FileChange, ...] | None = None
        total = 0
        if before is not None and cwd is not None:
            after = await worktree_changes.look(cwd)
            if after is not None:
                changes, total = worktree_changes.changes_between(before, after)
        result = AskPrivateResult(
            answer=answer,
            denied=outcome.denied,
            detail=detail,
            changes=changes,
            changes_total=total,
        )
        await asyncio.to_thread(write_result, self._state_dir, ask_id, result)
        await self._finish(
            ask_id,
            verdict.status,
            reason=verdict.reason,
            hint=verdict.hint,
            observed=outcome.model,
            denied=outcome.denied,
            answer_chars=len(answer) if answer is not None else 0,
            resumes_at=outcome.resets_at if outcome.rate_limited else None,
        )

    async def _finish(
        self,
        ask_id: AskId,
        status: AskStatus,
        *,
        reason: str | None = None,
        hint: str | None = None,
        observed: str | None = None,
        denied: tuple[DeniedAction, ...] = (),
        answer_chars: int = 0,
        resumes_at: datetime | None = None,
    ) -> None:
        record = self._kernel.state.asks[ask_id]
        payload = AskFinished(
            id=ask_id,
            status=status,
            observed_model=observed,
            denied=public_denied(denied),
            answer_chars=answer_chars,
            reason=reason,
            hint=hint,
            resumes_at=resumes_at,
            at=self._clock.now(),
        )
        await self._commit(typed_draft(payload, actor=KERNEL))
        log.info(
            "personal request %s on %s ended %s (%d answer chars, %d refused)",
            ask_id,
            record.target.value,
            status.value,
            answer_chars,
            len(denied),
        )


@dataclass(slots=True)
class _Seen:
    """What the executor saw of one turn's events."""

    ended: Literal["completed", "error", "lost", "cancelled", "timed_out", "unsent"] = "lost"
    text: str = ""
    chars: int = 0
    steps: int = 0
    rate_limited: bool = False
    resets_at: datetime | None = None
    detail: str | None = None
    said: list[str] = field(default_factory=list[str])
    """The progress text so far (the partial answer of an early end), up to ``SAID_LIMIT``."""


def _note(seen: _Seen, event: DriverEvent, turn: Turn) -> bool:
    """Record ``event`` in ``seen``; true when the turn is over."""
    if isinstance(event, Progress):
        if seen.chars < SAID_LIMIT:
            seen.said.append(event.text[: SAID_LIMIT - seen.chars])
        seen.chars += len(event.text)
    elif isinstance(event, ToolStep):
        seen.steps += 1
    elif isinstance(event, TurnCompleted) and event.turn == turn:
        seen.ended = "completed"
        seen.text = event.text
        return True
    elif isinstance(event, ErrorEvent) and (event.turn is None or event.turn == turn):
        seen.ended = "error"
        seen.rate_limited = isinstance(event.error, RateLimitError)
        seen.resets_at = event.error.resets_at if isinstance(event.error, RateLimitError) else None
        seen.detail = str(event.error.raw)[:DETAIL_LIMIT]
        return True
    return False


def _outcome(
    seen: _Seen, observation: DelegateObservation, limit_minutes: float | None = None
) -> TurnOutcome:
    """The outcome of a turn from its events and the driver's observation. A stream that ended
    with no end of turn is ``lost`` (unknown) unless the driver saw the process end, which makes
    it an early end of known cause (T-094)."""
    ended: Literal["completed", "error", "lost", "cancelled", "timed_out", "unsent"] = seen.ended
    if ended == "lost" and observation.process_ended:
        ended = "error"
    return TurnOutcome(
        ended=ended,
        text=seen.text if ended in ("completed", "cancelled", "timed_out") else "",
        produced=bool(seen.chars or seen.steps or seen.text.strip()),
        denied=observation.denied,
        model_not_found=observation.model_not_found,
        rate_limited=seen.rate_limited,
        resets_at=seen.resets_at,
        model=observation.model,
        said="".join(seen.said),
        process_ended=observation.process_ended,
        limit_minutes=limit_minutes,
        chars=seen.chars,
        steps=seen.steps,
    )


def _combined(first: TurnOutcome, second: TurnOutcome) -> TurnOutcome:
    """The outcome of a request whose agy turn was followed up once (T-106): judged by the
    second turn, keeping the refusals of both (a driver reports them per session, so the second
    observation usually holds the first's too) and what the first produced."""
    if second.denied[: len(first.denied)] == first.denied:
        denied = second.denied
    else:
        denied = (*first.denied, *second.denied)
    return dataclasses.replace(
        second,
        denied=denied,
        produced=first.produced or second.produced,
        model=second.model or first.model,
    )


def _same_dir(a: str, b: str) -> bool:
    """Whether two directory names are the same folder (case and links as the OS has them)."""
    try:
        return Path(a).resolve() == Path(b).resolve()
    except OSError:
        return False
