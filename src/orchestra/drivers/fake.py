"""A scripted driver that never launches vendor processes or reads a clock."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import JsonValue

from orchestra.drivers.base import (
    Capabilities,
    DriverEvent,
    ErrorEvent,
    ExecutionError,
    Progress,
    QuotaReading,
    QuotaUpdated,
    RateLimitError,
    Session,
    SessionSpec,
    SessionStarted,
    TokenUsage,
    ToolStep,
    Turn,
    TurnCompleted,
    TurnInput,
    TurnStarted,
)
from orchestra.drivers.caps import capabilities_for
from orchestra.drivers.delegate import DelegateObservation
from orchestra.drivers.member import MemberApproval, ask_or_refuse
from orchestra.drivers.process import RawLineCallback
from orchestra.schemas.common import TaskId, Vendor
from orchestra.schemas.console import ApprovalPrompt
from orchestra.schemas.personal import DeniedAction
from orchestra.schemas.report import Confidence, SelfCheck, WorkerReport

DEFAULT_ATTEMPT = (
    "# Attempt\n\n## What was tried\nFake delivery.\n\n## Result\nDelivered.\n\n"
    "## Why it failed\nNothing failed.\n\n## Next steps\nNone.\n"
)


@dataclass(frozen=True, slots=True)
class Delivery:
    files: Mapping[str, str]
    report: Mapping[str, JsonValue]
    attempt: str | None = DEFAULT_ATTEMPT
    """Contents of ``attempt.md``; ``None`` leaves the file out."""


@dataclass(frozen=True, slots=True)
class ReviewDelivery(Delivery):
    """What a reviewer leaves: the usual files, plus ``review.json`` with the given contents."""

    review: Mapping[str, JsonValue] = field(default_factory=dict[str, JsonValue])


@dataclass(frozen=True, slots=True)
class Reply:
    text: str
    usage: TokenUsage = field(default_factory=TokenUsage)
    steps: tuple[str | ToolAction, ...] = ()
    delivery: Delivery | None = None
    quota: QuotaReading | None = None
    denied: tuple[DeniedAction, ...] = ()
    """What a delegate was refused during the turn (T-093), as the real drivers observe it."""
    model: str | None = None
    """The model the vendor reports it ran; ``None``: not reported."""
    files: Mapping[str, str] = field(default_factory=dict[str, str])
    """Files written relative to the session's working directory before the turn ends."""


@dataclass(frozen=True, slots=True)
class ToolAction:
    name: str
    summary: str


@dataclass(frozen=True, slots=True)
class Hang:
    """Leave the turn active without producing further events (after ``steps`` and ``files``,
    if given); :meth:`FakeDriver.complete` ends it later."""

    steps: tuple[str | ToolAction, ...] = ()
    files: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True, slots=True)
class BadModel:
    """The vendor refuses the session's model: the turn fails and the refusal is observed."""

    raw: JsonValue = "The model is not available."


@dataclass(frozen=True, slots=True)
class Crash:
    raw: JsonValue = "Fake process exited unexpectedly."
    attempt: str | None = None
    """Contents of ``attempt.md`` the worker left behind before it died; ``None``: none."""
    steps: tuple[str | ToolAction, ...] = ()
    """What the turn produced before the process died (T-094)."""
    denied: tuple[DeniedAction, ...] = ()


@dataclass(frozen=True, slots=True)
class Lost:
    """The turn's stream ends with no end of turn and no error: nothing says what happened
    (T-094); ``steps`` come first."""

    steps: tuple[str | ToolAction, ...] = ()


@dataclass(frozen=True, slots=True)
class SendFailure:
    """``send`` raises before anything reached the process (console: ``send_failed``)."""

    message: str = "Fake process refused the input."


@dataclass(frozen=True, slots=True)
class NeedsApproval:
    """The turn asks the member's approval callback (console member mode, T-127) after
    ``steps``; it then ends with ``allowed`` or ``refused`` depending on the answer. Without a
    callback attached for the session's task, the answer is the refusal."""

    prompt: ApprovalPrompt
    allowed: Reply
    refused: Reply
    steps: tuple[str | ToolAction, ...] = ()


type ScriptStep = (
    Reply
    | ExecutionError
    | RateLimitError
    | Hang
    | Crash
    | BadModel
    | Lost
    | SendFailure
    | NeedsApproval
)


@dataclass(frozen=True, slots=True)
class DriverCall:
    method: str
    session: str | None = None
    turn: Turn | None = None
    input: TurnInput | None = None
    spec: SessionSpec | None = None


@dataclass(slots=True)
class _State:
    spec: SessionSpec
    queue: asyncio.Queue[DriverEvent | None] = field(
        default_factory=asyncio.Queue[DriverEvent | None]
    )
    turn_count: int = 0
    active: Turn | None = None
    closed: bool = False
    observed: DelegateObservation = field(default_factory=DelegateObservation)


def _write_files(worktree: Path, files: Mapping[str, str]) -> None:
    root = worktree.resolve(strict=True)
    for name, content in files.items():
        path = (root / name).resolve()
        if not path.is_relative_to(root) or path == root:
            raise ValueError(f"Unsafe fake file path {name!r}. Use a path inside the directory.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")


def _deliver(worktree: Path, delivery: Delivery) -> None:
    root = worktree.resolve(strict=True)
    targets: dict[Path, str] = {}
    for name, content in delivery.files.items():
        path = (root / name).resolve()
        if (
            not path.is_relative_to(root)
            or path == root
            or path.relative_to(root).parts[0].casefold() in {".git", ".orchestra-task"}
        ):
            raise ValueError(f"Unsafe fake delivery path {name!r}. Use a worktree file path.")
        targets[path] = content
    report = root / ".orchestra-task" / "report.json"
    if report.resolve() != report:
        raise ValueError("Fake report path uses a link. Supply an ordinary task directory.")
    targets[report] = json.dumps(dict(delivery.report), ensure_ascii=False, indent=2) + "\n"
    if delivery.attempt is not None:
        targets[root / ".orchestra-task" / "attempt.md"] = delivery.attempt
    if isinstance(delivery, ReviewDelivery):
        targets[root / ".orchestra-task" / "review.json"] = (
            json.dumps(dict(delivery.review), ensure_ascii=False, indent=2) + "\n"
        )
    for path, content in targets.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")


def _leave_attempt(worktree: Path, text: str) -> None:
    path = worktree.resolve(strict=True) / ".orchestra-task" / "attempt.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def demo_reply(spec: SessionSpec) -> Reply:
    """Deliver a valid, report-only turn for any task in the local demo.

    A review task (its contract asks for ``review.json``) approves.
    """
    if "review.json" in spec.instructions:
        approval: dict[str, JsonValue] = {"verdict": "approve", "findings": []}
        delivery = ReviewDelivery({}, {}, attempt=None, review=approval)
        return Reply("Fake review approved.", delivery=delivery)
    summary = f"Fake driver completed {spec.task}."
    report = WorkerReport(
        task=spec.task,
        summary=summary,
        self_check=SelfCheck(passed=True),
        confidence=Confidence.HIGH,
    )
    return Reply(summary, delivery=Delivery({}, report.model_dump(mode="json")))


class FakeDriver:
    """Consume a scripted outcome for each send and record every driver call."""

    def __init__(
        self,
        script: Iterable[ScriptStep],
        *,
        vendor: Vendor = Vendor.CODEX,
        quota: QuotaReading | None = None,
        default: Callable[[SessionSpec], ScriptStep] | None = None,
        quota_source: Callable[[], QuotaReading] | None = None,
        steer_results: Iterable[bool | Exception] = (),
        ignore_interrupt: bool = False,
    ) -> None:
        self.vendor = vendor
        self.caps: Capabilities = capabilities_for(vendor)
        self.calls: list[DriverCall] = []
        self._script = deque(script)
        self._default = default
        self._quota = quota or QuotaReading()
        self._quota_source = quota_source
        self._sessions: dict[str, _State] = {}
        self._raw_sinks: dict[TaskId, RawLineCallback] = {}
        self._next_session = 0
        self._lock = asyncio.Lock()
        self._steer_results: deque[bool | Exception] = deque(steer_results)
        self._ignore_interrupt = ignore_interrupt
        """Member mode: ``interrupt`` is recorded but the turn never ends (a stop with no
        answer, like Codex's ``interrupted`` today)."""
        self._approvals: dict[str, MemberApproval] = {}
        self._background: set[asyncio.Task[None]] = set()
        self.answers: list[str] = []
        """Option ids the approval callbacks answered, in order."""

    def attach_approval(self, task: str, callback: MemberApproval) -> None:
        """Register the member-mode approval callback of the sessions of ``task``."""
        self._approvals[task] = callback

    def attach_raw_sink(self, task: TaskId, sink: RawLineCallback) -> None:
        """Register a non-blocking callback receiving ``(stream, line)`` for ``task``."""
        self._raw_sinks[task] = sink

    def detach_raw_sink(self, task: TaskId) -> None:
        """Unregister the raw output callback for ``task``."""
        self._raw_sinks.pop(task, None)

    def _push(self, state: _State, event: DriverEvent) -> None:
        state.queue.put_nowait(event)
        sink = self._raw_sinks.get(state.spec.task)
        if sink is not None:
            sink("stdout", event.model_dump_json())

    def _state(self, session: Session) -> _State:
        state = self._sessions.get(session.id)
        if state is None:
            raise ValueError(f"Unknown fake session {session.id}. Open or resume it first.")
        return state

    def _activate(self, session: Session, spec: SessionSpec) -> Session:
        prior = self._sessions.get(session.id)
        if prior is not None and not prior.closed:
            raise ValueError(
                f"Fake session {session.id} is already open. Close it before resuming."
            )
        state = _State(spec, turn_count=prior.turn_count if prior else 0)
        self._sessions[session.id] = state
        self._push(state, SessionStarted(session=session))
        return session

    async def open(self, spec: SessionSpec) -> Session:
        self.calls.append(DriverCall("open", spec=spec))
        while True:
            self._next_session += 1
            session = Session(id=f"fake-{self._next_session}")
            if session.id not in self._sessions:
                return self._activate(session, spec)

    async def resume(self, session_id: str, spec: SessionSpec) -> Session:
        self.calls.append(DriverCall("resume", session_id, spec=spec))
        return self._activate(Session(id=session_id), spec)

    async def send(self, s: Session, inp: TurnInput) -> Turn:  # noqa: PLR0912 - one branch per step
        self.calls.append(DriverCall("send", s.id, input=inp))
        async with self._lock:
            state = self._state(s)
            if state.closed or state.active is not None:
                raise ValueError(
                    f"Fake session {s.id} is busy or closed. Finish or resume it first."
                )
            if self._script:
                step = self._script.popleft()
            elif self._default is not None:
                step = self._default(state.spec)
            else:
                raise ValueError("Fake script is exhausted. Add a step for this turn.")
            if isinstance(step, SendFailure):
                raise OSError(step.message)
            state.turn_count += 1
            turn = Turn(id=f"{s.id}/{state.turn_count}")
            self._push(state, TurnStarted(turn=turn))
            if isinstance(step, Hang):
                self._produce(state, turn, step.steps)
                if step.files:
                    await asyncio.to_thread(_write_files, state.spec.worktree, step.files)
                state.active = turn
            elif isinstance(step, Lost):
                self._produce(state, turn, step.steps)
                self._finish(state)
            elif isinstance(step, Reply):
                await self._reply(state, turn, step)
            elif isinstance(step, NeedsApproval):
                self._produce(state, turn, step.steps)
                state.active = turn
                job = asyncio.create_task(self._approve(state, turn, step))
                self._background.add(job)
                job.add_done_callback(self._background.discard)
            elif isinstance(step, BadModel):
                state.observed = state.observed.model_copy(update={"model_not_found": True})
                error = ExecutionError(category="fatal", raw=step.raw)
                self._push(state, ErrorEvent(turn=turn, error=error))
            elif isinstance(step, Crash):
                self._produce(state, turn, step.steps)
                if step.attempt is not None:
                    await asyncio.to_thread(_leave_attempt, state.spec.worktree, step.attempt)
                state.observed = state.observed.model_copy(
                    update={
                        "process_ended": True,
                        "denied": (*state.observed.denied, *step.denied),
                    }
                )
                error = ExecutionError(category="fatal", raw=step.raw)
                self._push(state, ErrorEvent(turn=turn, error=error))
                self._finish(state)
            else:
                self._push(state, ErrorEvent(turn=turn, error=step))
            return turn

    def _produce(self, state: _State, turn: Turn, steps: Iterable[str | ToolAction]) -> None:
        for step in steps:
            if isinstance(step, str):
                self._push(state, Progress(turn=turn, text=step))
            else:
                self._push(state, ToolStep(turn=turn, name=step.name, summary=step.summary))

    async def _reply(self, state: _State, turn: Turn, reply: Reply) -> None:
        self._produce(state, turn, reply.steps)
        if reply.delivery is not None:
            await asyncio.to_thread(_deliver, state.spec.worktree, reply.delivery)
        if reply.files:
            await asyncio.to_thread(_write_files, state.spec.worktree, reply.files)
        if reply.denied or reply.model is not None:
            state.observed = state.observed.model_copy(
                update={
                    "denied": (*state.observed.denied, *reply.denied),
                    "model": reply.model or state.observed.model,
                }
            )
        if reply.quota is not None:
            self._quota = reply.quota
            self._push(state, QuotaUpdated(reading=reply.quota))
        self._push(state, TurnCompleted(turn=turn, text=reply.text, usage=reply.usage))

    async def _approve(self, state: _State, turn: Turn, step: NeedsApproval) -> None:
        callback = self._approvals.get(str(state.spec.task))
        if callback is None:
            answer = step.prompt.refusal
        else:
            answer = await ask_or_refuse(callback, step.prompt)
        self.answers.append(answer)
        allowed = any(o.id == answer and o.allow for o in step.prompt.options)
        if state.active == turn and not state.closed:
            state.active = None
            await self._reply(state, turn, step.allowed if allowed else step.refused)

    def push_progress(self, text: str) -> None:
        """Send a progress event on every turn a ``Hang`` left active, like a worker still busy."""
        for state in self._sessions.values():
            if state.active is not None:
                state.queue.put_nowait(Progress(turn=state.active, text=text))

    async def complete(self, reply: Reply) -> int:
        """End every turn a ``Hang`` left active with ``reply`` (a long task finishing); returns
        how many were ended."""
        ended = 0
        for state in self._sessions.values():
            turn = state.active
            if turn is not None and not state.closed:
                state.active = None
                await self._reply(state, turn, reply)
                ended += 1
        return ended

    async def steer(self, s: Session, t: Turn, inp: TurnInput) -> bool:
        self.calls.append(DriverCall("steer", s.id, t, inp))
        state = self._state(s)
        if self._steer_results:
            result = self._steer_results.popleft()
            if isinstance(result, Exception):
                raise result
            return result
        return self.caps.steer and state.active == t

    async def interrupt(self, s: Session, t: Turn) -> None:
        self.calls.append(DriverCall("interrupt", s.id, t))
        state = self._state(s)
        if state.active == t and not self._ignore_interrupt:
            self._finish(state)

    @staticmethod
    def _finish(state: _State) -> None:
        if not state.closed:
            state.active = None
            state.closed = True
            state.queue.put_nowait(None)

    async def close(self, s: Session) -> None:
        self.calls.append(DriverCall("close", s.id))
        async with self._lock:
            self._finish(self._state(s))

    async def observe(self, s: Session, *, final: bool) -> DelegateObservation:
        """What the scripted replies said a delegate was refused and ran (T-093)."""
        self.calls.append(DriverCall("observe", s.id))
        return self._state(s).observed

    async def read_quota(self) -> QuotaReading:
        self.calls.append(DriverCall("read_quota"))
        if self._quota_source is not None:
            return self._quota_source()  # a scripted reading, or an exception for a failed read
        return self._quota

    def events(self, s: Session) -> AsyncIterator[DriverEvent]:
        self.calls.append(DriverCall("events", s.id))
        return self._events(self._state(s))

    @staticmethod
    async def _events(state: _State) -> AsyncIterator[DriverEvent]:
        while True:
            event = await state.queue.get()
            if event is None:
                state.queue.put_nowait(None)
                return
            yield event
