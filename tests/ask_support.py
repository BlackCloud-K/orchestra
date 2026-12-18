"""Helpers for the personal request service tests (T-093, T-094): a kernel plus an
:class:`AskService` on fake drivers, and readers of what the log holds."""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from orchestra.drivers.base import Driver
from orchestra.drivers.delegate_env import delegate_env
from orchestra.drivers.fake import FakeDriver, ScriptStep
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import load_configs
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.personal_asks import AskPrivateRequest, write_request
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConcurrencyConfig
from orchestra.schemas.events import EventType, KernelActor, UserActor
from orchestra.schemas.payloads import (
    AcceptedAsk,
    AskAccepted,
    AskDelivered,
    AskFinished,
    AskProgress,
    AskStarted,
    typed_draft,
)
from orchestra.schemas.personal import (
    TERMINAL_ASK_STATUSES,
    AskClaimResponse,
    AskRequest,
    AskSource,
    AskStatus,
    ModelReport,
)

from support import poll_until, write_default_configs

CONC = ConcurrencyConfig(codex=2, claude=2, agy=2, total=4)
CLI = AskSource(entry="cli")
NOW = datetime(2026, 1, 1, tzinfo=UTC)
VENDORS = (Vendor.CODEX, Vendor.CLAUDE, Vendor.AGY)


def fake(vendor: Vendor, *steps: ScriptStep) -> FakeDriver:
    return FakeDriver(steps, vendor=vendor)


@contextlib.asynccontextmanager
async def service(
    tmp_path: Path,
    drivers: Mapping[Vendor, Driver],
    *,
    concurrency: ConcurrencyConfig = CONC,
    run: bool = True,
    **kwargs: Any,
) -> AsyncGenerator[tuple[AskService, Kernel]]:
    """A kernel under ``tmp_path / "state"`` and its request service, recovered and (unless
    ``run`` is false) scheduling; the scheduler is stopped on exit."""
    clock = kwargs.pop("clock", ManualClock(NOW))
    kwargs.setdefault("cancel_grace", 2.0)
    state = tmp_path / "state"
    async with Kernel.open(state, clock=clock) as kernel:
        svc = AskService(
            kernel,
            drivers,
            state_dir=state,
            clock=clock,
            concurrency=concurrency,
            env=delegate_env({"PATH": "x"}),
            default_cwd=tmp_path,
            **kwargs,
        )
        kernel.subscribe(svc.on_event)
        await svc.recover()
        runner = asyncio.create_task(svc.run()) if run else None
        try:
            yield svc, kernel
        finally:
            if runner is not None:
                runner.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await runner


def ask(target: str = "codex", prompt: str = "hello", **kwargs: Any) -> AskRequest:
    return AskRequest.model_validate({"target": target, "prompt": prompt, **kwargs})


def event_text(kernel: Kernel) -> str:
    """Every committed event as JSON, with doubled backslashes undone (to find paths)."""
    return "\n".join(e.model_dump_json() for e in kernel.events()).replace("\\\\", "\\")


def count_events(kernel: Kernel, kind: EventType, ask_id: str) -> int:
    return sum(1 for e in kernel.events() if e.type is kind and e.payload.get("id") == ask_id)


def finished_count(kernel: Kernel, ask_id: str) -> int:
    return count_events(kernel, EventType.ASK_FINISHED, ask_id)


def opens(driver: FakeDriver) -> int:
    return [c.method for c in driver.calls].count("open")


async def seed_running(
    kernel: Kernel, vendor: Vendor, *, pid: int | None = None, token: int | None = None
) -> str:
    """Write the events of ``Q-001`` accepted and started on ``vendor`` (a service that
    crashed while it ran); with ``pid``, also the process it reported."""
    accepted = AskAccepted(
        request_key="k",
        source=CLI,
        input_hash="0" * 64,
        items=(AcceptedAsk(id="Q-001", target=vendor),),
        at=NOW,
    )
    await kernel.emit(typed_draft(accepted, actor=UserActor(entry="cli")))
    await kernel.emit(typed_draft(AskStarted(id="Q-001", at=NOW), actor=KernelActor()))
    if pid is not None:
        progress = AskProgress(id="Q-001", session="s", pid=pid, pid_token=token)
        await kernel.emit(typed_draft(progress, actor=KernelActor()))
    return "Q-001"


def mcp(session: str | None, vendor: Vendor = Vendor.CLAUDE) -> AskSource:
    """The source of a request through the MCP proxy of ``vendor``'s harness."""
    return AskSource(entry="mcp", vendor=vendor, session=session)


async def seed_finished(
    state_dir: Path,
    *,
    ask_id: str = "Q-001",
    vendor: Vendor = Vendor.CODEX,
    session: str | None = "s-1",
    cwd: Path,
    status: AskStatus = AskStatus.SUCCEEDED,
    source: AskSource = CLI,
    model: ModelReport | None = None,
    effort: str | None = None,
) -> str:
    """Write, before any service runs on ``state_dir``, the events of a request that ran in
    ``session`` of ``vendor`` and ended as ``status``, with its private message, so a
    continuation can be tried on it (T-106)."""
    write_request(state_dir, ask_id, AskPrivateRequest(prompt="earlier", cwd=str(cwd)))
    item = AcceptedAsk(id=ask_id, target=vendor, model=model or ModelReport(), effort=effort)
    accepted = AskAccepted(
        request_key=f"seed-{ask_id}",
        source=source,
        input_hash="0" * 64,
        items=(item,),
        at=NOW,
    )
    async with Kernel.open(state_dir, clock=ManualClock(NOW)) as kernel:
        await kernel.emit(typed_draft(accepted, actor=UserActor(entry=source.entry)))
        await kernel.emit(typed_draft(AskStarted(id=ask_id, at=NOW), actor=KernelActor()))
        if session is not None:
            progress = AskProgress(id=ask_id, session=session)
            await kernel.emit(typed_draft(progress, actor=KernelActor()))
        finished = AskFinished(id=ask_id, status=status, at=NOW)
        await kernel.emit(typed_draft(finished, actor=KernelActor()))
    return ask_id


# ---------------------------------------------------------------------------- served, T-121

ASK_TOKEN = "c" * 32
ASK_BASE = "http://127.0.0.1:8767"
ASK_NOW = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
CLI_HEADERS = {"X-Orchestra-Entry": "cli"}


def mcp_headers(session: str | None = "s-1", vendor: str = "codex") -> dict[str, str]:
    """The identity headers the MCP proxy of ``vendor``'s harness sends for ``session``."""
    headers = {"X-Orchestra-Entry": "mcp", "X-Orchestra-Vendor": vendor}
    if session is not None:
        headers["X-Orchestra-Session"] = session
    return headers


@dataclass
class ServedAsks:
    """The personal request routes of a kernel on fake drivers, through an ASGI client."""

    client: httpx.AsyncClient
    kernel: Kernel
    work: Path

    async def ask(
        self,
        headers: Mapping[str, str],
        wait: float = 0,
        prompt: str = "do it",
        target: str = "claude",
    ) -> list[str]:
        body: dict[str, object] = {"target": target, "prompt": prompt, "wait_seconds": wait}
        if headers.get("X-Orchestra-Entry") == "mcp":
            body["host_cwd"] = str(self.work)
        resp = await self.client.post("/api/v1/asks", json=body, headers=dict(headers))
        assert resp.status_code == 200, resp.text
        return [item["id"] for item in resp.json()["items"]]

    async def get(self, ids: list[str], headers: Mapping[str, str]) -> httpx.Response:
        body = {"ids": ids, "until": "all", "wait_seconds": 5}
        return await self.client.post("/api/v1/asks:get", json=body, headers=dict(headers))

    async def claim(self, phase: str, headers: Mapping[str, str]) -> AskClaimResponse:
        resp = await self.client.post(
            "/api/v1/asks:claim", json={"phase": phase}, headers=dict(headers)
        )
        assert resp.status_code == 200, resp.text
        return AskClaimResponse.model_validate_json(resp.content)

    async def finished(self, ids: list[str]) -> None:
        await poll_until(
            lambda: all(self.kernel.state.asks[i].status in TERMINAL_ASK_STATUSES for i in ids),
            limit=10,
        )

    def deliveries(self) -> list[tuple[str, tuple[str, ...]]]:
        """Every ``ask.delivered`` so far: its level and ids."""
        found: list[tuple[str, tuple[str, ...]]] = []
        for event in self.kernel.events():
            if event.type is EventType.ASK_DELIVERED:
                payload = AskDelivered.model_validate(event.payload)
                found.append((payload.level, payload.ids))
        return found


@contextlib.asynccontextmanager
async def served_asks(
    tmp_path: Path, drivers: Mapping[Vendor, Driver]
) -> AsyncGenerator[ServedAsks]:
    """A personal kernel under ``tmp_path / "state"`` with its request routes; entering again
    on the same ``tmp_path`` restarts it on the same log."""
    write_default_configs(tmp_path / "cfg")
    configs = load_configs(tmp_path / "cfg")
    clock = ManualClock(ASK_NOW)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    async with Kernel.open(tmp_path / "state", clock=clock) as kernel:
        asks = AskService(
            kernel,
            drivers,
            state_dir=tmp_path / "state",
            clock=clock,
            concurrency=ConcurrencyConfig(codex=8, claude=8, agy=8, total=16),
            env={"ORCHESTRA_DELEGATED": "1"},
            default_cwd=work,
            cancel_grace=2.0,
        )
        kernel.subscribe(asks.on_event)
        await asks.recover()
        runner = asyncio.create_task(asks.run())
        app = create_app(kernel, ASK_TOKEN, 8767, configs=configs, personal=True, asks=asks)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        auth = {"Authorization": f"Bearer {ASK_TOKEN}"}
        try:
            async with httpx.AsyncClient(
                transport=transport, base_url=ASK_BASE, headers=auth
            ) as client:
                yield ServedAsks(client, kernel, work)
        finally:
            runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner
