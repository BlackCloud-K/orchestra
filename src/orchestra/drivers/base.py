"""Vendor-neutral execution driver interface (architecture 3.10)."""

from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Annotated, Literal, Protocol

from pydantic import AwareDatetime, Field, JsonValue, NonNegativeInt

from orchestra.schemas.common import FrozenModel, TaskId, Vendor
from orchestra.schemas.console import MemberId
from orchestra.schemas.personal import AskId


class Capabilities(FrozenModel):
    steer: bool
    quota_command: str
    quota_precision: Literal["tenths", "integer", "noisy"]
    wakeable: bool | None
    user_message_hook: bool
    mcp_session_id: Literal["environment", "metadata"]
    reads_agents_md: bool
    skill_directories: tuple[str, ...]
    sandbox: Literal["workspace-write"] | None = None
    concurrency: Annotated[int, Field(gt=0)]
    direct_images: bool | None = None
    plugins: bool | None = None


class SessionSpec(FrozenModel):
    task: TaskId | AskId | MemberId
    """The work order, (T-093) the personal request, or (T-127) the console member the
    session works for."""
    worktree: Path
    model: str
    """The model id; empty (a personal request without a resolved model) lets the CLI use its
    own default: the driver then names no model."""
    effort: str | None = None
    instructions: str = ""
    network: bool = False
    extra_writable: tuple[Path, ...] = ()
    bare: bool = False
    """A bare session (T-046) has no tools and no MCP server, whatever the driver is set up
    with, and the driver's own system prompt where the CLI allows one. Used for one-shot
    questions (naming a conversation) that must neither cost a full agent prompt nor act."""
    env: Mapping[str, str] = Field(default_factory=dict[str, str], repr=False, exclude=True)
    """Variables of this session only (T-088): a work order's ``ORCHESTRA_TASK_TOKEN`` and
    ``ORCHESTRA_PROJECT``, a delegate's environment. Drivers pass them to every process they
    start for the session (first start, restart, resume) or, for a shared Codex app-server, in
    the thread's own config; the kernel's environment is never changed. Values may be secret:
    the field stays out of ``repr`` and of serialised dumps."""


class Session(FrozenModel):
    id: str


class TurnInput(FrozenModel):
    text: str
    images: tuple[Path, ...] = ()


class Turn(FrozenModel):
    id: str


class QuotaWindow(FrozenModel):
    name: str
    used_percent: Annotated[float, Field(ge=0, le=100)]
    resets_at: AwareDatetime | None = None


class QuotaReading(FrozenModel):
    windows: tuple[QuotaWindow, ...] = ()


class TokenUsage(FrozenModel):
    input_tokens: NonNegativeInt = 0
    cached_input_tokens: NonNegativeInt = 0
    output_tokens: NonNegativeInt = 0


class SessionStarted(FrozenModel):
    kind: Literal["session.started"] = "session.started"
    session: Session


class TurnStarted(FrozenModel):
    kind: Literal["turn.started"] = "turn.started"
    turn: Turn


class Progress(FrozenModel):
    kind: Literal["progress"] = "progress"
    turn: Turn
    text: str


class ToolStep(FrozenModel):
    kind: Literal["tool_step"] = "tool_step"
    turn: Turn
    name: str
    summary: str


class TurnCompleted(FrozenModel):
    kind: Literal["turn.completed"] = "turn.completed"
    turn: Turn
    text: str
    usage: TokenUsage


class RateLimitError(FrozenModel):
    category: Literal["rate_limit"] = "rate_limit"
    resets_at: AwareDatetime
    raw: JsonValue


class ExecutionError(FrozenModel):
    category: Literal["transient", "fatal"]
    raw: JsonValue
    resume_failed: bool = False
    """The CLI could not resume the session it was started on: the turn never really began
    (no output) and the stored session id is unusable. The caller may open a new session."""
    input_rejected: bool = False
    """The vendor explicitly refused the turn's input before taking it (e.g. agy answers
    ``session/prompt`` with an invalid-params RPC error): certainly not delivered. Set only on
    such positive evidence; console member mode reads it (``drivers.member.delivery_of``)."""


class ErrorEvent(FrozenModel):
    kind: Literal["error"] = "error"
    turn: Turn | None = None
    error: Annotated[RateLimitError | ExecutionError, Field(discriminator="category")]


class QuotaUpdated(FrozenModel):
    kind: Literal["quota.updated"] = "quota.updated"
    reading: QuotaReading


DriverEvent = Annotated[
    SessionStarted | TurnStarted | Progress | ToolStep | TurnCompleted | ErrorEvent | QuotaUpdated,
    Field(discriminator="kind"),
]


class Driver(Protocol):
    @property
    def vendor(self) -> Vendor: ...

    @property
    def caps(self) -> Capabilities: ...

    async def open(self, spec: SessionSpec) -> Session: ...
    async def resume(self, session_id: str, spec: SessionSpec) -> Session: ...
    async def send(self, s: Session, inp: TurnInput) -> Turn: ...
    async def steer(self, s: Session, t: Turn, inp: TurnInput) -> bool: ...
    async def interrupt(self, s: Session, t: Turn) -> None: ...
    async def close(self, s: Session) -> None: ...
    async def read_quota(self) -> QuotaReading: ...
    def events(self, s: Session) -> AsyncIterator[DriverEvent]: ...
