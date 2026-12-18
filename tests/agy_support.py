"""Helpers for the agy ACP driver tests: a scripted fake ``agy`` and event collection."""

import asyncio
import contextlib
import json
import sys
import time
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from orchestra.drivers.agy import AgyCommand, AgyDriver
from orchestra.drivers.base import DriverEvent, Session, SessionSpec
from orchestra.kernel.clock import ManualClock
from process_support import force_kill, pid_alive, wait_until

FIXTURES = Path(__file__).parent / "replay" / "agy"
FAKE_CLI = Path(__file__).parent / "agy_fake_cli.py"
SESSION_ID = "00000000-0000-4000-8000-0000000000c1"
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


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def make_spec(tmp_path: Path, **kwargs: object) -> SessionSpec:
    values: dict[str, object] = {
        "task": "T-0001",
        "worktree": tmp_path,
        "model": "gemini-4-hydrogen",
        "effort": "low",
    }
    return SessionSpec.model_validate({**values, **kwargs})


@dataclass
class FakeAgy:
    """A scenario file plus the log and pid files the fake CLI writes under ``tmp_path``."""

    tmp: Path
    prompt_rules: list[Json] = field(default_factory=list[Json])
    rpc_rules: list[Json] = field(default_factory=list[Json])
    usage: Json = field(default_factory=dict[str, Any])

    def __post_init__(self) -> None:
        self.dir = self.tmp / "fake"
        self.dir.mkdir(exist_ok=True)
        self.scenario_path = self.tmp / "scenario.json"

    def add_prompt(self, **rule: Any) -> None:
        self.prompt_rules.append(rule)

    def add_rpc(self, **rule: Any) -> None:
        self.rpc_rules.append(rule)

    def command(self) -> AgyCommand:
        scenario = {
            "dir": str(self.dir),
            "session_id": SESSION_ID,
            "rpc_rules": self.rpc_rules,
            "prompt_rules": self.prompt_rules,
            "usage": self.usage,
        }
        self.scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
        return AgyCommand(argv=(sys.executable, str(FAKE_CLI), str(self.scenario_path)))

    def _rows(self) -> list[Json]:
        """Every logged row of every fake process, oldest first."""
        rows: list[Json] = []
        for path in self.dir.glob("log-*.jsonl"):
            for line in _read_lines(path):
                with contextlib.suppress(ValueError):
                    rows.append(json.loads(line))
        return sorted(rows, key=lambda r: r["t"])

    def argvs(self, expect: int = 1) -> list[list[str]]:
        """The flags every fake process was started with; waits (bounded) for ``expect``."""
        wait_until(lambda: sum("argv" in r for r in self._rows()) >= expect)
        return [r["argv"] for r in self._rows() if "argv" in r]

    def acp_argvs(self, expect: int = 1) -> list[list[str]]:
        """Command lines of the ``acp`` sessions only (not ``/usage``)."""
        wait_until(lambda: len(self._acps()) >= expect)
        return self._acps()

    def _acps(self) -> list[list[str]]:
        return [a for a in (r["argv"] for r in self._rows() if "argv" in r) if "-p" not in a]

    def envs(self, expect: int = 1) -> list[dict[str, str]]:
        """The ``ORCHESTRA_*`` / ``SENTINEL_*`` variables of each fake process, in start
        order; waits (bounded) until ``expect`` processes have logged their start."""
        self.argvs(expect)
        return [r["env"] for r in self._rows() if "argv" in r]

    def cwds(self) -> list[str]:
        self.acp_argvs()
        return [r["cwd"] for r in self._rows() if "cwd" in r]

    def received(self) -> list[Json]:
        return [r["msg"] for r in self._rows() if "msg" in r]

    def methods(self, method: str, expect: int = 0) -> list[Json]:
        def found() -> list[Json]:
            return [m for m in self.received() if m.get("method") == method]

        if expect > 0:
            wait_until(lambda: len(found()) >= expect)
        return found()

    def prompt_texts(self, expect: int = 0) -> list[str]:
        def texts() -> list[str]:
            return [
                m["params"]["prompt"][0]["text"]
                for m in self.received()
                if m.get("method") == "session/prompt"
            ]

        if expect > 0:
            wait_until(lambda: len(texts()) >= expect)
        return texts()

    def pids(self) -> list[int]:
        """Pids of the fake processes started so far, in start order."""
        started: list[tuple[float, int]] = []
        for path in self.dir.glob("pid-*.txt"):
            lines = _read_lines(path)
            if lines:
                started.append((float(lines[0]), int(path.stem.split("-")[1])))
        return [pid for _t, pid in sorted(started)]

    def wait_pids(self, count: int) -> list[int]:
        wait_until(lambda: len(self.pids()) >= count)
        return self.pids()

    def standard(self) -> None:
        """Rules for normal turns, tool turn, and ``/usage`` from replay fixtures."""
        turns = fixture("normal_turns")
        self.add_prompt(contains="one", **turns["turn1"])
        self.add_prompt(contains="two", **turns["turn2"])
        self.add_prompt(contains="tool", **turns["tool_turn"])
        self.usage = {"stdout": json.dumps(fixture("usage"))}


@contextlib.asynccontextmanager
async def running(fake: FakeAgy, tmp_path: Path, **kwargs: Any) -> AsyncGenerator[AgyDriver]:
    """A driver on the fake CLI; always closed, and leftover fake processes are killed."""
    kwargs.setdefault("gemini_root", tmp_path / "gemini")
    kwargs.setdefault("quota_cwd", tmp_path)
    kwargs.setdefault("quota_timeout", WAIT)
    kwargs.setdefault("request_timeout", WAIT)
    kwargs.setdefault("startup_timeout", WAIT)
    kwargs.setdefault("shutdown_grace", 3.0)
    kwargs.setdefault("clock", ManualClock())
    driver = AgyDriver(command=fake.command(), **kwargs)
    try:
        yield driver
    finally:
        try:
            await asyncio.wait_for(driver.aclose(), WAIT)
        finally:
            for pid in fake.pids():
                force_kill(pid)


async def collect(
    driver: AgyDriver,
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
