"""Reducer-backed in-memory ports and local test inputs for T-006."""

import asyncio
from collections.abc import Callable
from pathlib import Path

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import LoadedConfigs, ensure_default_configs, load_configs
from orchestra.kernel.ids import encode_ulid
from orchestra.kernel.ports import EventListener
from orchestra.kernel.reducers import KernelState, check, initial_state, reduce
from orchestra.schemas.checks import CheckSpec
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventDraft, KernelActor
from orchestra.schemas.payloads import Payload, typed_draft
from orchestra.schemas.spec import TaskSpec

from support import task_spec


class MemoryKernel:
    """Match the live ports: validate, commit, reduce, then deliver in log order."""

    def __init__(self, clock: ManualClock) -> None:
        self.clock = clock
        self.state = initial_state()
        self.events: list[Event] = []
        self.states: dict[str, KernelState] = {}
        self._listeners: list[EventListener] = []
        self._changed = asyncio.Condition()

    def subscribe(self, listener: EventListener) -> None:
        self._listeners.append(listener)

    async def emit(self, draft: EventDraft) -> Event:
        async with self._changed:
            proposed = check(self.state, draft)
            seq = self.state.seq + 1
            event = Event.commit(draft, seq=seq, id=encode_ulid(seq), ts=self.clock.now())
            self.state = reduce(self.state, event)
            assert self.state == proposed
            self.events.append(event)
            self.states[event.id] = self.state
            for listener in self._listeners:
                await listener(event, self.state)
            self._changed.notify_all()
            return event

    async def write(self, payload: Payload, *, branch: str | None = None) -> Event:
        return await self.emit(
            typed_draft(payload, actor=KernelActor(), mission="M-0001", branch=branch)
        )

    async def until(self, predicate: Callable[[KernelState], bool]) -> None:
        async with self._changed:
            await asyncio.wait_for(self._changed.wait_for(lambda: predicate(self.state)), 20)


def load_policy(root: Path) -> LoadedConfigs:
    ensure_default_configs(root)
    return load_configs(root)


def runnable(
    task: str,
    *,
    upstream: tuple[str, ...] = (),
    command: str = "exit 0",
    pin_vendor: Vendor | None = None,
) -> TaskSpec:
    spec = task_spec(task, upstream=upstream).model_copy(
        update={"checks": (CheckSpec(name="shell", cmd=command, timeout_s=10),)}
    )
    if pin_vendor is None:
        return spec
    return spec.model_copy(
        update={"routing": spec.routing.model_copy(update={"pin_vendor": pin_vendor})}
    )
