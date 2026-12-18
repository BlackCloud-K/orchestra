"""Helpers for the Codex driver tests: a scripted fake app-server and event collection."""

import asyncio
import contextlib
import json
import sys
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestra.drivers.base import DriverEvent, Session
from orchestra.drivers.codex import CodexCommand, CodexDriver
from orchestra.kernel.clock import ManualClock
from process_support import force_kill, pid_alive, wait_until

FIXTURES = Path(__file__).parent / "replay" / "codex"
FAKE_SERVER = Path(__file__).parent / "codex_fake_server.py"
THREAD = "thread-0001"
TURN = "turn-0001"
WAIT = 20.0

Json = dict[str, Any]


def fixture(name: str) -> Json:
    data: Json = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return data


def note(method: str, **params: Any) -> Json:
    return {"method": method, "params": params}


def limits(primary_percent: int) -> Json:
    """An ``account/rateLimits/updated`` notification with the given 5 hour percentage."""
    notice: Json = fixture("normal_turn")["notifications"][8]
    snapshot: Json = notice["params"]["rateLimits"]
    snapshot["primary"]["usedPercent"] = primary_percent
    return notice


@dataclass
class FakeCodex:
    """A scenario file plus the log and pid files the fake server writes under ``tmp_path``."""

    tmp: Path
    rules: list[Json] = field(default_factory=list[Json])

    def __post_init__(self) -> None:
        self.log_path = self.tmp / "fake-log.jsonl"
        self.pids_path = self.tmp / "fake-pids.txt"
        self.scenario_path = self.tmp / "scenario.json"
        self.env_path = self.tmp / "fake-env.jsonl"

    def add(self, method: str, **rule: Any) -> None:
        self.rules.append({"method": method, **rule})

    def command(self) -> CodexCommand:
        scenario = {
            "log": str(self.log_path),
            "pids": str(self.pids_path),
            "env_log": str(self.env_path),
            "rules": self.rules,
        }
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
        return CodexCommand(argv=(sys.executable, str(FAKE_SERVER), str(self.scenario_path)))

    def received(self, instance: int | None = None) -> list[Json]:
        if not self.log_path.exists():
            return []
        rows = [json.loads(x) for x in self.log_path.read_text(encoding="utf-8").splitlines()]
        return [r["msg"] for r in rows if instance is None or r["instance"] == instance]

    def requests(self, method: str, instance: int | None = None) -> list[Json]:
        return [m for m in self.received(instance) if m.get("method") == method]

    def server_envs(self) -> list[dict[str, str]]:
        """The ``ORCHESTRA_*`` / ``SENTINEL_*`` variables of each app-server process started."""
        if not self.env_path.exists():
            return []
        rows = [json.loads(x) for x in self.env_path.read_text(encoding="utf-8").splitlines()]
        return [r["env"] for r in sorted(rows, key=lambda r: r["instance"])]

    def pids(self) -> list[int]:
        if not self.pids_path.exists():
            return []
        return [int(x) for x in self.pids_path.read_text(encoding="utf-8").split()]

    def standard(self, turn_notifications: list[Json] | None = None) -> None:
        """Rules for the usual start, resume, quota and turn requests."""
        data = fixture("normal_turn")
        self.add("thread/start", result=data["thread_start_result"])
        self.add("thread/resume", result=data["thread_start_result"])
        self.add("account/rateLimits/read", result=fixture("rate_limits_read")["result"])
        self.add(
            "turn/start",
            result=data["turn_start_result"],
            after=data["notifications"] if turn_notifications is None else turn_notifications,
        )


@contextlib.asynccontextmanager
async def running(fake: FakeCodex, **kwargs: Any) -> AsyncGenerator[CodexDriver]:
    """A driver on the fake server; always closed, and leftover fake processes are killed."""
    kwargs.setdefault("request_timeout", 10.0)
    kwargs.setdefault("startup_timeout", WAIT)
    driver = CodexDriver(command=fake.command(), clock=ManualClock(), **kwargs)
    try:
        yield driver
    finally:
        try:
            await asyncio.wait_for(driver.aclose(), WAIT)
        finally:
            for pid in fake.pids():
                force_kill(pid)


async def collect(
    driver: CodexDriver,
    session: Session,
    stop: Callable[[DriverEvent], bool],
    limit: float = WAIT,
) -> list[DriverEvent]:
    """Events from ``session`` up to and including the first one that satisfies ``stop``."""
    events: list[DriverEvent] = []
    async with asyncio.timeout(limit), contextlib.aclosing(driver.events(session)) as stream:
        async for event in stream:
            events.append(event)
            if stop(event):
                break
    return events


def all_dead(pids: list[int]) -> bool:
    return wait_until(lambda: not any(pid_alive(p) for p in pids))
