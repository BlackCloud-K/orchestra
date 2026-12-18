"""Helpers for the chat brain host tests: a driver the test finishes by hand, and a rig that
wires a kernel, the chat and a :class:`BrainHost` over scripted drivers (importable because
pytest puts tests/ on sys.path)."""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from orchestra.drivers.base import (
    Capabilities,
    Driver,
    DriverEvent,
    ErrorEvent,
    ExecutionError,
    Progress,
    QuotaReading,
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
from orchestra.drivers.fake import DriverCall, FakeDriver, Reply, ScriptStep
from orchestra.kernel.brains import BrainHost
from orchestra.kernel.chat import ChatCommands
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.commands import Commands
from orchestra.kernel.config import ensure_default_configs, load_configs
from orchestra.kernel.core import Kernel
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.tool_permissions import PermissionBroker
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.payloads import ChatMember, ChatMessage

CLAUDE, GEMINI = ChatMember.CLAUDE, ChatMember.GEMINI


class ControlledDriver:
    """A driver whose turns stay open until the test completes (or fails) them.

    It records every call like the fake driver does, so a test can see what was sent, steered,
    resumed or closed.
    """

    def __init__(
        self,
        vendor: Vendor,
        *,
        prefix: str = "ctl",
        fail_open: Exception | None = None,
        fail_resume: Exception | None = None,
        announce: bool = True,
        resume_error_on: str | None = None,
    ) -> None:
        self.vendor = vendor
        self.caps: Capabilities = capabilities_for(vendor)
        self.calls: list[DriverCall] = []
        self.steered: list[str] = []
        self.sent: list[TurnInput] = []
        self.fail_open = fail_open
        self.fail_resume = fail_resume
        self.announce = announce
        """``False``: a sent turn never reports that it started (the CLI took it and died)."""
        self.resume_error_on = resume_error_on
        """``"resumed"``: a turn on a resumed session fails with the typed resume failure, as the
        real Claude CLI does for an unusable session id; ``"all"``: every turn does."""
        self._resumed: set[str] = set()
        self._prefix = prefix
        self._count = 0
        self._turns = 0
        self._queues: dict[str, asyncio.Queue[DriverEvent | None]] = {}
        self._active: dict[str, Turn] = {}
        self._specs: dict[str, SessionSpec] = {}

    # -- the Driver protocol

    async def open(self, spec: SessionSpec) -> Session:
        self.calls.append(DriverCall("open", spec=spec))
        if self.fail_open is not None:
            raise self.fail_open
        self._count += 1
        return self._start(f"{self._prefix}-{self._count}", spec)

    async def resume(self, session_id: str, spec: SessionSpec) -> Session:
        self.calls.append(DriverCall("resume", session_id, spec=spec))
        if self.fail_resume is not None:
            raise self.fail_resume
        self._resumed.add(session_id)
        return self._start(session_id, spec)

    def _start(self, session_id: str, spec: SessionSpec) -> Session:
        self._queues[session_id] = asyncio.Queue()
        self._specs[session_id] = spec
        self._queues[session_id].put_nowait(SessionStarted(session=Session(id=session_id)))
        return Session(id=session_id)

    async def send(self, s: Session, inp: TurnInput) -> Turn:
        self.calls.append(DriverCall("send", s.id, input=inp))
        self.sent.append(inp)
        self._turns += 1
        turn = Turn(id=f"{s.id}/{self._turns}")
        self._active[s.id] = turn
        if self.announce:
            self._queues[s.id].put_nowait(TurnStarted(turn=turn))
        if self.resume_error_on == "all" or (
            self.resume_error_on == "resumed" and s.id in self._resumed
        ):
            self._active.pop(s.id, None)
            error = ExecutionError(category="fatal", raw="cannot resume", resume_failed=True)
            self._queues[s.id].put_nowait(ErrorEvent(turn=turn, error=error))
        return turn

    async def steer(self, s: Session, t: Turn, inp: TurnInput) -> bool:
        self.calls.append(DriverCall("steer", s.id, t, inp))
        if not self.caps.steer or self._active.get(s.id) != t:
            return False
        self.steered.append(inp.text)
        return True

    async def interrupt(self, s: Session, t: Turn) -> None:
        self.calls.append(DriverCall("interrupt", s.id, t))
        self._active.pop(s.id, None)

    async def close(self, s: Session) -> None:
        self.calls.append(DriverCall("close", s.id))
        self._active.pop(s.id, None)
        queue = self._queues.get(s.id)
        if queue is not None:
            queue.put_nowait(None)

    async def read_quota(self) -> QuotaReading:
        return QuotaReading()

    def events(self, s: Session) -> AsyncIterator[DriverEvent]:
        return self._events(self._queues[s.id])

    @staticmethod
    async def _events(queue: asyncio.Queue[DriverEvent | None]) -> AsyncIterator[DriverEvent]:
        while True:
            event = await queue.get()
            if event is None:
                queue.put_nowait(None)
                return
            yield event

    # -- what the test controls

    def active(self) -> Turn | None:
        """The turn that is open now (the newest), if any."""
        return next(iter(self._active.values()), None)

    def _session_of_active(self) -> str:
        return next(iter(self._active))

    def say(self, text: str) -> None:
        """The brain writes text in the open turn."""
        turn = self._active[self._session_of_active()]
        self._queues[self._session_of_active()].put_nowait(Progress(turn=turn, text=text))

    def tool(self, name: str, summary: str) -> None:
        turn = self._active[self._session_of_active()]
        self._queues[self._session_of_active()].put_nowait(
            ToolStep(turn=turn, name=name, summary=summary)
        )

    def complete(self, text: str, usage: TokenUsage | None = None) -> None:
        """The open turn ends with ``text`` as its answer (and ``usage`` as its token count)."""
        session = self._session_of_active()
        turn = self._active.pop(session)
        self._queues[session].put_nowait(
            TurnCompleted(turn=turn, text=text, usage=usage or TokenUsage())
        )

    def fail(self, raw: str = "boom") -> None:
        session = self._session_of_active()
        turn = self._active.pop(session)
        error = ExecutionError(category="fatal", raw=raw)
        self._queues[session].put_nowait(ErrorEvent(turn=turn, error=error))

    def leave_stale(self, session_id: str, event: DriverEvent) -> None:
        """Put an event on the session's queue outside any turn, as a real driver does when
        its CLI exits while idle."""
        self._queues[session_id].put_nowait(event)

    def methods(self) -> list[str]:
        return [call.method for call in self.calls]


def fake_brain(vendor: Vendor, *script: ScriptStep, default_text: str | None = None) -> FakeDriver:
    """A fake driver for one brain; ``default_text`` answers every turn the script lacks."""
    if default_text is None:
        return FakeDriver(script, vendor=vendor)

    def default(_spec: SessionSpec) -> ScriptStep:
        return Reply(default_text)

    return FakeDriver(script, vendor=vendor, default=default)


@dataclass
class BrainRig:
    """A kernel, its chat and a brain host over the given drivers."""

    kernel: Kernel
    chat: ChatCommands
    host: BrainHost
    config: GlobalConfig
    project: Path
    clock: ManualClock
    drivers: Mapping[ChatMember, Driver]
    events_seen: list[Event] = field(default_factory=list[Event])
    broker: PermissionBroker | None = None

    async def close(self) -> None:
        await self.host.stop()
        await self.kernel.close()

    def messages(self) -> list[tuple[Event, ChatMessage]]:
        found: list[tuple[Event, ChatMessage]] = []
        for event in self.kernel.events():
            if event.type is EventType.CHAT_MESSAGE:
                found.append((event, ChatMessage.model_validate(event.payload)))
        return found

    def texts(self, author: str | None = None, kind: str | None = None) -> list[str]:
        return [
            m.text
            for _, m in self.messages()
            if (author is None or m.author.value == author)
            and (kind is None or m.kind.value == kind)
        ]

    def types(self) -> list[EventType]:
        return [e.type for e in self.kernel.events()]


async def make_rig(
    project: Path,
    clock: ManualClock,
    drivers: Mapping[ChatMember, Driver],
    *,
    stall: float = 30.0,
    poll: float = 0.01,
    start: bool = True,
    models: ModelDirectory | None = None,
    permissions: Callable[[Commands, GlobalConfig], PermissionBroker] | None = None,
) -> BrainRig:
    """Open (or reopen) the kernel in ``project`` and host the brains over ``drivers``."""
    config_dir = project / "config"
    if not config_dir.exists():
        ensure_default_configs(config_dir)
    config = load_configs(config_dir).global_config
    # "All brains" means the brains this rig has a driver for.
    asked = tuple(m for m in config.chat.sequential_order if m in drivers)
    config = config.model_copy(
        update={"chat": config.chat.model_copy(update={"sequential_order": asked})}
    )
    kernel = Kernel.open(project, clock=clock)
    commands = Commands(kernel)
    chat = ChatCommands(commands, config.chat)
    broker = None if permissions is None else permissions(commands, config)
    if broker is not None:
        kernel.subscribe(broker.on_event)
    host = BrainHost(
        chat,
        config=config,
        project=project,
        drivers=drivers,
        stall_seconds=stall,
        poll_seconds=poll,
        models=models,
        permissions=broker,
    )
    rig = BrainRig(kernel, chat, host, config, project, clock, drivers, broker=broker)
    if start:
        await host.start()
    return rig
