"""Approval broker for personal Console V2 members (W7, architecture 13.5, PCH-10).

:class:`ConsoleApprovalBroker` implements :class:`orchestra.kernel.console.ports.ApprovalBroker`.
Every question is bound to a specific ``(conversation, member, generation, turn)`` via
:class:`~orchestra.schemas.console.ApprovalBinding` — never a bare vendor session id — so
concurrent members or conversations cannot cross-talk, and stale turns/generations are refused
before any event is written.

Exact wiring for W6::

    lock = asyncio.Lock()  # shared with W2 ConsoleCommandService and W3 ConsoleSessionHost
    broker = ConsoleApprovalBroker(
        kernel,
        store,
        clock,
        write_lock=lock,
        approval_minutes=config.console.approval_minutes,
    )
    host = ConsoleSessionHost(
        kernel,
        store,
        clock,
        driver_factory=member_driver_factory,
        chats_root=local_app_data / "Orchestra" / "chats",
        approvals=broker,
        config=config.console,
        write_lock=lock,
    )
    await host.recover()       # closes pre-restart open approvals via restart_payloads
    ...
    await broker.shutdown()    # on shutdown: cancels open approvals and unblocks waiting asks
    await host.close()         # after commands.aclose()
"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from orchestra.kernel.clock import Clock
from orchestra.kernel.console.ports import ApprovalClosedError, ConsoleBodies
from orchestra.kernel.ports import EventSink
from orchestra.kernel.reducers import check
from orchestra.kernel.reducers.console import CONSOLE_ENTRY, next_id
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import ConsoleApproval, KernelState
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalOutcome,
    ApprovalPrompt,
    ApprovalRef,
    TurnId,
    TurnPhase,
    conversation_of,
    number_of,
)
from orchestra.schemas.events import KernelActor, UserActor
from orchestra.schemas.payloads import (
    ConsoleApprovalClosed,
    ConsoleApprovalOpened,
    typed_draft,
)

DEFAULT_APPROVAL_MINUTES = 30

KERNEL_ACTOR = KernelActor()
CONSOLE_USER = UserActor(entry=CONSOLE_ENTRY)


@dataclass(slots=True)
class _PendingApproval:
    approval: ApprovalRef
    binding: ApprovalBinding
    prompt: ApprovalPrompt
    expires_at: datetime
    future: asyncio.Future[str]


class ConsoleApprovalBroker:
    """In-flight approval coordinator backed by the kernel event log and private store."""

    def __init__(
        self,
        sink: EventSink,
        bodies: ConsoleBodies,
        clock: Clock,
        write_lock: asyncio.Lock | None = None,
        approval_minutes: int | float = DEFAULT_APPROVAL_MINUTES,
    ) -> None:
        if approval_minutes <= 0:
            raise ValueError("approval_minutes must be positive")
        self._sink = sink
        self._bodies = bodies
        self._clock = clock
        self._lock = write_lock if write_lock is not None else asyncio.Lock()
        self._approval_minutes = float(approval_minutes)
        self._pending: dict[ApprovalRef, _PendingApproval] = {}
        self._closed = False

    async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str:
        """Store ``prompt``, emit ``console.approval_opened``, and wait for the single answer.

        Returns ``prompt.refusal`` without writing an event when the broker is shut down or
        ``binding`` does not match the currently running turn/generation. Waiting never holds
        ``write_lock``.
        """
        if self._closed:
            return prompt.refusal

        async with self._lock:
            if self._closed:
                return prompt.refusal
            state = self._sink.state
            if not _binding_matches_running_turn(state, binding):
                return prompt.refusal

            approval_id: ApprovalRef = next_id(state, binding.conversation, "a")
            opened_at = self._clock.now()
            expires_at = opened_at + timedelta(minutes=self._approval_minutes)
            draft = typed_draft(
                ConsoleApprovalOpened(
                    approval=approval_id,
                    turn=binding.turn,
                    member=binding.member,
                    generation=binding.generation,
                    kind=prompt.kind,
                    at=opened_at,
                    expires_at=expires_at,
                ),
                actor=KERNEL_ACTOR,
            )
            check(state, draft)
            self._bodies.write_approval(approval_id, prompt)
            await self._sink.emit(draft)

            loop = asyncio.get_running_loop()
            entry = _PendingApproval(
                approval=approval_id,
                binding=binding,
                prompt=prompt,
                expires_at=expires_at,
                future=loop.create_future(),
            )
            self._pending[approval_id] = entry

        try:
            async with asyncio.timeout(self._approval_minutes * 60.0):
                return await entry.future
        except TimeoutError:
            return await self._expire_or_honour(approval_id, prompt)
        except asyncio.CancelledError:
            await self._close_if_open(approval_id, ApprovalOutcome.CANCELLED, prompt.refusal)
            raise
        finally:
            self._pending.pop(approval_id, None)

    async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome:
        """Record the user's answer for ``approval`` and wake the waiting ``ask``.

        Raises :class:`InvalidEventError` (``UNKNOWN_OBJECT``) for an unknown approval,
        :class:`InvalidEventError` (``INVALID_PAYLOAD``) if ``option_id`` is not in the
        prompt's options (leaving the approval open), and :class:`ApprovalClosedError` (W6: 409)
        if already closed, expired, cancelled on restart, or belonging to a non-running turn.
        """
        async with self._lock:
            state = self._sink.state
            record = state.console.approvals.get(approval)
            if record is None:
                raise InvalidEventError(
                    RejectCode.UNKNOWN_OBJECT,
                    f"approval {approval} does not exist",
                    "Answer an approval listed by GET /console/approvals",
                )
            if record.outcome is not None:
                raise ApprovalClosedError(
                    f"approval {approval} was already closed as {record.outcome.value}"
                )

            turn = state.console.turns.get(record.turn)
            if (
                turn is None
                or not turn.active
                or turn.phase is not TurnPhase.STARTED
                or turn.stopping
            ):
                raise ApprovalClosedError(
                    f"approval {approval} belongs to a closed or stopping turn {record.turn}"
                )

            now = self._clock.now()
            entry = self._pending.get(approval)
            prompt = entry.prompt if entry is not None else self._bodies.read_approval(approval)

            if now >= record.expires_at:
                await self._sink.emit(
                    typed_draft(
                        ConsoleApprovalClosed(
                            approval=approval,
                            outcome=ApprovalOutcome.EXPIRED,
                            at=now,
                        ),
                        actor=KERNEL_ACTOR,
                    )
                )
                if entry is not None and not entry.future.done():
                    entry.future.set_result(entry.prompt.refusal)
                raise ApprovalClosedError(
                    f"approval {approval} expired at {record.expires_at.isoformat()}"
                )

            if prompt is None:
                raise InvalidEventError(
                    RejectCode.UNKNOWN_OBJECT,
                    f"prompt for approval {approval} is missing",
                    "Refresh approvals from GET /console/approvals",
                )

            option = next((opt for opt in prompt.options if opt.id == option_id), None)
            if option is None:
                raise InvalidEventError(
                    RejectCode.INVALID_PAYLOAD,
                    f"unknown option {option_id!r} for approval {approval}",
                    "Pick one of the approval prompt's option ids",
                )

            outcome = ApprovalOutcome.ALLOWED if option.allow else ApprovalOutcome.DENIED
            await self._sink.emit(
                typed_draft(
                    ConsoleApprovalClosed(
                        approval=approval,
                        outcome=outcome,
                        option=option_id,
                        at=now,
                    ),
                    actor=CONSOLE_USER,
                )
            )
            if entry is not None and not entry.future.done():
                entry.future.set_result(option_id)
            return outcome

    async def cancel_turn(self, turn: TurnId) -> None:
        """Close all open approvals of ``turn`` as ``CANCELLED`` before ``turn_ended``."""
        async with self._lock:
            await self._cancel_matching(lambda a: a.turn == turn)

    async def shutdown(self) -> None:
        """Close all open approvals as ``CANCELLED`` and refuse any subsequent ``ask``."""
        async with self._lock:
            self._closed = True
            await self._cancel_matching(lambda _a: True)
            for entry in self._pending.values():
                if not entry.future.done():
                    entry.future.set_result(entry.prompt.refusal)
            self._pending.clear()

    async def _expire_or_honour(self, approval_id: ApprovalRef, prompt: ApprovalPrompt) -> str:
        async with self._lock:
            record = self._sink.state.console.approvals.get(approval_id)
            if record is not None and record.outcome is None:
                await self._sink.emit(
                    typed_draft(
                        ConsoleApprovalClosed(
                            approval=approval_id,
                            outcome=ApprovalOutcome.EXPIRED,
                            at=self._clock.now(),
                        ),
                        actor=KERNEL_ACTOR,
                    )
                )
                entry = self._pending.get(approval_id)
                if entry is not None and not entry.future.done():
                    entry.future.set_result(prompt.refusal)
                return prompt.refusal
            if (
                record is not None
                and record.outcome in (ApprovalOutcome.ALLOWED, ApprovalOutcome.DENIED)
                and record.option is not None
            ):
                return record.option
            return prompt.refusal

    async def _close_if_open(
        self, approval_id: ApprovalRef, outcome: ApprovalOutcome, refusal: str
    ) -> None:
        async with self._lock:
            record = self._sink.state.console.approvals.get(approval_id)
            if record is not None and record.outcome is None:
                await self._sink.emit(
                    typed_draft(
                        ConsoleApprovalClosed(
                            approval=approval_id,
                            outcome=outcome,
                            at=self._clock.now(),
                        ),
                        actor=KERNEL_ACTOR,
                    )
                )
            entry = self._pending.get(approval_id)
            if entry is not None and not entry.future.done():
                entry.future.set_result(refusal)

    async def _cancel_matching(self, predicate: Callable[[ConsoleApproval], bool]) -> None:
        state = self._sink.state
        open_approvals = sorted(
            (a for a in state.console.approvals.values() if a.outcome is None and predicate(a)),
            key=lambda a: (conversation_of(a.id), number_of(a.id)),
        )
        for approval in open_approvals:
            await self._sink.emit(
                typed_draft(
                    ConsoleApprovalClosed(
                        approval=approval.id,
                        outcome=ApprovalOutcome.CANCELLED,
                        at=self._clock.now(),
                    ),
                    actor=KERNEL_ACTOR,
                )
            )
            entry = self._pending.get(approval.id)
            if entry is not None and not entry.future.done():
                entry.future.set_result(entry.prompt.refusal)


def _binding_matches_running_turn(state: KernelState, binding: ApprovalBinding) -> bool:
    if conversation_of(binding.turn) != binding.conversation:
        return False
    if conversation_of(binding.member) != binding.conversation:
        return False
    turn = state.console.turns.get(binding.turn)
    if turn is None or not turn.active or turn.phase is not TurnPhase.STARTED or turn.stopping:
        return False
    if turn.member != binding.member or turn.generation != binding.generation:
        return False
    member = state.console.members.get(binding.member)
    return member is not None and member.generation == binding.generation
