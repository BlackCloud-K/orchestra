"""Turn execution, delivery confirmation, progress checkpoints, steering and stop (W3, T-131).

Each turn runs in three phases (architecture 13.1, 13.4):
1. ``console.turn_dispatched`` is written after ``DeliveryPackage`` is built and stored, before
   ``driver.send``;
2. ``console.turn_started`` is written on the first positive evidence from
   :func:`orchestra.drivers.member.delivery_of` (moving the member's cursor);
3. ``console.turn_ended`` is written with the stored answer (complete or partial), followed by
   any ``console.round_revealed`` from :func:`orchestra.kernel.reducers.console.rounds_to_reveal`.
"""

import asyncio
import inspect
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import cast

from orchestra.drivers.base import (
    Driver,
    ErrorEvent,
    ExecutionError,
    Progress,
    RateLimitError,
    Session,
    ToolStep,
    Turn,
    TurnCompleted,
    TurnInput,
)
from orchestra.drivers.delegate import DelegateObserver
from orchestra.drivers.member import MEMBER_PROFILES, Delivery, delivery_of
from orchestra.kernel.clock import Clock
from orchestra.kernel.console.delivery import vendor_label
from orchestra.kernel.console.history import (
    history_file,
    needs_history_pointer,
    render_history,
    with_history_pointer,
    write_history,
)
from orchestra.kernel.console.ports import ApprovalBroker, ConsoleBodies, DeliveryBuilder
from orchestra.kernel.console.store import ConsoleStore, ConsoleStoreError
from orchestra.kernel.ports import EventSink
from orchestra.kernel.reducers.console import (
    delivery_bound,
    next_id,
    rounds_to_reveal,
    stream_visible,
)
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    SERVICE_AUTHOR,
    ConversationId,
    DeliveryPackage,
    MemberId,
    MessageId,
    PublicMessage,
    SteerResult,
    StoredMessage,
    StoredPartial,
    StreamFrame,
    TurnEndReason,
    TurnId,
    TurnOutcome,
    TurnPhase,
    UploadId,
    conversation_of,
)
from orchestra.schemas.events import KernelActor
from orchestra.schemas.payloads import (
    ConsoleInterjected,
    ConsoleTurnDispatched,
    ConsoleTurnEnded,
    ConsoleTurnProgress,
    ConsoleTurnStarted,
    typed_draft,
)

logger = logging.getLogger(__name__)

KERNEL_ACTOR = KernelActor()

StreamCallback = Callable[[ConversationId, StreamFrame], Awaitable[None] | None]
"""Optional incremental text callback for W6 SSE (never called for sealed blind rounds)."""


@dataclass(slots=True)
class TurnHandle:
    """In-flight state of one active turn."""

    turn_id: TurnId
    member: MemberId
    conversation: ConversationId
    generation: int
    round_number: int
    vendor: Vendor
    driver: Driver
    session: Session
    driver_turn: Turn | None = None
    confirmed: bool = False
    text: str = ""
    steps: int = 0
    last_progress_at: datetime | None = None
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    done: asyncio.Event = field(default_factory=asyncio.Event)
    task: asyncio.Task[None] | None = None
    stop_timed_out: bool = False
    session_invalid: bool = False


def member_names(
    state: KernelState, bodies: ConsoleBodies, conversation: ConversationId
) -> dict[MemberId, str]:
    """Display name of every member (removed ones too) of ``conversation``, as the Console
    shows it: the member's own name, else the vendor's."""
    out: dict[MemberId, str] = {}
    for member in state.console.members.values():
        if conversation_of(member.id) != conversation:
            continue
        name: str | None = None
        try:
            # the personal service wires the file store, which also holds member names
            stored = cast(ConsoleStore, bodies).read_member(member.id)
            name = stored.name.strip() if stored is not None and stored.name else None
        except ConsoleStoreError:
            name = None
        out[member.id] = name or vendor_label(member.vendor.value)
    return out


def build_public_messages(
    state: KernelState,
    bodies: ConsoleBodies,
    conversation: ConversationId,
) -> list[PublicMessage]:
    """Collect public messages of ``conversation`` in ``seq`` order for :class:`DeliveryBuilder`."""
    conv_messages = [
        m for m in state.console.messages.values() if conversation_of(m.id) == conversation
    ]
    conv_messages.sort(key=lambda m: m.seq)
    out: list[PublicMessage] = []
    for msg in conv_messages:
        if msg.sealed:
            out.append(
                PublicMessage(
                    seq=msg.seq,
                    id=msg.id,
                    author=msg.author,
                    round=msg.round,
                    text="",
                    quotes=(),
                    attachments=(),
                    sealed=True,
                )
            )
        else:
            stored = bodies.read_message(msg.id)
            out.append(
                PublicMessage(
                    seq=msg.seq,
                    id=msg.id,
                    author=msg.author,
                    round=msg.round,
                    text=stored.text if stored is not None else "",
                    quotes=stored.quotes if stored is not None else (),
                    attachments=stored.attachments if stored is not None else (),
                    sealed=False,
                    audience=msg.recipients[0] if msg.author == SERVICE_AUTHOR else None,
                )
            )
    return out


def resolve_attachments(bodies: ConsoleBodies, uploads: tuple[UploadId, ...]) -> tuple[Path, ...]:
    """Resolve uploaded attachment ids to stored file paths for the driver."""
    paths: list[Path] = []
    for upload in uploads:
        path = bodies.upload_path(upload)
        if path is not None:
            paths.append(path)
    return tuple(paths)


def _is_sealed(state: KernelState, turn_id: TurnId) -> bool:
    turn = state.console.turns[turn_id]
    conversation = state.console.conversations[conversation_of(turn_id)]
    return conversation.rounds[turn.round].sealed


async def _emit_stream(
    callback: StreamCallback | None,
    conversation: ConversationId,
    frame: StreamFrame,
) -> None:
    if callback is None:
        return
    try:
        res = callback(conversation, frame)
        if inspect.isawaitable(res):
            await res
    except Exception:
        logger.warning("console stream callback failed for %s", frame.turn, exc_info=True)


class TurnRunner:
    """Executes, checkpoints, steers, and stops individual member turns."""

    def __init__(
        self,
        sink: EventSink,
        bodies: ConsoleBodies,
        clock: Clock,
        *,
        approvals: ApprovalBroker,
        write_lock: asyncio.Lock,
        delivery_builder: DeliveryBuilder,
        max_delivery_chars: int,
        progress_seconds: float,
        stop_confirm_seconds: float,
        on_stream: StreamCallback | None = None,
        history_dir: Path | None = None,
    ) -> None:
        self._history_dir = history_dir
        self._sink = sink
        self._bodies = bodies
        self._clock = clock
        self._approvals = approvals
        self._lock = write_lock
        self._delivery_builder = delivery_builder
        self._max_delivery_chars = max_delivery_chars
        self._progress_seconds = progress_seconds
        self._stop_confirm_seconds = stop_confirm_seconds
        self._on_stream = on_stream

    async def prepare_dispatch(
        self,
        member: MemberId,
        round_number: int,
        *,
        fresh_session: bool = False,
    ) -> tuple[TurnId, DeliveryPackage, tuple[Path, ...]] | None:
        """Build and store the delivery package for the member's *current* generation, then write
        ``console.turn_dispatched`` under ``write_lock``.

        With a history folder the conversation's history file is brought up to date first, and
        the package points to it when the member may lack context (T-164)."""
        conversation = conversation_of(member)
        async with self._lock:
            state = self._sink.state
            m = state.console.members[member]
            public_messages = build_public_messages(state, self._bodies, conversation)
            names = member_names(state, self._bodies, conversation)
            bound_seq = delivery_bound(state, member, round_number)
            package = self._delivery_builder(
                member,
                m.generation,
                m.cursor,
                round_number,
                public_messages,
                bound_seq=bound_seq,
                max_chars=self._max_delivery_chars,
                unconfirmed_upto=m.unconfirmed_upto,
                beyond=m.beyond,
                beyond_unconfirmed=m.beyond_unconfirmed,
                names=names,
            )
            if package is None:
                return None
            if self._history_dir is not None:
                path = history_file(self._history_dir, conversation)
                try:
                    write_history(
                        path,
                        render_history(
                            conversation, public_messages, self._bodies.upload_path, names
                        ),
                    )
                except OSError:
                    logger.warning("could not write the history file %s", path, exc_info=True)
                else:
                    if needs_history_pointer(package, fresh_session=fresh_session):
                        package = with_history_pointer(package, path)
            turn_id = next_id(state, conversation, "t")
            self._bodies.write_package(turn_id, package)
            attachments = resolve_attachments(self._bodies, package.attachments)
            await self._sink.emit(
                typed_draft(
                    ConsoleTurnDispatched(
                        turn=turn_id,
                        member=member,
                        generation=m.generation,
                        round=round_number,
                        upto_seq=package.upto_seq,
                        messages=len(package.messages),
                        omitted=package.omitted,
                        resent=package.resent,
                        extra=package.extra,
                        at=self._clock.now(),
                    ),
                    actor=KERNEL_ACTOR,
                )
            )
            return turn_id, package, attachments

    async def run_turn(
        self,
        handle: TurnHandle,
        package: DeliveryPackage,
        attachments: tuple[Path, ...],
        *,
        on_finished: Callable[[TurnHandle], Awaitable[None]],
    ) -> None:
        """Send ``package`` to the driver and consume its events until the turn ends."""
        try:
            inp = TurnInput(text=package.text, images=attachments)
            try:
                driver_turn = await handle.driver.send(handle.session, inp)
            except Exception as exc:  # noqa: BLE001 - driver send failure maps to send_failed
                logger.info("driver.send failed for %s: %s", handle.turn_id, exc)
                handle.ready.set()
                await self._end_turn(
                    handle,
                    outcome=TurnOutcome.FAILED,
                    reason_code=TurnEndReason.SEND_FAILED,
                )
                return

            handle.driver_turn = driver_turn
            handle.ready.set()

            # If stop() was requested while send() was in flight, interrupt now.
            if self._is_stopping(handle.turn_id):
                await self._interrupt_driver(handle)

            await self._consume_events(handle, driver_turn)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("unexpected error running turn %s", handle.turn_id)
            if not handle.ready.is_set():
                handle.ready.set()
            if self._is_active(handle.turn_id):
                await self._end_turn(
                    handle,
                    outcome=TurnOutcome.INTERRUPTED if not handle.confirmed else TurnOutcome.FAILED,
                    reason_code=(
                        TurnEndReason.DELIVERY_UNKNOWN
                        if not handle.confirmed
                        else TurnEndReason.FAILED
                    ),
                    answer_text=handle.text if handle.confirmed and handle.text else None,
                    is_partial=True,
                )
        finally:
            handle.done.set()
            if not handle.stop_timed_out:
                await on_finished(handle)

    async def _consume_events(self, handle: TurnHandle, driver_turn: Turn) -> None:
        async for event in handle.driver.events(handle.session):
            if not self._is_active(handle.turn_id):
                return
            event_turn = getattr(event, "turn", None)
            if event_turn is not None and event_turn != driver_turn:
                continue

            if isinstance(event, ErrorEvent):
                handle.session_invalid = await self._process_ended(handle)

            if not handle.confirmed:
                decision = delivery_of(handle.vendor, event)
                if decision is None:
                    if not handle.session_invalid:
                        continue
                    decision = Delivery.UNKNOWN
                if decision is not Delivery.ACCEPTED:
                    await self._handle_unaccepted(handle, decision, event)
                    return
                await self._mark_started(handle)

            if await self._handle_confirmed_event(handle, event):
                return

        if self._is_active(handle.turn_id):
            handle.session_invalid = True
            await self._handle_stream_end(handle)

    async def _process_ended(self, handle: TurnHandle) -> bool:
        driver = handle.driver
        if not isinstance(driver, DelegateObserver):
            return False
        try:
            return (await driver.observe(handle.session, final=False)).process_ended
        except Exception:
            logger.warning("could not observe session for %s", handle.turn_id, exc_info=True)
            return False

    async def _handle_unaccepted(
        self,
        handle: TurnHandle,
        decision: Delivery,
        event: object,
    ) -> None:
        if decision is Delivery.REFUSED:
            err = event.error if isinstance(event, ErrorEvent) else None
            resume_failed = isinstance(err, ExecutionError) and err.resume_failed
            reason = TurnEndReason.RESUME_FAILED if resume_failed else TurnEndReason.SEND_FAILED
            handle.session_invalid |= resume_failed
            await self._end_turn(handle, outcome=TurnOutcome.FAILED, reason_code=reason)
            return
        if isinstance(event, ErrorEvent) and isinstance(event.error, RateLimitError):
            await self._end_turn(
                handle,
                outcome=TurnOutcome.FAILED,
                reason_code=TurnEndReason.RATE_LIMITED,
                resets_at=event.error.resets_at,
            )
            return
        await self._end_turn(
            handle,
            outcome=TurnOutcome.INTERRUPTED,
            reason_code=TurnEndReason.DELIVERY_UNKNOWN,
        )

    async def _handle_confirmed_event(self, handle: TurnHandle, event: object) -> bool:
        match event:
            case Progress():
                await self._handle_progress(handle, event.text)
                return False
            case ToolStep():
                handle.steps += 1
                await self._maybe_checkpoint(handle)
                return False
            case TurnCompleted():
                await self._finish_completed(handle, event.text)
                return True
            case ErrorEvent():
                await self._finish_error(handle, event)
                return True
            case _:
                return False

    async def _finish_completed(self, handle: TurnHandle, text: str) -> None:
        if self._is_stopping(handle.turn_id):
            partial = text or handle.text
            await self._end_turn(
                handle,
                outcome=TurnOutcome.STOPPED,
                reason_code=TurnEndReason.STOPPED,
                answer_text=partial or None,
                is_partial=True,
            )
            return
        await self._end_turn(
            handle,
            outcome=TurnOutcome.COMPLETED,
            reason_code=TurnEndReason.ANSWERED,
            answer_text=text,
            is_partial=False,
        )

    async def _finish_error(self, handle: TurnHandle, event: ErrorEvent) -> None:
        partial = handle.text or None
        if isinstance(event.error, RateLimitError):
            await self._end_turn(
                handle,
                outcome=TurnOutcome.FAILED,
                reason_code=TurnEndReason.RATE_LIMITED,
                resets_at=event.error.resets_at,
                answer_text=partial,
                is_partial=True,
            )
            return
        if self._is_stopping(handle.turn_id):
            await self._end_turn(
                handle,
                outcome=TurnOutcome.STOPPED,
                reason_code=TurnEndReason.STOPPED,
                answer_text=partial,
                is_partial=True,
            )
            return
        await self._end_turn(
            handle,
            outcome=TurnOutcome.FAILED,
            reason_code=(TurnEndReason.CRASHED if handle.session_invalid else TurnEndReason.FAILED),
            answer_text=partial,
            is_partial=True,
        )

    async def _handle_stream_end(self, handle: TurnHandle) -> None:
        if not handle.confirmed:
            await self._end_turn(
                handle,
                outcome=TurnOutcome.INTERRUPTED,
                reason_code=TurnEndReason.DELIVERY_UNKNOWN,
            )
            return
        partial = handle.text or None
        if self._is_stopping(handle.turn_id):
            await self._end_turn(
                handle,
                outcome=TurnOutcome.STOPPED,
                reason_code=TurnEndReason.STOPPED,
                answer_text=partial,
                is_partial=True,
            )
            return
        await self._end_turn(
            handle,
            outcome=TurnOutcome.FAILED,
            reason_code=TurnEndReason.CRASHED,
            answer_text=partial,
            is_partial=True,
        )

    async def _mark_started(self, handle: TurnHandle) -> None:
        handle.confirmed = True
        async with self._lock:
            turn = self._sink.state.console.turns.get(handle.turn_id)
            if turn is None or turn.phase is not TurnPhase.DISPATCHED:
                return
            await self._sink.emit(
                typed_draft(
                    ConsoleTurnStarted(turn=handle.turn_id, at=self._clock.now()),
                    actor=KERNEL_ACTOR,
                )
            )

    async def _handle_progress(self, handle: TurnHandle, delta: str) -> None:
        if delta:
            offset = len(handle.text)
            handle.text += delta
            state = self._sink.state
            if (
                self._on_stream is not None
                and handle.turn_id in state.console.turns
                and stream_visible(state, handle.turn_id)
            ):
                frame = StreamFrame(
                    turn=handle.turn_id,
                    offset=offset,
                    text=delta,
                    seq=state.seq,
                )
                await _emit_stream(self._on_stream, handle.conversation, frame)
        await self._maybe_checkpoint(handle)

    async def _maybe_checkpoint(self, handle: TurnHandle) -> None:
        now = self._clock.now()
        if (
            handle.last_progress_at is not None
            and (now - handle.last_progress_at).total_seconds() < self._progress_seconds
        ):
            return
        async with self._lock:
            state = self._sink.state
            turn = state.console.turns.get(handle.turn_id)
            if turn is None or not turn.active or turn.phase is not TurnPhase.STARTED:
                return
            self._bodies.write_partial(
                handle.turn_id, StoredPartial(text=handle.text, steps=handle.steps)
            )
            sealed = _is_sealed(state, handle.turn_id)
            await self._sink.emit(
                typed_draft(
                    ConsoleTurnProgress(
                        turn=handle.turn_id,
                        chars=None if sealed else len(handle.text),
                        steps=None if sealed else handle.steps,
                    ),
                    actor=KERNEL_ACTOR,
                )
            )
            handle.last_progress_at = now

    async def _end_turn(
        self,
        handle: TurnHandle,
        *,
        outcome: TurnOutcome,
        reason_code: TurnEndReason,
        resets_at: datetime | None = None,
        answer_text: str | None = None,
        is_partial: bool = False,
    ) -> None:
        await self._cancel_approvals(handle.turn_id)
        async with self._lock:
            state = self._sink.state
            turn = state.console.turns.get(handle.turn_id)
            if turn is None or not turn.active:
                return
            sealed = _is_sealed(state, handle.turn_id)
            msg_id: MessageId | None = None
            if answer_text is not None:
                msg_id = next_id(state, handle.conversation, "n")
                self._bodies.write_message(
                    msg_id, StoredMessage(text=answer_text, partial=is_partial)
                )
            elif handle.confirmed and handle.text:
                self._bodies.write_partial(
                    handle.turn_id, StoredPartial(text=handle.text, steps=handle.steps)
                )
            await self._sink.emit(
                typed_draft(
                    ConsoleTurnEnded(
                        turn=handle.turn_id,
                        member=handle.member,
                        round=handle.round_number,
                        outcome=outcome,
                        reason_code=reason_code,
                        resets_at=resets_at,
                        message=msg_id,
                        chars=None if sealed or msg_id is None else len(answer_text or ""),
                        steps=None if sealed or not handle.confirmed else handle.steps,
                        at=self._clock.now(),
                    ),
                    actor=KERNEL_ACTOR,
                )
            )
            for reveal in rounds_to_reveal(self._sink.state):
                await self._sink.emit(typed_draft(reveal, actor=KERNEL_ACTOR))

    async def steer(
        self,
        turn_id: TurnId,
        message_id: MessageId,
        handle: TurnHandle | None,
    ) -> SteerResult:
        """Steer ``message_id`` into ``turn_id`` or record ``queued`` / ``unknown``."""
        prep = await self._prepare_steer(turn_id, message_id)
        if isinstance(prep, SteerResult):
            return prep
        msg_seq, steer_mode, steer_text, attachments = prep
        if steer_mode == "never" or handle is None:
            return await self._record_steer(turn_id, message_id, SteerResult.QUEUED, None)
        await handle.ready.wait()
        if handle.driver_turn is None or not self._is_active(turn_id):
            return await self._record_steer(turn_id, message_id, SteerResult.QUEUED, None)
        try:
            accepted = await handle.driver.steer(
                handle.session,
                handle.driver_turn,
                TurnInput(text=steer_text, images=attachments),
            )
        except Exception as exc:  # noqa: BLE001 - driver steer failure maps to unknown
            logger.info("driver.steer failed for %s: %s", turn_id, exc)
            return await self._record_steer(turn_id, message_id, SteerResult.UNKNOWN, msg_seq)
        if not accepted:
            return await self._record_steer(turn_id, message_id, SteerResult.QUEUED, None)
        result = SteerResult.UNKNOWN if steer_mode == "written" else SteerResult.INJECTED
        return await self._record_steer(turn_id, message_id, result, msg_seq)

    async def _prepare_steer(
        self,
        turn_id: TurnId,
        message_id: MessageId,
    ) -> SteerResult | tuple[int, str, str, tuple[Path, ...]]:
        async with self._lock:
            state = self._sink.state
            msg = state.console.messages[message_id]
            if msg.steer is not None:
                return msg.steer
            turn = state.console.turns.get(turn_id)
            bound = delivery_bound(state, turn.member, turn.round) if turn is not None else None
            if (
                turn is None
                or not turn.active
                or turn.stopping
                or (bound is not None and msg.seq >= bound)
            ):
                await self._sink.emit(
                    typed_draft(
                        ConsoleInterjected(
                            turn=turn_id, message=message_id, result=SteerResult.QUEUED
                        ),
                        actor=KERNEL_ACTOR,
                    )
                )
                return SteerResult.QUEUED
            member = state.console.members[turn.member]
            profile = MEMBER_PROFILES[member.vendor]
            stored = self._bodies.read_message(message_id)
            steer_text = stored.text if stored is not None else ""
            attachments = (
                resolve_attachments(self._bodies, stored.attachments) if stored is not None else ()
            )
            return msg.seq, profile.steer, steer_text, attachments

    async def _record_steer(
        self,
        turn_id: TurnId,
        message_id: MessageId,
        result: SteerResult,
        upto_seq: int | None,
    ) -> SteerResult:
        async with self._lock:
            state = self._sink.state
            msg = state.console.messages[message_id]
            if msg.steer is not None:
                return msg.steer
            turn = state.console.turns[turn_id]
            final_result = result
            final_upto = upto_seq
            if result is SteerResult.INJECTED:
                bound = delivery_bound(state, turn.member, turn.round)
                if (
                    not turn.active
                    or turn.phase is not TurnPhase.STARTED
                    or (bound is not None and msg.seq >= bound)
                ):
                    final_result = SteerResult.UNKNOWN
            if final_result is SteerResult.QUEUED:
                final_upto = None
            await self._sink.emit(
                typed_draft(
                    ConsoleInterjected(
                        turn=turn_id,
                        message=message_id,
                        result=final_result,
                        upto_seq=final_upto,
                    ),
                    actor=KERNEL_ACTOR,
                )
            )
            return final_result

    async def stop(self, turn_id: TurnId, handle: TurnHandle | None) -> None:
        """Cancel open approvals, interrupt the driver, and mark ``unconfirmed`` on timeout."""
        await self._cancel_approvals(turn_id)
        if not self._is_active(turn_id):
            return
        if handle is None:
            return
        # One deadline bounds waiting for send, the interrupt call and the end of the turn.
        try:
            async with asyncio.timeout(self._stop_confirm_seconds):
                await handle.ready.wait()
                if handle.driver_turn is not None and self._is_active(turn_id):
                    await self._interrupt_driver(handle)
                await handle.done.wait()
        except TimeoutError:
            if not self._is_active(turn_id):
                return
            handle.stop_timed_out = True
            # The process may still run the turn: recycle it before the member's next turn.
            handle.session_invalid = True
            if handle.task is not None and not handle.task.done():
                handle.task.cancel()
                await asyncio.gather(handle.task, return_exceptions=True)
            await self._end_turn(
                handle,
                outcome=TurnOutcome.UNCONFIRMED,
                reason_code=TurnEndReason.STOP_UNCONFIRMED,
            )

    async def _cancel_approvals(self, turn_id: TurnId) -> None:
        """Close the turn's open approvals; a broker failure must not keep the turn alive
        (report #9: the page then showed 正在停止 for ever)."""
        try:
            await self._approvals.cancel_turn(turn_id)
        except Exception:
            logger.warning("cancelling the approvals of %s failed", turn_id, exc_info=True)

    async def _interrupt_driver(self, handle: TurnHandle) -> None:
        if handle.driver_turn is None:
            return
        try:
            await handle.driver.interrupt(handle.session, handle.driver_turn)
        except Exception:
            logger.warning("driver.interrupt failed for %s", handle.turn_id, exc_info=True)

    def _is_active(self, turn_id: TurnId) -> bool:
        turn = self._sink.state.console.turns.get(turn_id)
        return turn is not None and turn.active

    def _is_stopping(self, turn_id: TurnId) -> bool:
        turn = self._sink.state.console.turns.get(turn_id)
        return turn is not None and turn.stopping
