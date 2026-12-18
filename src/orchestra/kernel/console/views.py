"""What the Console V2 page reads (W2, :class:`orchestra.kernel.console.ports.ConsoleQueries`).

Built from the kernel state (ids, counts, phases) and the private store (texts). A read never
calls the session host or a driver and never writes (PCH-07). Sealed blind answers come back
without text, length, quotes, partial text or steps (13.4 封存); once revealed the same id and
seq come back with ``revealed_seq``, so a reader that asks ``after_seq`` before and after the
reveal neither sees a sealed answer early nor misses or duplicates it.
"""

import logging
from collections.abc import Callable, Mapping
from functools import partial
from typing import Protocol

from orchestra.kernel.clock import Clock
from orchestra.kernel.console.store import ConsoleStore, ConsoleStoreError
from orchestra.kernel.reducers.console import (
    busy_reason,
    changed_messages,
    changed_turns,
    delegation_status,
    delegations,
    effective_approval,
    member_status,
    pending_rounds,
)
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import (
    AskRecord,
    ConsoleConversation,
    ConsoleMember,
    ConsoleMessage,
    ConsoleTurn,
    KernelState,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    SERVICE_AUTHOR,
    USER_AUTHOR,
    ApprovalBinding,
    ApprovalView,
    AskParent,
    Capability,
    ConsoleSettings,
    ConversationId,
    ConversationSummary,
    ConversationView,
    DelegationView,
    MemberId,
    MemberStatus,
    MemberView,
    MessageView,
    NoticeItem,
    NoticeView,
    ProjectId,
    ProjectView,
    TurnView,
    conversation_of,
    number_of,
)

logger = logging.getLogger(__name__)

PAUSED_REASON = "额度已用完, 到重置时间后可以继续"
STALE_REASON = "停止未得到确认, 回收进程后才能继续"


class StateSource(Protocol):
    """Anything with the current kernel state (:class:`orchestra.kernel.ports.EventSink`)."""

    @property
    def state(self) -> KernelState: ...


def unknown_conversation(conversation: str) -> InvalidEventError:
    return InvalidEventError(
        RejectCode.UNKNOWN_OBJECT,
        f"conversation {conversation} does not exist",
        "Pick a conversation from GET /console/conversations",
    )


def unknown_member(member: str) -> InvalidEventError:
    return InvalidEventError(
        RejectCode.UNKNOWN_OBJECT,
        f"member {member} does not exist",
        "Pick a member from the conversation",
    )


class ConsoleViews:
    """:class:`orchestra.kernel.console.ports.ConsoleQueries` over the state and the store.

    ``delegate``: per vendor, whether a member's ``ask`` can be attributed and read back (gates
    P-A/P-B); a vendor not named is :attr:`Capability.UNVERIFIED` (PCH-15, never assumed).
    ``unavailable``: vendors whose direct sessions are not usable here, with the reason the page
    shows (gate P-C); their members read as ``unavailable``.
    """

    def __init__(
        self,
        source: StateSource,
        bodies: ConsoleStore,
        clock: Clock,
        *,
        delegate: Mapping[Vendor, Capability] | None = None,
        unavailable: Mapping[Vendor, str] | None = None,
    ) -> None:
        self._source = source
        self._bodies = bodies
        self._clock = clock
        self._delegate = dict(delegate or {})
        self._unavailable = dict(unavailable or {})

    # -------------------------------------------------------------- projects

    def projects(self) -> tuple[ProjectView, ...]:
        state = self._source.state
        return tuple(self._project(p) for p in sorted(state.console.projects))

    def project(self, project: ProjectId) -> ProjectView:
        if project not in self._source.state.console.projects:
            raise InvalidEventError(
                RejectCode.UNKNOWN_OBJECT,
                f"project {project} does not exist",
                "Register the directory with POST /console/projects",
            )
        return self._project(project)

    def _project(self, project: ProjectId) -> ProjectView:
        body = self._safe(lambda: self._bodies.read_project(project))
        if body is None:
            return ProjectView(id=project, title=project, path="")
        return ProjectView(id=project, title=body.title, path=body.path)

    # -------------------------------------------------------------- conversations

    def conversations(self, *, include_hidden: bool = False) -> tuple[ConversationSummary, ...]:
        """Every conversation, newest change first; deleted (hidden) ones only on request."""
        state = self._source.state
        out = [
            self._summary(state, record)
            for record in state.console.conversations.values()
            if include_hidden or not record.hidden
        ]
        return tuple(sorted(out, key=lambda s: (s.latest_seq, s.id), reverse=True))

    def summary(self, conversation: ConversationId) -> ConversationSummary:
        state = self._source.state
        record = state.console.conversations.get(conversation)
        if record is None:
            raise unknown_conversation(conversation)
        return self._summary(state, record)

    def _summary(self, state: KernelState, record: ConsoleConversation) -> ConversationSummary:
        body = self._safe(lambda: self._bodies.read_conversation(record.id))
        return ConversationSummary(
            id=record.id,
            title=body.title if body is not None else record.id,
            project=record.project,
            hidden=record.hidden,
            busy=busy_reason(state, record.id) is not None,
            latest_seq=_latest_seq(state, record),
            approval=record.approval,
            approval_effective=effective_approval(state, record.id),
        )

    def settings(self) -> ConsoleSettings:
        """T-158: the console-wide settings (the global default approval mode)."""
        return ConsoleSettings(approval_default=self._source.state.console.approval_default)

    def conversation(self, conversation: ConversationId, after_seq: int = 0) -> ConversationView:
        """Full when ``after_seq`` is 0, else the messages and turns changed after it
        (``reducers.console.changed_messages`` / ``changed_turns``). Members, delegations and
        open approvals always come in full: the page replaces those lists."""
        state = self._source.state
        record = state.console.conversations.get(conversation)
        if record is None:
            raise unknown_conversation(conversation)
        c = state.console
        messages = tuple(
            self._message(state, c.messages[m])
            for m in changed_messages(state, conversation, after_seq)
        )
        turns = tuple(
            self._turn(state, c.turns[t]) for t in changed_turns(state, conversation, after_seq)
        )
        return ConversationView(
            conversation=self._summary(state, record),
            project=self._project(record.project) if record.project is not None else None,
            members=tuple(self._member(state, c.members[m]) for m in record.members),
            messages=messages,
            turns=turns,
            delegations=tuple(
                _delegation(r, r.parent)
                for r in delegations(state, conversation)
                if r.parent is not None
            ),
            approvals=self._open_approvals(state, conversation),
            latest_seq=state.seq,
        )

    # -------------------------------------------------------------- members

    def member(self, member: MemberId) -> MemberView:
        state = self._source.state
        record = state.console.members.get(member)
        if record is None:
            raise unknown_member(member)
        return self._member(state, record)

    def _member(self, state: KernelState, member: ConsoleMember) -> MemberView:
        status = member_status(state, member.id)
        reason: str | None = None
        resets_at = None
        if status is MemberStatus.PAUSED:
            last = state.console.turns[member.last_turn] if member.last_turn else None
            resets_at = last.resets_at if last is not None else None
            if resets_at is not None and self._clock.now() >= resets_at:
                status = (
                    MemberStatus.QUEUED if pending_rounds(state, member.id) else MemberStatus.IDLE
                )
                resets_at = None
            else:
                reason = PAUSED_REASON
        elif status is MemberStatus.UNAVAILABLE:
            reason = STALE_REASON
        vendor_reason = self._unavailable.get(member.vendor)
        if vendor_reason is not None and status in (MemberStatus.IDLE, MemberStatus.QUEUED):
            status, reason = MemberStatus.UNAVAILABLE, vendor_reason
        stored = self._safe(lambda: self._bodies.read_member(member.id))
        return MemberView(
            id=member.id,
            vendor=member.vendor,
            model=member.model,
            effort=member.effort,
            name=stored.name if stored is not None else None,
            status=status,
            reason=reason,
            resets_at=resets_at,
            generation=member.generation,
            delegate=self._delegate.get(member.vendor, Capability.UNVERIFIED),
            removed=member.removed,
        )

    # -------------------------------------------------------------- messages and turns

    def _message(self, state: KernelState, message: ConsoleMessage) -> MessageView:
        if message.sealed:
            return MessageView(
                id=message.id,
                seq=message.seq,
                author=message.author,
                round=message.round,
                at=message.at,
                text="",
                chars=None,
                turn=message.turn,
                sealed=True,
            )
        body = self._safe(lambda: self._bodies.read_message(message.id))
        if body is None:
            logger.warning("console message %s has no stored body", message.id)
        text = body.text if body is not None else ""
        chars = message.chars
        if chars is None and body is not None:
            chars = len(body.text)  # a revealed answer: the events never carried its length
        user = message.author == USER_AUTHOR
        return MessageView(
            id=message.id,
            seq=message.seq,
            author=message.author,
            round=message.round,
            at=message.at,
            text=text,
            chars=chars,
            quotes=body.quotes if body is not None else (),
            attachments=body.attachments if body is not None else (),
            recipients=message.recipients if user else (),
            mode=message.mode if user else None,
            turn=message.turn,
            revealed_seq=message.revealed_seq,
            notice=self._notice(state, message),
        )

    @staticmethod
    def _notice(state: KernelState, message: ConsoleMessage) -> NoticeView | None:
        if message.author != SERVICE_AUTHOR or not message.recipients:
            return None
        items = tuple(
            NoticeItem(ask=r.id, target=r.target, status=r.status.value)
            for ask_id in message.asks
            if (r := state.asks.get(ask_id)) is not None
        )
        return NoticeView(member=message.recipients[0], items=items)

    def _turn(self, state: KernelState, turn: ConsoleTurn) -> TurnView:
        conversation = state.console.conversations[conversation_of(turn.id)]
        sealed = conversation.rounds[turn.round].sealed
        partial_text: str | None = None
        partial_offset: int | None = None
        steps = turn.steps
        if not sealed:
            checkpoint = self._safe(partial(self._bodies.read_partial, turn.id))
            if checkpoint is not None:
                steps = max(steps or 0, checkpoint.steps)
                if turn.message is None:
                    partial_text = checkpoint.text
                    partial_offset = len(checkpoint.text)
        return TurnView(
            turn=turn.id,
            member=turn.member,
            round=turn.round,
            phase=turn.phase,
            outcome=turn.outcome,
            reason_code=turn.reason_code,
            resets_at=turn.resets_at,
            stopping=turn.stopping and turn.active,
            partial_text=partial_text,
            partial_offset=partial_offset,
            steps=None if sealed else steps,
            omitted=turn.omitted,
            message=turn.message,
        )

    # -------------------------------------------------------------- approvals

    def approvals(self) -> tuple[ApprovalView, ...]:
        """Every open approval of every conversation, oldest first."""
        return self._open_approvals(self._source.state, None)

    def _open_approvals(
        self, state: KernelState, conversation: ConversationId | None
    ) -> tuple[ApprovalView, ...]:
        out: list[ApprovalView] = []
        c = state.console
        for approval in sorted(
            c.approvals.values(),
            key=lambda a: (a.opened_at, conversation_of(a.id), number_of(a.id)),
        ):
            if approval.outcome is not None:
                continue
            if conversation is not None and conversation_of(approval.id) != conversation:
                continue
            prompt = self._safe(partial(self._bodies.read_approval, approval.id))
            if prompt is None:
                logger.warning("console approval %s has no stored prompt", approval.id)
                continue
            binding = ApprovalBinding(
                conversation=conversation_of(approval.id),
                member=approval.member,
                generation=approval.generation,
                turn=approval.turn,
            )
            out.append(
                ApprovalView(
                    approval=approval.id,
                    binding=binding,
                    prompt=prompt,
                    opened_at=approval.opened_at,
                    expires_at=approval.expires_at,
                )
            )
        return tuple(out)

    # -------------------------------------------------------------- helpers

    @staticmethod
    def _safe[T](read: Callable[[], T | None]) -> T | None:
        """A damaged file reads as missing (logged): one bad body must not hide a whole page."""
        try:
            return read()
        except ConsoleStoreError as exc:
            logger.warning("console store: %s", exc)
            return None


def _latest_seq(state: KernelState, record: ConsoleConversation) -> int:
    c = state.console
    seqs = [record.saved_seq]
    for message in c.messages.values():
        if conversation_of(message.id) == record.id:
            seqs.extend(
                s for s in (message.seq, message.revealed_seq, message.steered_seq) if s is not None
            )
    seqs.extend(t.touched_seq for t in c.turns.values() if conversation_of(t.id) == record.id)
    seqs.extend(
        a.closed_seq
        for a in c.approvals.values()
        if conversation_of(a.id) == record.id and a.closed_seq is not None
    )
    return max(seqs)


def _delegation(record: AskRecord, parent: AskParent) -> DelegationView:
    model = record.model.observed or record.model.resolved or record.model.requested
    return DelegationView(
        ask_id=record.id,
        parent=parent,
        target=record.target,
        status=delegation_status(record),
        model=model,
        effort=record.effort,
        accepted_seq=record.accepted_seq,
        request_key=record.request_key,
        accepted_at=record.accepted_at,
        started_at=record.started_at,
        finished_at=record.finished_at,
        delivered_at=record.delivered_at,
        delivered_seq=record.delivered_seq,
        continue_from=record.continue_from,
        denied_count=len(record.denied),
        denied=tuple(d.action[:80] for d in record.denied[:3]),
        reason=record.reason[:200] if record.reason else None,
    )
