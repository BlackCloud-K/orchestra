"""Console V2 test helpers (T-127): a run builder over the reducer, and fakes of the W-package
seams of ``orchestra.kernel.console.ports`` so a package can be tested before the others land.
"""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path

from orchestra.kernel.console.ports import ApprovalClosedError
from orchestra.kernel.console.store import StoredMember
from orchestra.kernel.reducers.console import (
    delivery_bound,
    next_conversation_id,
    next_id,
    next_round,
)
from orchestra.kernel.reducers.errors import InvalidEventError
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalKind,
    ApprovalOutcome,
    ApprovalPrompt,
    ApprovalRef,
    ConversationId,
    DeliveryPackage,
    MemberId,
    MessageId,
    ProjectId,
    ReleaseReason,
    RoundMode,
    SteerResult,
    StoredConversation,
    StoredMessage,
    StoredPartial,
    StoredProject,
    TurnEndReason,
    TurnId,
    TurnOutcome,
    UploadId,
)
from orchestra.schemas.events import Actor, KernelActor, UserActor
from orchestra.schemas.payloads import (
    ConsoleApprovalClosed,
    ConsoleApprovalOpened,
    ConsoleConversationSaved,
    ConsoleMemberSaved,
    ConsoleMessagePosted,
    ConsoleSessionBound,
    ConsoleTurnDispatched,
    ConsoleTurnEnded,
    ConsoleTurnStarted,
    Payload,
)

from support import Run

AT = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
CONSOLE = UserActor(entry="console")
KERNEL = KernelActor()


class ConsoleRun:
    """Applies console events the way the kernel does (check, commit, reduce)."""

    def __init__(self) -> None:
        self.run = Run()
        self._keys = 0

    @property
    def state(self) -> KernelState:
        return self.run.state

    @property
    def seq(self) -> int:
        return self.run.state.seq

    def do(self, payload: Payload, actor: Actor = KERNEL) -> KernelState:
        return self.run.do(payload, actor=actor, mission=None)

    def reject(self, payload: Payload, actor: Actor = KERNEL) -> InvalidEventError:
        return self.run.reject(payload, actor=actor, mission=None)

    # -------------------------------------------------------------- setups

    def conversation(self, project: ProjectId | None = None) -> ConversationId:
        conversation = next_conversation_id(self.state)
        self.do(ConsoleConversationSaved(conversation=conversation, project=project), CONSOLE)
        return conversation

    def member(self, conversation: ConversationId, vendor: Vendor = Vendor.CLAUDE) -> MemberId:
        member = next_id(self.state, conversation, "m")
        self.do(ConsoleMemberSaved(member=member, vendor=vendor), CONSOLE)
        return member

    def post_payload(
        self,
        conversation: ConversationId,
        recipients: Sequence[MemberId],
        mode: RoundMode | None = None,
        *,
        joins_turn: TurnId | None = None,
        chars: int = 5,
    ) -> ConsoleMessagePosted:
        self._keys += 1
        if mode is None:
            mode = RoundMode.SINGLE if len(recipients) == 1 else RoundMode.ORDERED
        round_number = (
            self.state.console.turns[joins_turn].round
            if joins_turn is not None
            else next_round(self.state, conversation)
        )
        return ConsoleMessagePosted(
            message=next_id(self.state, conversation, "n"),
            round=round_number,
            recipients=tuple(recipients),
            mode=mode,
            chars=chars,
            client_key=f"k-{self._keys}",
            joins_turn=joins_turn,
            at=AT,
        )

    def post(
        self,
        conversation: ConversationId,
        recipients: Sequence[MemberId],
        mode: RoundMode | None = None,
        *,
        joins_turn: TurnId | None = None,
    ) -> MessageId:
        payload = self.post_payload(conversation, recipients, mode, joins_turn=joins_turn)
        self.do(payload, CONSOLE)
        return payload.message

    def bind(self, member: MemberId, session: str = "s-1", *, resumed: bool = False) -> int:
        record = self.state.console.members[member]
        generation = record.generation if resumed else record.generation + 1
        self.do(
            ConsoleSessionBound(
                member=member,
                generation=generation,
                vendor=record.vendor,
                session=session,
                resumed=resumed,
                at=AT,
            )
        )
        return generation

    def dispatch_payload(
        self,
        member: MemberId,
        round_number: int,
        *,
        upto: int | None = None,
        extra: Sequence[MessageId] = (),
    ) -> ConsoleTurnDispatched:
        """``upto`` defaults to the latest seq, kept below ``delivery_bound``."""
        record = self.state.console.members[member]
        conversation = member.split(".")[0]
        if upto is None:
            bound = delivery_bound(self.state, member, round_number)
            upto = self.seq if bound is None else min(self.seq, bound - 1)
        return ConsoleTurnDispatched(
            turn=next_id(self.state, conversation, "t"),
            member=member,
            generation=max(record.generation, 1),
            round=round_number,
            upto_seq=upto,
            messages=1,
            extra=tuple(extra),
            at=AT,
        )

    def dispatch(
        self,
        member: MemberId,
        round_number: int,
        *,
        upto: int | None = None,
        extra: Sequence[MessageId] = (),
    ) -> TurnId:
        payload = self.dispatch_payload(member, round_number, upto=upto, extra=extra)
        self.do(payload)
        return payload.turn

    def start(self, turn: TurnId) -> None:
        self.do(ConsoleTurnStarted(turn=turn, at=AT))

    def end_payload(
        self,
        turn: TurnId,
        outcome: TurnOutcome = TurnOutcome.COMPLETED,
        reason: TurnEndReason = TurnEndReason.ANSWERED,
        *,
        answer: bool = True,
        chars: int | None = 7,
    ) -> ConsoleTurnEnded:
        record = self.state.console.turns[turn]
        conversation = turn.split(".")[0]
        return ConsoleTurnEnded(
            turn=turn,
            member=record.member,
            round=record.round,
            outcome=outcome,
            reason_code=reason,
            message=next_id(self.state, conversation, "n") if answer else None,
            chars=chars,
            at=AT,
        )

    def end(
        self,
        turn: TurnId,
        outcome: TurnOutcome = TurnOutcome.COMPLETED,
        reason: TurnEndReason = TurnEndReason.ANSWERED,
        *,
        answer: bool = True,
        chars: int | None = 7,
    ) -> MessageId | None:
        payload = self.end_payload(turn, outcome, reason, answer=answer, chars=chars)
        self.do(payload)
        return payload.message

    def answer(self, member: MemberId, round_number: int, *, chars: int | None = 7) -> TurnId:
        """Dispatch, confirm and complete one turn of a live member."""
        turn = self.dispatch(member, round_number)
        self.start(turn)
        self.end(turn, chars=chars)
        return turn

    def open_approval(self, turn: TurnId) -> ApprovalRef:
        record = self.state.console.turns[turn]
        approval = next_id(self.state, turn.split(".")[0], "a")
        self.do(
            ConsoleApprovalOpened(
                approval=approval,
                turn=turn,
                member=record.member,
                generation=record.generation,
                kind=ApprovalKind.COMMAND,
                at=AT,
                expires_at=AT + timedelta(minutes=30),
            )
        )
        return approval

    def close_approval(
        self, approval: ApprovalRef, outcome: ApprovalOutcome, option: str | None = None
    ) -> None:
        actor: Actor = (
            CONSOLE if outcome in (ApprovalOutcome.ALLOWED, ApprovalOutcome.DENIED) else KERNEL
        )
        self.do(
            ConsoleApprovalClosed(approval=approval, outcome=outcome, option=option, at=AT), actor
        )


# ---------------------------------------------------------------------------- W-package fakes


class MemoryBodies:
    """An in-memory :class:`orchestra.kernel.console.ports.ConsoleBodies` (W2 stand-in)."""

    def __init__(self) -> None:
        self.projects: dict[str, StoredProject] = {}
        self.conversations: dict[str, StoredConversation] = {}
        self.messages: dict[str, StoredMessage] = {}
        self.partials: dict[str, StoredPartial] = {}
        self.packages: dict[str, DeliveryPackage] = {}
        self.prompts: dict[str, ApprovalPrompt] = {}
        self.uploads: dict[str, Path] = {}
        self.members: dict[str, StoredMember] = {}

    def write_member(self, member: MemberId, body: StoredMember) -> None:
        self.members[member] = body

    def read_member(self, member: MemberId) -> StoredMember | None:
        return self.members.get(member)

    def write_project(self, project: ProjectId, body: StoredProject) -> None:
        self.projects[project] = body

    def read_project(self, project: ProjectId) -> StoredProject | None:
        return self.projects.get(project)

    def write_conversation(self, conversation: ConversationId, body: StoredConversation) -> None:
        self.conversations[conversation] = body

    def read_conversation(self, conversation: ConversationId) -> StoredConversation | None:
        return self.conversations.get(conversation)

    def write_message(self, message: MessageId, body: StoredMessage) -> None:
        self.messages[message] = body

    def read_message(self, message: MessageId) -> StoredMessage | None:
        return self.messages.get(message)

    def write_partial(self, turn: TurnId, body: StoredPartial) -> None:
        self.partials[turn] = body

    def read_partial(self, turn: TurnId) -> StoredPartial | None:
        return self.partials.get(turn)

    def write_package(self, turn: TurnId, package: DeliveryPackage) -> None:
        self.packages[turn] = package

    def read_package(self, turn: TurnId) -> DeliveryPackage | None:
        return self.packages.get(turn)

    def write_approval(self, approval: ApprovalRef, prompt: ApprovalPrompt) -> None:
        self.prompts[approval] = prompt

    def read_approval(self, approval: ApprovalRef) -> ApprovalPrompt | None:
        return self.prompts.get(approval)

    def save_upload(self, name: str, data: bytes) -> UploadId:
        upload = f"U-{len(self.uploads):016x}"
        self.uploads[upload] = Path(name)
        del data
        return upload

    def upload_path(self, upload: UploadId) -> Path | None:
        return self.uploads.get(upload)


class RecordingHost:
    """A :class:`orchestra.kernel.console.ports.SessionHost` stand-in for W6: it records what
    it was asked and never touches a driver (the zero-call check of ACC-29 counts these)."""

    def __init__(self, steer: SteerResult = SteerResult.QUEUED) -> None:
        self.calls: list[tuple[str, str]] = []
        self._steer = steer

    async def deliver(self, member: MemberId, round_number: int) -> TurnId | None:
        self.calls.append(("deliver", f"{member}@{round_number}"))
        return None

    async def steer(self, turn: TurnId, message: MessageId) -> SteerResult:
        self.calls.append(("steer", f"{turn}<-{message}"))
        return self._steer

    async def stop(self, turn: TurnId) -> None:
        self.calls.append(("stop", turn))

    async def release(self, member: MemberId, reason: ReleaseReason) -> None:
        self.calls.append(("release", f"{member}:{reason.value}"))

    async def recover(self) -> None:
        self.calls.append(("recover", ""))

    async def close(self) -> None:
        self.calls.append(("close", ""))


class RefusingBroker:
    """A :class:`orchestra.kernel.console.ports.ApprovalBroker` stand-in for W3/W6 before W7:
    every question is refused at once, every answer finds it closed."""

    def __init__(self) -> None:
        self.asked: list[ApprovalBinding] = []

    async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str:
        self.asked.append(binding)
        return prompt.refusal

    async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome:
        raise ApprovalClosedError(f"approval {approval} is closed; {option_id} changes nothing")

    async def cancel_turn(self, turn: TurnId) -> None:
        del turn
