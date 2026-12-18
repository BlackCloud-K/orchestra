"""Questions a chat brain's CLI asks about using a tool, answered on the console (T-079).

Claude Code asks through its permission-prompt tool (an MCP tool of the kernel's server that
calls :meth:`PermissionBroker.ask`), agy through ``session/request_permission`` (the driver
calls :meth:`PermissionBroker.ask_agy`). Both are judged by
:func:`orchestra.kernel.permissions.judge`:

* ``allow``: the CLI is told yes;
* ``deny``: told no, nobody is asked;
* ``ask``: ``approval.requested`` makes a card. With the user here, the CLI waits for the
  answer (at most ``wait_minutes``). With the user away, or after the wait, the CLI is told no
  with a message that says to carry on with other work: ``tool_permission.deferred`` is written
  and the card stays. When the user answers such a card later the host tells the brain.
  A stopped turn answers no and closes the card as rejected.

Every state change is written before the CLI is answered (ADR-04).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass

from orchestra.kernel.commands import Commands
from orchestra.kernel.identity import actor_thread
from orchestra.kernel.permissions import (
    Judgement,
    PermissionPolicy,
    ToolKind,
    ToolRequest,
    Verdict,
    judge,
    request_from_acp,
    request_from_claude,
    request_from_codex,
)
from orchestra.kernel.presence import user_present
from orchestra.kernel.reducers.state import ApprovalState, ApprovalStatus, KernelState
from orchestra.schemas.common import ApprovalId, Vendor
from orchestra.schemas.config import BrainPermissionsConfig
from orchestra.schemas.events import BrainActor, Event, EventType
from orchestra.schemas.payloads import (
    DEFAULT_THREAD_ID,
    ApprovalKind,
    ApprovalResolved,
    ThreadId,
    ToolPermissionDeferredReason,
    ToolPermissionRequest,
)

log = logging.getLogger(__name__)

BranchReader = Callable[[], Awaitable[str | None]]
"""Reads the branch checked out in the project (``None`` when it cannot be told)."""

_NAMES = {Vendor.CLAUDE: "Claude", Vendor.AGY: "Gemini", Vendor.CODEX: "Codex"}

AWAY_MESSAGE = (
    "用户不在, 这一步已记下, 等用户回来再确认。不要因此停下: 继续做其他不依赖它的工作, "
    "最后汇报时列出这一步没做成、待确认。"
)
TIMEOUT_MESSAGE = (
    "用户暂时没回应, 这一步先放着, 审批卡片还留在控制台上。不要因此停下: 继续做其他不依赖它的"
    "工作; 用户之后点了允许, 会通知你。最后汇报时列出这一步没做成、待确认。"
)
STOPPED_MESSAGE = "用户停止了这一轮, 这一步没有执行。"
REFUSED_MESSAGE = (
    "用户拒绝了这一步。换个做法, 或者在聊天里问用户; 不要硬绕过去, 也不要因此停下其他工作。"
)


@dataclass(frozen=True, slots=True)
class Refusal:
    """One call that was refused: what it was, and why in a few words."""

    summary: str
    reason: str


_REFUSAL_REASONS = {
    AWAY_MESSAGE: "用户不在",
    TIMEOUT_MESSAGE: "用户没回应",
    REFUSED_MESSAGE: "用户拒绝",
}


def refusal_note(refusals: list[Refusal]) -> str:
    """The kernel's note to a brain whose CLI ended the turn after refused calls."""
    listed = "; ".join(f"{r.summary} — {r.reason}" for r in refusals)
    return (
        f"[内核] 上一轮这些操作没有执行：{listed}。已记下（待你确认清单里有）。"  # noqa: RUF001
        "继续做剩下不依赖它们的工作；做完后汇报。"  # noqa: RUF001
    )


def question_for(request: ToolPermissionRequest) -> str:
    """The yes/no question of a card."""
    who = _NAMES.get(request.brain, request.brain.value)
    return f"允许 {who} 使用 {request.tool}: {request.summary}"


def permission_notice(approval: ApprovalId, found: ApprovalState) -> str:
    """What a brain is told when the user answers, later, a question its CLI was refused."""
    card = found.tool_permission
    assert card is not None  # noqa: S101 - the caller picks tool_permission approvals
    what = f"{card.tool}: {card.summary}"
    lead = "[系统事件 · 来自 Orchestra 内核]"
    if found.status is ApprovalStatus.APPROVED:
        return (
            f"{lead} 用户批准了你之前被搁置的操作 ({approval}): {what}。现在可以执行了。"
            "先做完手头的事, 还是先去执行它, 由你判断。"
        )
    return (
        f"{lead} 用户拒绝了你之前被搁置的操作 ({approval}): {what}。不要执行它; 换个做法, 或者在"
        "聊天里问用户, 同样不要因此停下其他工作。"
    )


@dataclass(frozen=True, slots=True)
class PermissionAnswer:
    """What the CLI is told."""

    allow: bool
    message: str = ""

    @classmethod
    def yes(cls) -> "PermissionAnswer":
        return cls(allow=True)

    @classmethod
    def no(cls, message: str) -> "PermissionAnswer":
        return cls(allow=False, message=message)


@dataclass(slots=True)
class _Waiting:
    brain: Vendor
    thread: ThreadId
    future: "asyncio.Future[bool | None]"
    """``True``/``False``: the user's answer; ``None``: the turn was stopped."""


class PermissionBroker:
    """Kernel-side owner of the questions in flight."""

    def __init__(
        self,
        commands: Commands,
        config: BrainPermissionsConfig,
        policy: PermissionPolicy,
        branch_of: BranchReader | None = None,
    ) -> None:
        self.commands = commands
        self.config = config
        self.policy = policy
        self.branch_of = branch_of
        self._waiting: dict[ApprovalId, _Waiting] = {}
        self._refused: dict[tuple[Vendor, ThreadId], list[Refusal]] = {}

    # ------------------------------------------------------------------ entry points

    async def ask_claude(
        self, actor: BrainActor, tool_name: str, tool_input: object
    ) -> PermissionAnswer:
        """Claude Code's permission-prompt call: it asked because one of its rules says ask, or
        because its own safeguards do; only a finer rule here may overrule that."""
        return await self._ask(actor, request_from_claude(tool_name, tool_input), cli_asked=True)

    async def ask_agy(self, actor: BrainActor, params: object) -> PermissionAnswer:
        """agy's ``session/request_permission``: this judgement is the only rule."""
        return await self._ask(actor, request_from_acp(params), cli_asked=False)

    async def ask_codex(
        self,
        actor: BrainActor,
        method: str,
        params: object,
        item: object = None,
    ) -> PermissionAnswer:
        """Codex's approval request (``untrusted``: every command and patch is one): this
        judgement is the only rule."""
        return await self._ask(actor, request_from_codex(method, params, item), cli_asked=False)

    def cancel(self, brain: Vendor, thread: ThreadId) -> int:
        """The user stopped the turn of ``brain`` in ``thread``: its open questions are
        answered no. Returns how many."""
        found = [w for w in self._waiting.values() if w.brain is brain and w.thread == thread]
        for waiting in found:
            if not waiting.future.done():
                waiting.future.set_result(None)
        return len(found)

    async def on_event(self, event: Event, _state: KernelState) -> None:
        """Kernel listener: the user's answer ends the wait of the CLI that asked."""
        if event.type is not EventType.APPROVAL_RESOLVED:
            return
        resolved = ApprovalResolved.model_validate(event.payload)
        found = self.commands.kernel.state.approvals.get(resolved.approval)
        if (
            resolved.approved
            and found is not None
            and found.kind is ApprovalKind.TOOL_PERMISSION
            and found.reuse_until is None
        ):
            # The user allowed it (on the spot, late, or on coming back): the identical call
            # may run once more without a card (T-080).
            await self.commands.grant_tool_permission_reuse(
                resolved.approval, self.config.reuse_minutes
            )
        waiting = self._waiting.get(resolved.approval)
        if waiting is not None and not waiting.future.done():
            waiting.future.set_result(resolved.approved)

    async def recover(self) -> int:
        """After a restart no CLI waits any more: every question still open is marked as
        unanswered (``timeout``), so the brain is told when the user answers it later."""
        state = self.commands.kernel.state
        stale = [
            approval
            for approval, found in state.approvals.items()
            if found.kind is ApprovalKind.TOOL_PERMISSION
            and found.status is ApprovalStatus.PENDING
            and found.deferred is None
            and approval not in self._waiting
        ]
        for approval in stale:
            await self.commands.defer_tool_permission(approval, "timeout")
        return len(stale)

    # ------------------------------------------------------------------ the decision

    def take_refusals(self, brain: Vendor, thread: ThreadId) -> list["Refusal"]:
        """The calls of ``brain`` in ``thread`` that were refused since the last time this was
        asked; empties the list. A CLI that ends its turn after a refusal (agy does) is sent a
        follow-up built from them (T-079)."""
        return self._refused.pop((brain, thread), [])

    async def _ask(
        self, actor: BrainActor, request: ToolRequest, *, cli_asked: bool
    ) -> PermissionAnswer:
        answer = await self._decide(actor, request, cli_asked=cli_asked)
        thread = actor_thread(self.commands.kernel.state, actor)
        if not answer.allow and thread is not None and answer.message != STOPPED_MESSAGE:
            reason = _REFUSAL_REASONS.get(answer.message, "规则禁止")
            self._refused.setdefault((actor.vendor, thread), []).append(
                Refusal(request.summary(), reason)
            )
        return answer

    async def _decide(
        self, actor: BrainActor, request: ToolRequest, *, cli_asked: bool
    ) -> PermissionAnswer:
        state = self.commands.kernel.state
        thread = actor_thread(state, actor)
        if thread is None:
            return PermissionAnswer.no(
                "Orchestra 不认识这个会话, 无法向用户确认。不要重试这一步, 继续做其他工作。",
            )
        judgement = await self._judge(request)
        if judgement.verdict is Verdict.DENY:
            return PermissionAnswer.no(
                f"Orchestra 拒绝这一步: {judgement.reason}。这是固定规则, 不要换别的办法重做。",
            )
        if judgement.verdict is Verdict.ALLOW and (judgement.refined or not cli_asked):
            return PermissionAnswer.yes()
        reason = judgement.reason if judgement.verdict is Verdict.ASK else "CLI 要求确认"
        if await self._spend_allowance(actor, thread, request):
            return PermissionAnswer.yes()
        return await self._put_to_user(actor, thread, request, reason)

    async def _spend_allowance(
        self, actor: BrainActor, thread: ThreadId, request: ToolRequest
    ) -> bool:
        """Use the one repeat of a call the user allowed before (T-080): the same brain, the
        same thread, the same tool and the same command text (ends trimmed), within the time."""
        now = self.commands.kernel.clock.now()
        summary = request.summary().strip()
        for approval, found in self.commands.kernel.state.approvals.items():
            card = found.tool_permission
            if (
                card is not None
                and found.status is ApprovalStatus.APPROVED
                and found.reuse_until is not None
                and not found.reused
                and now < found.reuse_until
                and card.brain is actor.vendor
                and card.thread == thread
                and card.tool == request.tool
                and card.summary.strip() == summary
            ):
                await self.commands.spend_tool_permission_reuse(approval)
                return True
        return False

    async def _judge(self, request: ToolRequest) -> Judgement:
        branch = None
        if request.kind is ToolKind.EXECUTE and self.branch_of is not None:
            try:
                branch = await self.branch_of()
            except Exception:
                log.debug("could not read the checked-out branch", exc_info=True)
        return judge(request, self.policy, branch=branch)

    async def _put_to_user(
        self, actor: BrainActor, thread: ThreadId, request: ToolRequest, reason: str
    ) -> PermissionAnswer:
        card = ToolPermissionRequest(
            brain=actor.vendor,
            thread=thread or DEFAULT_THREAD_ID,
            tool=request.tool,
            summary=request.summary(),
            reason=reason,
        )
        _event, approval = await self.commands.request_tool_permission(
            card, question_for(card), actor=actor
        )
        state = self.commands.kernel.state
        if not user_present(state):
            await self.commands.defer_tool_permission(approval, "away")
            return PermissionAnswer.no(AWAY_MESSAGE)
        waiting = _Waiting(actor.vendor, card.thread, asyncio.get_running_loop().create_future())
        self._waiting[approval] = waiting
        try:
            known = self.commands.kernel.state.approvals[approval]
            if known.status is not ApprovalStatus.PENDING:  # answered before the wait began
                waiting.future.set_result(known.status is ApprovalStatus.APPROVED)
            async with asyncio.timeout(self.config.wait_minutes * 60.0):
                answer = await waiting.future
        except TimeoutError:
            return await self._unanswered(approval, "timeout", TIMEOUT_MESSAGE)
        finally:
            self._waiting.pop(approval, None)
        if answer is None:
            return await self._unanswered(approval, "stopped", STOPPED_MESSAGE)
        return PermissionAnswer.yes() if answer else PermissionAnswer.no(REFUSED_MESSAGE)

    async def _unanswered(
        self, approval: ApprovalId, reason: ToolPermissionDeferredReason, message: str
    ) -> PermissionAnswer:
        state = self.commands.kernel.state
        found = state.approvals.get(approval)
        if found is not None and found.status is ApprovalStatus.PENDING:
            await self.commands.defer_tool_permission(approval, reason)
        elif found is not None and reason == "timeout":
            # The user answered in the last instant: honour it.
            return (
                PermissionAnswer.yes()
                if found.status is ApprovalStatus.APPROVED
                else PermissionAnswer.no(REFUSED_MESSAGE)
            )
        return PermissionAnswer.no(message)


def claude_decision(
    answer: PermissionAnswer, tool_input: Mapping[str, object]
) -> dict[str, object]:
    """The JSON a Claude Code permission-prompt tool returns."""
    if answer.allow:
        return {"behavior": "allow", "updatedInput": dict(tool_input)}
    return {"behavior": "deny", "message": answer.message or REFUSED_MESSAGE}
