"""Helpers for the Claude driver tests: a scripted fake ``claude`` and event collection."""

import asyncio
import contextlib
import json
import sys
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestra.drivers.base import DriverEvent, Session, SessionSpec
from orchestra.drivers.claude import ClaudeCommand, ClaudeDriver
from orchestra.kernel.clock import ManualClock
from process_support import force_kill, pid_alive, wait_until

FIXTURES = Path(__file__).parent / "replay" / "claude"
FAKE_CLI = Path(__file__).parent / "claude_fake_cli.py"
SESSION = "00000000-0000-4000-8000-000000000001"
WAIT = 20.0

Json = dict[str, Any]


def _read_lines(path: Path) -> list[str]:
    """Lines of a file the fake processes append to; tolerates a momentary sharing error."""
    for _ in range(50):
        try:
            return path.read_text(encoding="utf-8").splitlines()
        except OSError:
            time.sleep(0.02)
    return []


def fixture(name: str) -> Json:
    data: Json = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    return data


def normal_turn_lines() -> list[Json]:
    """The messages of one complete turn, in wire order."""
    data = fixture("normal_turn")
    keys = ["init", "rate_limit_event", "thinking_tokens", "tool_use", "tool_result", "text"]
    return [data[k] for k in keys] + [data["result"]]


def make_spec(tmp_path: Path, **kwargs: object) -> SessionSpec:
    values: dict[str, object] = {"task": "T-0001", "worktree": tmp_path, "model": "haiku"}
    return SessionSpec.model_validate({**values, **kwargs})


@dataclass
class FakeClaude:
    """A scenario file plus the log and pid files the fake CLI writes under ``tmp_path``."""

    tmp: Path
    rules: list[Json] = field(default_factory=list[Json])

    def __post_init__(self) -> None:
        self.dir = self.tmp / "fake"
        self.dir.mkdir(exist_ok=True)
        self.scenario_path = self.tmp / "scenario.json"

    def add(self, on: str, **rule: Any) -> None:
        self.rules.append({"on": on, **rule})

    def command(self) -> ClaudeCommand:
        scenario = {"dir": str(self.dir), "rules": self.rules}
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
        return ClaudeCommand(argv=(sys.executable, str(FAKE_CLI), str(self.scenario_path)))

    def _rows(self) -> list[Json]:
        """Every logged row of every fake process, oldest first."""
        rows: list[Json] = []
        for path in self.dir.glob("log-*.jsonl"):
            for line in _read_lines(path):
                with contextlib.suppress(ValueError):  # a line still being written
                    rows.append(json.loads(line))
        return sorted(rows, key=lambda r: r["t"])

    def argvs(self, expect: int = 1) -> list[list[str]]:
        """The flags each fake process was started with (after the scenario path).

        Waits (bounded) until ``expect`` processes have logged their start.
        """
        wait_until(lambda: sum("argv" in r for r in self._rows()) >= expect)
        return [r["argv"] for r in self._rows() if "argv" in r]

    def envs(self, expect: int = 1) -> list[dict[str, str]]:
        """The ``ORCHESTRA_*`` / ``SENTINEL_*`` variables of each fake process, in start
        order; waits (bounded) until ``expect`` processes have logged their start."""
        self.argvs(expect)
        return [r["env"] for r in self._rows() if "argv" in r]

    def cwds(self) -> list[str]:
        self.argvs()
        return [r["cwd"] for r in self._rows() if "cwd" in r]

    def received(self, instance: int | None = None) -> list[Json]:
        rows = [r for r in self._rows() if "msg" in r]
        return [r["msg"] for r in rows if instance is None or r["instance"] == instance]

    def user_texts(self, expect: int = 0) -> list[str]:
        """Texts of the user messages received; waits (bounded) for ``expect`` of them."""

        def texts() -> list[str]:
            return [m["message"]["content"] for m in self.received() if m.get("type") == "user"]

        wait_until(lambda: len(texts()) >= expect)
        return texts()

    def controls(self, subtype: str) -> list[Json]:
        return [
            m
            for m in self.received()
            if m.get("type") == "control_request" and m["request"]["subtype"] == subtype
        ]

    def wait_pids(self, count: int) -> list[int]:
        """The pids of the fake processes; waits (bounded) until ``count`` have started."""
        wait_until(lambda: len(self.pids()) >= count)
        return self.pids()

    def pids(self) -> list[int]:
        """Pids of the fake processes started so far, in start order."""
        started: list[tuple[float, int]] = []
        for path in self.dir.glob("pid-*.txt"):
            lines = _read_lines(path)
            if lines:
                started.append((float(lines[0]), int(path.stem.split("-")[1])))
        return [pid for _t, pid in sorted(started)]

    def standard(self, lines: list[Json] | None = None) -> None:
        """Rules for one normal turn and for ``get_usage``."""
        self.add("user", emit=normal_turn_lines() if lines is None else lines)
        self.add("control", subtype="get_usage", emit=[fixture("get_usage")])


@contextlib.asynccontextmanager
async def running(fake: FakeClaude, tmp_path: Path, **kwargs: Any) -> AsyncGenerator[ClaudeDriver]:
    """A driver on the fake CLI; always closed, and leftover fake processes are killed."""
    kwargs.setdefault("runtime_dir", tmp_path / "runtime")
    kwargs.setdefault("quota_cwd", tmp_path)
    kwargs.setdefault("request_timeout", 10.0)
    kwargs.setdefault("quota_timeout", WAIT)
    kwargs.setdefault("interrupt_timeout", 3.0)
    kwargs.setdefault("shutdown_grace", 3.0)
    kwargs.setdefault("id_factory", lambda: SESSION)
    driver = ClaudeDriver(command=fake.command(), clock=ManualClock(), **kwargs)
    try:
        yield driver
    finally:
        try:
            await asyncio.wait_for(driver.aclose(), WAIT)
        finally:
            for pid in fake.pids():
                force_kill(pid)


async def collect(
    driver: ClaudeDriver,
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


async def await_until(predicate: Callable[[], bool], limit: float = WAIT) -> bool:
    """Poll ``predicate`` without blocking the event loop; False if it never became true."""
    try:
        async with asyncio.timeout(limit):
            while not predicate():  # noqa: ASYNC110 - bounded polling in tests
                await asyncio.sleep(0.02)
    except TimeoutError:
        return predicate()
    return True
