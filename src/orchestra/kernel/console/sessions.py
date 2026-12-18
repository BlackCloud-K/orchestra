"""Console V2 member session host and round scheduling (W3, T-131).

Implements :class:`orchestra.kernel.console.ports.SessionHost` over W0's reducer/ports, W1's
:func:`~orchestra.kernel.console.delivery.build_delivery`, and W2's store and shared write lock.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from orchestra.drivers.base import Driver, Session, SessionSpec
from orchestra.drivers.member import MemberApproval
from orchestra.kernel.clock import Clock
from orchestra.kernel.console.commands import effective_cwd as resolve_directory
from orchestra.kernel.console.delivery import build_delivery
from orchestra.kernel.console.ports import (
    ApprovalBroker,
    ApprovalClosedError,
    ConsoleBodies,
    DeliveryBuilder,
    MemberDriverFactory,
    MemberLaunch,
)
from orchestra.kernel.console.turns import StreamCallback, TurnHandle, TurnRunner
from orchestra.kernel.ports import EventSink
from orchestra.kernel.reducers.console import (
    effective_approval,
    next_id,
    pending_rounds,
    restart_payloads,
)
from orchestra.kernel.reducers.errors import InvalidEventError
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConsoleConfig
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalMode,
    ApprovalOutcome,
    ApprovalPrompt,
    ApprovalRef,
    ConversationId,
    MemberId,
    MessageId,
    ReleaseReason,
    RoundMode,
    SteerResult,
    TurnEndReason,
    TurnId,
    TurnOutcome,
    TurnPhase,
    conversation_of,
)
from orchestra.schemas.events import KernelActor
from orchestra.schemas.payloads import (
    ConsoleSessionBound,
    ConsoleSessionReleased,
    ConsoleTurnEnded,
    typed_draft,
)

logger = logging.getLogger(__name__)

KERNEL_ACTOR = KernelActor()


def effective_cwd(
    state: KernelState, bodies: ConsoleBodies, chats_root: Path, conversation: ConversationId
) -> Path:
    """Create only independent chat folders, never missing project directories."""
    cwd = resolve_directory(state, bodies, chats_root, conversation)
    if state.console.conversations[conversation].project is None:
        cwd.mkdir(parents=True, exist_ok=True)
    return cwd


class _DefaultRefusingBroker:
    """Fallback :class:`ApprovalBroker` when W7 is not wired yet: refuses every prompt."""

    async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str:
        del binding
        return prompt.refusal

    async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome:
        raise ApprovalClosedError(f"approval {approval} is closed; {option_id} changes nothing")

    async def cancel_turn(self, turn: TurnId) -> None:
        del turn


@dataclass(slots=True)
class _LiveSession:
    member: MemberId
    vendor: Vendor
    driver: Driver
    session: Session
    spec: SessionSpec
    model: str | None
    effort: str | None
    last_used_at: datetime
    mode: ApprovalMode
    """The approval mode this process was started with (T-158)."""
    owner: object
    """Token of this driver instance: approval callbacks of other instances are refused."""
    idle_task: asyncio.Task[None] | None = None


class ConsoleSessionHost:
    """:class:`orchestra.kernel.console.ports.SessionHost` (W3).

    Exact wiring for W6::

        lock = asyncio.Lock()  # shared with W2 ConsoleCommandService and W7 ApprovalBroker
        host = ConsoleSessionHost(
            kernel,
            store,
            clock,
            driver_factory=member_driver_factory,
            chats_root=local_app_data / "Orchestra" / "chats",
            approvals=approval_broker,
            config=config.console,
            write_lock=lock,
            on_stream=stream_broadcaster,
        )
        await host.recover()   # on startup, before serving HTTP; calls no driver
        ...
        await host.close()     # on shutdown, after commands.aclose()
    """

    def __init__(
        self,
        sink: EventSink,
        bodies: ConsoleBodies,
        clock: Clock,
        *,
        driver_factory: MemberDriverFactory,
        chats_root: Path,
        approvals: ApprovalBroker | None = None,
        config: ConsoleConfig | None = None,
        write_lock: asyncio.Lock | None = None,
        delivery_builder: DeliveryBuilder = build_delivery,
        on_stream: StreamCallback | None = None,
        idle_seconds: Mapping[Vendor, float] | None = None,
        stop_confirm_seconds: float | None = None,
        progress_seconds: float | None = None,
        history_dir: Path | None = None,
        default_model: Callable[[Vendor], str | None] | None = None,
        default_effort: Callable[[Vendor, str | None], str | None] | None = None,
        ensure_quota: Callable[[Vendor], Awaitable[None]] | None = None,
    ) -> None:
        self._sink = sink
        self._default_model = default_model
        self._default_effort = default_effort
        self._ensure_quota = ensure_quota
        self._bodies = bodies
        self._clock = clock
        self._driver_factory = driver_factory
        self._chats_root = chats_root
        self._approvals: ApprovalBroker = (
            approvals if approvals is not None else _DefaultRefusingBroker()
        )
        self._config = config if config is not None else ConsoleConfig()
        self._lock = write_lock if write_lock is not None else asyncio.Lock()
        self._pool_lock = asyncio.Lock()
        self._opening: set[MemberId] = set()
        self._member_locks: dict[MemberId, asyncio.Lock] = {}
        self._sessions: dict[MemberId, _LiveSession] = {}
        self._turns: dict[TurnId, TurnHandle] = {}
        self._waiting: set[tuple[MemberId, int]] = set()
        self._steer_tasks: dict[MessageId, asyncio.Task[SteerResult]] = {}
        self._closing: dict[MemberId, asyncio.Task[None]] = {}
        """Driver closes not confirmed in time (or failed for a stale member): the member takes
        no new process until the close finishes, so two processes never share a session."""
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._fresh: set[MemberId] = set()
        """Members whose live session replaced a lost one (not resumed, an earlier generation
        existed): their next package points to the history file (T-164)."""

        self._idle_seconds: dict[Vendor, float] = {
            Vendor.CLAUDE: float(self._config.idle_minutes.claude * 60),
            Vendor.CODEX: float(self._config.idle_minutes.codex * 60),
            Vendor.AGY: float(self._config.idle_minutes.agy * 60),
        }
        if idle_seconds is not None:
            for vendor, secs in idle_seconds.items():
                self._idle_seconds[vendor] = float(secs)

        stop_secs = (
            float(stop_confirm_seconds)
            if stop_confirm_seconds is not None
            else float(self._config.stop_confirm_seconds)
        )
        prog_secs = (
            float(progress_seconds)
            if progress_seconds is not None
            else float(self._config.progress_seconds)
        )
        self._close_seconds = stop_secs
        self._runner = TurnRunner(
            sink,
            bodies,
            clock,
            approvals=self._approvals,
            write_lock=self._lock,
            delivery_builder=delivery_builder,
            max_delivery_chars=self._config.max_delivery_chars,
            progress_seconds=prog_secs,
            stop_confirm_seconds=stop_secs,
            on_stream=on_stream,
            history_dir=history_dir,
        )

    def set_ensure_quota(self, ensure_quota: Callable[[Vendor], Awaitable[None]] | None) -> None:
        """Attach a quota freshness check to run before handing a turn to agy."""
        self._ensure_quota = ensure_quota

    def _member_default_effort(self, vendor: Vendor, model: str | None) -> str | None:
        """The effort of a member that names none (T-174): the vendor's default effort, when the
        model it runs supports it; ``None`` (the model's own) when unset, invalid or unreadable."""
        if self._default_effort is None:
            return None
        try:
            return self._default_effort(vendor, model)
        except Exception as exc:  # noqa: BLE001 - a broken defaults file must not stop a turn
            logger.warning(
                "cannot read the default effort of %s (%s); the member runs on the model's own "
                "default",
                vendor.value,
                exc,
            )
            return None

    def _member_default(self, vendor: Vendor) -> str | None:
        """The model of a member that names none (T-165): the vendor's default the user set in
        Orchestra (the models page, ``orchestra models set-default``), read at every launch;
        ``None`` (the CLI's own default) when unset or unreadable."""
        if self._default_model is None:
            return None
        try:
            return self._default_model(vendor)
        except Exception as exc:  # noqa: BLE001 - a broken defaults file must not stop a turn
            logger.warning(
                "cannot read the default model of %s (%s); the member runs on the CLI's own "
                "default. Fix it on the models page or with `orchestra models set-default`",
                vendor.value,
                exc,
            )
            return None

    @property
    def write_lock(self) -> asyncio.Lock:
        return self._lock

    def _member_lock(self, member: MemberId) -> asyncio.Lock:
        lock = self._member_locks.get(member)
        if lock is None:
            lock = asyncio.Lock()
            self._member_locks[member] = lock
        return lock

    def _spawn_bg(self, coro: Coroutine[Any, Any, Any], name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_done)
        return task

    def _bg_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error("console host task %s failed: %s", task.get_name(), exc, exc_info=exc)

    async def settle(self) -> None:
        """Wait until all active turns, steering, and advance tasks have finished (tests)."""
        while True:
            pending = tuple(t for t in self._bg_tasks if not t.done())
            if not pending:
                await asyncio.sleep(0)
                pending = tuple(t for t in self._bg_tasks if not t.done())
                if not pending:
                    break
            await asyncio.gather(*pending, return_exceptions=True)

    # ------------------------------------------------------------------ SessionHost API

    async def recover(self) -> None:
        """Write ``restart_payloads`` at startup without calling any driver or re-dispatching."""
        async with self._lock:
            payloads = restart_payloads(self._sink.state, self._clock.now())
            for payload in payloads:
                await self._sink.emit(typed_draft(payload, actor=KERNEL_ACTOR))

    async def deliver(self, member: MemberId, round_number: int) -> TurnId | None:
        """Start ``member``'s turn for ``round_number``, or return ``None`` when it must wait."""
        if self._closed:
            return None
        async with self._member_lock(member):
            if self._closed:
                return None
            return await self._deliver_locked(member, round_number)

    async def _deliver_locked(self, member: MemberId, round_number: int) -> TurnId | None:
        if not self._can_deliver_now(member, round_number):
            return None
        self._cancel_idle(member)
        member_rec = self._sink.state.console.members.get(member)
        if (
            member_rec is not None
            and member_rec.vendor is Vendor.AGY
            and self._ensure_quota is not None
        ):
            await self._ensure_quota(Vendor.AGY)
            if self._closed or not self._can_deliver_now(member, round_number):
                return None
        bound_result = await self._prepare_session_locked(member, round_number)
        if not isinstance(bound_result, _LiveSession):
            return bound_result

        live_handle = bound_result
        live_handle.last_used_at = self._clock.now()
        dispatched = await self._runner.prepare_dispatch(
            member, round_number, fresh_session=member in self._fresh
        )
        if dispatched is None:
            self._waiting.discard((member, round_number))
            self._schedule_idle(member)
            return None
        turn_id, package, attachments = dispatched
        self._fresh.discard(member)
        self._waiting.discard((member, round_number))
        turn_handle = TurnHandle(
            turn_id=turn_id,
            member=member,
            conversation=conversation_of(member),
            generation=package.generation,
            round_number=round_number,
            vendor=live_handle.vendor,
            driver=live_handle.driver,
            session=live_handle.session,
        )
        self._turns[turn_id] = turn_handle
        turn_handle.task = self._spawn_bg(
            self._runner.run_turn(
                turn_handle,
                package,
                attachments,
                on_finished=self._on_turn_finished,
            ),
            f"turn {turn_id}",
        )
        return turn_id

    def _can_deliver_now(self, member: MemberId, round_number: int) -> bool:
        state = self._sink.state
        m = state.console.members.get(member)
        conversation = conversation_of(member)
        conv_rec = state.console.conversations.get(conversation)
        round_rec = conv_rec.rounds.get(round_number) if conv_rec is not None else None
        if m is None or round_rec is None or member not in round_rec.order:
            return False
        already_completed = any(
            t.member == member
            and t.round == round_number
            and t.phase is TurnPhase.ENDED
            and t.outcome is TurnOutcome.COMPLETED
            for t in state.console.turns.values()
            if conversation_of(t.id) == conversation
        )
        if already_completed:
            self._waiting.discard((member, round_number))
            return False
        pending = pending_rounds(state, member)
        blocked_by_pending = bool(
            pending
            and pending[0] != round_number
            and (
                round_number in pending
                or (
                    conv_rec is not None
                    and conv_rec.rounds[pending[0]].opener_seq < round_rec.opener_seq
                )
            )
        )
        ordered_wait = round_rec.mode in (
            RoundMode.ORDERED,
            RoundMode.RANDOM,
        ) and not _ordered_turn_ready(state, conversation, round_rec.order, member, round_number)
        last_handle = self._turns.get(m.last_turn) if m.last_turn is not None else None
        retiring = (
            last_handle is not None and last_handle.session_invalid
        ) or member in self._closing
        if m.stale or m.active_turn is not None or blocked_by_pending or ordered_wait or retiring:
            self._waiting.add((member, round_number))
            return False
        return True

    async def _prepare_session_locked(
        self, member: MemberId, round_number: int
    ) -> _LiveSession | TurnId | None:
        m = self._sink.state.console.members[member]
        live_handle = self._sessions.get(member)
        if live_handle is not None and (
            live_handle.model != m.model
            or live_handle.effort != m.effort
            or live_handle.mode != effective_approval(self._sink.state, conversation_of(member))
        ):
            # T-158: the approval mode (like the model) takes effect at the next turn: close the
            # idle process and resume the native session with the new grant.
            await self._release_locked(member, ReleaseReason.IDLE)
            if member in self._closing:  # the old process is not confirmed closed yet
                self._waiting.add((member, round_number))
                return None
        if not self._sink.state.console.members[member].live or member not in self._sessions:
            if not await self._reserve_slot(member):
                self._waiting.add((member, round_number))
                return None
            try:
                failed_turn = await self._bind_session(member, round_number)
            finally:
                self._opening.remove(member)
                if not self._sink.state.console.members[member].live:
                    self._waiting.discard((member, round_number))
                    self._schedule_advance()
            if failed_turn is not None:
                return failed_turn
        return self._sessions[member]

    async def steer(self, turn: TurnId, message: MessageId) -> SteerResult:
        """Steer ``message`` into ``turn`` or record ``queued`` / ``unknown``."""
        handle = self._turns.get(turn)
        task = asyncio.current_task()
        if task is not None:
            self._steer_tasks[message] = task  # type: ignore[assignment] - tracked for settle
        try:
            result = await self._runner.steer(turn, message, handle)
        finally:
            self._steer_tasks.pop(message, None)
        if result is SteerResult.QUEUED:
            state = self._sink.state
            msg = state.console.messages.get(message)
            turn_rec = state.console.turns.get(turn)
            if msg is not None and turn_rec is not None:
                self._waiting.add((turn_rec.member, msg.round))
                self._schedule_advance()
        return result

    async def stop(self, turn: TurnId) -> None:
        """Cancel open approvals, interrupt the driver, and mark ``unconfirmed`` on timeout."""
        handle = self._turns.get(turn)
        await self._runner.stop(turn, handle)
        if handle is not None and handle.stop_timed_out:
            await self._on_turn_finished(handle)

    async def release(self, member: MemberId, reason: ReleaseReason) -> None:
        """Close ``member``'s live driver process and emit ``console.session_released``."""
        async with self._member_lock(member):
            await self._release_locked(member, reason)
        self._schedule_advance()

    async def close(self) -> None:
        """Shut down idle timers, active tasks, and live driver processes."""
        self._closed = True
        for handle in list(self._sessions.values()):
            if handle.idle_task is not None and not handle.idle_task.done():
                handle.idle_task.cancel()
                handle.idle_task = None

        for task in tuple(self._bg_tasks):
            task.cancel()
        await self.settle()
        closing = {t for t in self._closing.values() if not t.done()}
        if closing:
            _, still = await asyncio.wait(closing, timeout=self._close_seconds)
            if still:
                logger.error(
                    "%d member process(es) did not close at shutdown; end them in the task "
                    "manager if they stay",
                    len(still),
                )

        for member in list(self._sessions):
            handle = self._sessions.pop(member, None)
            if handle is None:
                continue
            try:
                await handle.driver.close(handle.session)
            except Exception:
                logger.warning("driver.close failed during shutdown for %s", member, exc_info=True)
            async with self._lock:
                m = self._sink.state.console.members.get(member)
                if m is not None and m.live and m.active_turn is None:
                    reason = ReleaseReason.UNCONFIRMED if m.stale else ReleaseReason.SHUTDOWN
                    await self._sink.emit(
                        typed_draft(
                            ConsoleSessionReleased(
                                member=member, generation=m.generation, reason=reason
                            ),
                            actor=KERNEL_ACTOR,
                        )
                    )

    # ------------------------------------------------------------------ internals

    async def _reserve_slot(self, member: MemberId) -> bool:
        """Reserve capacity before driver startup, evicting an idle session if necessary."""
        async with self._pool_lock:
            state = self._sink.state
            live_members = [m for m in state.console.members.values() if m.live]
            occupied = {m.id for m in live_members} | self._opening
            if member not in occupied and len(occupied) >= self._config.max_live_sessions:
                candidates = [
                    m
                    for m in live_members
                    if not m.stale
                    and m.active_turn is None
                    and not self._member_lock(m.id).locked()
                    and m.id not in self._closing
                    and not any(
                        a.member == m.id and a.outcome is None
                        for a in state.console.approvals.values()
                    )
                ]
                if not candidates:
                    return False
                victim = min(
                    candidates,
                    key=lambda m: (
                        self._sessions[m.id].last_used_at
                        if m.id in self._sessions
                        else self._clock.now()
                    ),
                )
                await self.release(victim.id, ReleaseReason.PRESSURE)
                if self._sink.state.console.members[victim.id].live:
                    return False
            self._opening.add(member)
            return True

    async def _bind_session(self, member: MemberId, round_number: int) -> TurnId | None:
        """Open or resume the member's driver session and emit ``console.session_bound``.

        Returns a failed ``TurnId`` if opening failed (``open_failed``).
        """
        state = self._sink.state
        m = state.console.members[member]
        conversation = conversation_of(member)
        try:
            cwd = effective_cwd(state, self._bodies, self._chats_root, conversation)
        except InvalidEventError as exc:
            logger.warning("effective_cwd failed for %s: %s", member, exc)
            return await self._emit_open_failed(member, round_number)

        mode = effective_approval(state, conversation)
        resumed = m.session is not None and not m.session_lost
        generation = m.generation if resumed else m.generation + 1
        owner = object()
        launch_model = m.model if m.model is not None else self._member_default(m.vendor)
        launch = MemberLaunch(
            vendor=m.vendor,
            member=member,
            cwd=cwd,
            model=launch_model,
            effort=m.effort
            if m.effort is not None
            else self._member_default_effort(m.vendor, launch_model),
            approval=self._make_approval_callback(member, owner),
            mode=mode,
        )
        try:
            member_session = self._driver_factory(launch)
            if resumed and m.session is not None:
                native_session = await member_session.driver.resume(m.session, member_session.spec)
            else:
                native_session = await member_session.driver.open(member_session.spec)
        except Exception as exc:  # noqa: BLE001 - factory/driver failure maps to open_failed
            logger.info("failed to open/resume session for %s: %s", member, exc)
            return await self._emit_open_failed(member, round_number)

        try:
            async with self._lock:
                await self._sink.emit(
                    typed_draft(
                        ConsoleSessionBound(
                            member=member,
                            generation=generation,
                            vendor=m.vendor,
                            session=native_session.id,
                            resumed=resumed,
                            at=self._clock.now(),
                        ),
                        actor=KERNEL_ACTOR,
                    )
                )
        except InvalidEventError as exc:
            logger.warning("session_bound rejected for %s: %s", member, exc)
            try:
                await member_session.driver.close(native_session)
            except Exception:  # noqa: BLE001 - best-effort cleanup after rejected bind
                logger.warning("driver.close failed after bind rejection for %s", member)
            return await self._emit_open_failed(member, round_number)

        if not resumed and m.generation > 0:  # an earlier session of this member was lost
            self._fresh.add(member)
        else:
            self._fresh.discard(member)
        self._sessions[member] = _LiveSession(
            member=member,
            vendor=m.vendor,
            driver=member_session.driver,
            session=native_session,
            spec=member_session.spec,
            model=m.model,
            effort=m.effort,
            last_used_at=self._clock.now(),
            mode=mode,
            owner=owner,
        )
        return None

    async def _emit_open_failed(self, member: MemberId, round_number: int) -> TurnId:
        conversation = conversation_of(member)
        async with self._lock:
            state = self._sink.state
            turn_id = next_id(state, conversation, "t")
            await self._sink.emit(
                typed_draft(
                    ConsoleTurnEnded(
                        turn=turn_id,
                        member=member,
                        round=round_number,
                        outcome=TurnOutcome.FAILED,
                        reason_code=TurnEndReason.OPEN_FAILED,
                        at=self._clock.now(),
                    ),
                    actor=KERNEL_ACTOR,
                )
            )
            return turn_id

    async def _release_locked(self, member: MemberId, reason: ReleaseReason) -> None:
        self._cancel_idle(member)
        handle = self._sessions.pop(member, None)
        if handle is not None and not await self._close_driver(member, handle, reason):
            return
        await self._emit_released(member, reason)

    async def _close_driver(
        self, member: MemberId, handle: _LiveSession, reason: ReleaseReason
    ) -> bool:
        """Close ``handle``'s process in its own task, so cancelling the caller (an idle timer,
        shutdown) never abandons a half-closed process. ``False`` when the close is not
        confirmed within ``stop_confirm_seconds``: the member stays blocked in ``_closing``
        and is released once the close ends (:meth:`_finish_close`)."""
        stale = self._is_stale(member)
        task = asyncio.ensure_future(handle.driver.close(handle.session))
        self._closing[member] = task
        try:
            done, _ = await asyncio.wait({task}, timeout=self._close_seconds)
        except asyncio.CancelledError:
            if not self._closed:  # shutdown waits for ``_closing`` itself (bounded)
                self._spawn_bg(self._finish_close(member, task, reason), f"close {member}")
            raise
        if not done:
            logger.warning(
                "driver.close for %s not confirmed in %.0fs; the member waits for it before "
                "taking another process",
                member,
                self._close_seconds,
            )
            self._spawn_bg(self._finish_close(member, task, reason), f"close {member}")
            return False
        return self._close_ended(member, task, stale=stale)

    def _close_ended(self, member: MemberId, task: asyncio.Task[None], *, stale: bool) -> bool:
        exc = task.exception()
        if exc is not None and stale:
            # The stop was never confirmed and the process may still run: a new one could
            # execute beside it, so the member stays blocked until Orchestra restarts.
            logger.error(
                "driver.close failed for %s after an unconfirmed stop (%s); restart Orchestra "
                "before using this member again",
                member,
                exc,
            )
            return False
        if exc is not None:
            logger.warning("driver.close failed for %s", member, exc_info=exc)
        if self._closing.get(member) is task:
            del self._closing[member]
        return True

    async def _finish_close(
        self, member: MemberId, task: asyncio.Task[None], reason: ReleaseReason
    ) -> None:
        stale = self._is_stale(member)
        await asyncio.wait({task})
        async with self._member_lock(member):
            if not self._close_ended(member, task, stale=stale):
                return
            await self._emit_released(member, reason)
        self._schedule_advance()

    def _is_stale(self, member: MemberId) -> bool:
        m = self._sink.state.console.members.get(member)
        return m is not None and m.stale

    async def _emit_released(self, member: MemberId, reason: ReleaseReason) -> None:
        async with self._lock:
            m = self._sink.state.console.members.get(member)
            if m is not None and m.live and m.active_turn is None:
                effective = ReleaseReason.UNCONFIRMED if m.stale else reason
                await self._sink.emit(
                    typed_draft(
                        ConsoleSessionReleased(
                            member=member, generation=m.generation, reason=effective
                        ),
                        actor=KERNEL_ACTOR,
                    )
                )

    async def _on_turn_finished(self, handle: TurnHandle) -> None:
        if handle.session_invalid:
            async with self._member_lock(handle.member):
                await self._release_locked(handle.member, ReleaseReason.CRASHED)
        self._turns.pop(handle.turn_id, None)
        live = self._sessions.get(handle.member)
        if live is not None:
            live.last_used_at = self._clock.now()
            self._schedule_idle(handle.member)

        # Wait for any in-flight steer task on this turn to settle before advancing.
        in_flight = [
            t
            for mid, t in list(self._steer_tasks.items())
            if self._sink.state.console.messages.get(mid) is not None
            and self._sink.state.console.messages[mid].joins_turn == handle.turn_id
        ]
        if in_flight:
            await asyncio.gather(*in_flight, return_exceptions=True)

        # Enqueue next ordered recipient (if any) and member's own next pending round.
        state = self._sink.state
        conv = state.console.conversations.get(handle.conversation)
        if conv is not None:
            round_rec = conv.rounds.get(handle.round_number)
            if round_rec is not None and round_rec.mode in (RoundMode.ORDERED, RoundMode.RANDOM):
                for recipient in round_rec.order:
                    if handle.round_number in pending_rounds(state, recipient):
                        self._waiting.add((recipient, handle.round_number))
                        break
        member_pending = pending_rounds(state, handle.member)
        if member_pending:
            self._waiting.add((handle.member, member_pending[0]))

        self._schedule_advance()

    def _schedule_advance(self) -> None:
        if self._closed or not self._waiting:
            return
        self._spawn_bg(self._advance_waiting(), "console-advance")

    async def _advance_waiting(self) -> None:
        if self._closed:
            return
        state = self._sink.state
        candidates = list(self._waiting)

        def _sort_key(item: tuple[MemberId, int]) -> tuple[int, int, int]:
            member, r_num = item
            conv = state.console.conversations.get(conversation_of(member))
            if conv is None or r_num not in conv.rounds:
                return (0, r_num, 0)
            r = conv.rounds[r_num]
            idx = r.order.index(member) if member in r.order else 0
            return (r.opener_seq, r_num, idx)

        candidates.sort(key=_sort_key)
        for member, round_number in candidates:
            if self._closed:
                return
            await self.deliver(member, round_number)

    def _schedule_idle(self, member: MemberId) -> None:
        if self._closed:
            return
        handle = self._sessions.get(member)
        if handle is None:
            return
        self._cancel_idle(member)
        timeout = self._idle_seconds[handle.vendor]

        async def _idle_wait() -> None:
            try:
                await asyncio.sleep(timeout)
            except asyncio.CancelledError:
                return
            if self._closed:
                return
            async with self._member_lock(member):
                live = self._sessions.get(member)
                if live is None or live.idle_task is not asyncio.current_task():
                    return  # superseded by a turn or a newer timer
                # Detach first: from here on nothing cancels this release half-way.
                live.idle_task = None
                state = self._sink.state
                m = state.console.members.get(member)
                if (
                    m is None
                    or not m.live
                    or m.active_turn is not None
                    or pending_rounds(state, member)
                ):
                    return
                await self._release_locked(member, ReleaseReason.IDLE)
            self._schedule_advance()

        handle.idle_task = asyncio.create_task(_idle_wait(), name=f"idle {member}")

    def _cancel_idle(self, member: MemberId) -> None:
        handle = self._sessions.get(member)
        if handle is not None and handle.idle_task is not None:
            if not handle.idle_task.done() and handle.idle_task is not asyncio.current_task():
                handle.idle_task.cancel()
            handle.idle_task = None

    def _make_approval_callback(self, member: MemberId, owner: object) -> MemberApproval:
        """Bound to the driver instance ``owner`` names, not just the member: a late call from
        a closed process is refused even when the same session id was resumed since.

        Limit: the prompt carries no vendor turn id, so within one instance a request is
        attributed to the turn running when it arrives. Only a confirmed (``turn_started``),
        sent, not stopping turn of this instance is asked for; an older turn's open questions
        were refused when it ended. A request of an older turn arriving after the next turn
        was confirmed cannot be told apart here (the adapters would have to pass the turn)."""

        async def _ask(prompt: ApprovalPrompt) -> str:
            live = self._sessions.get(member)
            if live is None or live.owner is not owner:
                return prompt.refusal
            state = self._sink.state
            m = state.console.members.get(member)
            if m is None or m.active_turn is None:
                return prompt.refusal
            handle = self._turns.get(m.active_turn)
            turn = state.console.turns.get(m.active_turn)
            if (
                handle is None
                or handle.session is not live.session
                or handle.driver_turn is None
                or handle.done.is_set()
                or turn is None
                or not turn.active
                or turn.phase is not TurnPhase.STARTED
                or turn.stopping
            ):
                return prompt.refusal
            binding = ApprovalBinding(
                conversation=conversation_of(member),
                member=member,
                generation=handle.generation,
                turn=turn.id,
            )
            try:
                return await self._approvals.ask(binding, prompt)
            except Exception:  # noqa: BLE001 - every approval error counts as refusal (PCH-10)
                return prompt.refusal

        return _ask


def _ordered_turn_ready(
    state: KernelState,
    conversation: ConversationId,
    order: tuple[MemberId, ...],
    member: MemberId,
    round_number: int,
) -> bool:
    """In an ordered/random round, ``member`` may start only once every earlier recipient in
    ``order`` has an ended turn for ``round_number``."""
    idx = order.index(member)
    for earlier in order[:idx]:
        ended = any(
            t.member == earlier
            and t.round == round_number
            and t.phase is TurnPhase.ENDED
            and t.outcome is not None
            for t in state.console.turns.values()
            if conversation_of(t.id) == conversation
        )
        if not ended:
            return False
    return True
