"""Helpers for scenarios that run a real ``orchestra serve`` subprocess (T-067).

Everything lives under one sandbox directory below pytest's ``tmp_path``: the project (a git
repository), the configuration directory, a stand-in ``LOCALAPPDATA`` (the kernel puts the task
worktrees under ``%LOCALAPPDATA%/Orchestra`` whatever ``--config-dir`` says), a ``bin`` directory
with a fake ``claude`` and a throwaway home. The kernel and its helpers get an environment built
from scratch, so nothing reads or writes the real user directories and no real CLI is on ``PATH``.
"""

import asyncio
import contextlib
import json
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, Self

import httpx

from claude_support import fixture, normal_turn_lines
from orchestra.kernel.config import ensure_default_configs, kernel_info_path
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.events import Event, EventType
from orchestra.schemas.report import Confidence, SelfCheck, WorkerReport
from process_support import force_kill, pid_alive

from support import dump_yaml, poll_until, write_default_configs

CLI_CODE = "from orchestra.cli.main import app; app()"
FAKE_CLAUDE = Path(__file__).parent / "claude_fake_cli.py"
TOKEN = "service-test-only"  # noqa: S105 - a throwaway value for a loopback test kernel
MISSION = "M-0001"
BRANCH = "B-01"
WAIT = 25.0
_KEEP_ENV = (
    "SYSTEMROOT",
    "SYSTEMDRIVE",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE",
    "OS",
    "USERNAME",
    "USERDOMAIN",
    "LANG",
    "LC_ALL",
)


@dataclass(frozen=True, slots=True)
class Sandbox:
    base: Path
    project: Path
    config: Path
    local: Path
    bin: Path
    fake: Path
    """Where the fake ``claude`` keeps its pid and message logs."""

    @property
    def worktrees(self) -> Path:
        return self.local / "Orchestra" / "wt"

    def env(self, **extra: str) -> dict[str, str]:
        """A from-scratch environment: sandbox home, the fake CLI first on ``PATH``."""
        env = {name: os.environ[name] for name in _KEEP_ENV if name in os.environ}
        git = shutil.which("git")
        assert git is not None, "git is required"
        system = str(Path(os.environ.get("SYSTEMROOT", "")) / "System32")
        path = os.pathsep.join(
            (str(self.bin), str(Path(git).parent), system)
            if sys.platform == "win32"
            else (str(self.bin), str(Path(git).parent), "/usr/bin", "/bin")
        )
        temp = self.base / "tmp"
        temp.mkdir(exist_ok=True)
        env.update(
            PATH=path,
            HOME=str(self.base),
            USERPROFILE=str(self.base),
            APPDATA=str(self.base / "appdata"),
            LOCALAPPDATA=str(self.local),
            TEMP=str(temp),
            TMP=str(temp),
            TMPDIR=str(temp),
            PYTHONUTF8="1",
            PYTHONIOENCODING="utf-8",
            ORCHESTRA_NO_DESKTOP_NOTIFY="1",
            GIT_CONFIG_NOSYSTEM="1",
            GIT_CONFIG_GLOBAL=str(self.base / "gitconfig"),
        )
        env.update(extra)
        return env


def create_sandbox(
    tmp_path: Path, edit_config: Callable[[dict[str, Any]], None] | None = None
) -> Sandbox:
    """A git project, default configuration (optionally edited) and a known token."""
    base = tmp_path / "sb"
    box = Sandbox(
        base=base,
        project=base / "repo",
        config=base / "cfg",
        local=base / "la",  # short: worktree paths must stay under 128 characters
        bin=base / "bin",
        fake=base / "fake",
    )
    for path in (box.project, box.local, box.bin, box.fake):
        path.mkdir(parents=True)
    git = shutil.which("git")
    assert git is not None
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Local Test"),
        ("config", "user.email", "local@example.invalid"),
        ("commit", "--allow-empty", "-m", "baseline"),
    ):
        subprocess.run(  # noqa: S603 - fixed arguments
            (git, *args), cwd=box.project, env=box.env(), capture_output=True, check=True
        )
    ensure_default_configs(box.config)
    if edit_config is not None:
        config, _routing = write_default_configs(box.config)
        edit_config(config)
        dump_yaml(box.config / "config.yaml", config)
    (box.config / "token").write_text(TOKEN + "\n", encoding="utf-8", newline="\n")
    return box


# ---------------------------------------------------------------------------- fake claude


def worker_delivery() -> dict[str, str]:
    """The ``write`` action of a stand-in worker that delivers a valid report for its task."""
    report = WorkerReport(
        task="T-0000",
        summary="delivered by the stand-in worker",
        self_check=SelfCheck(passed=True),
        confidence=Confidence.HIGH,
    )
    text = json.dumps(report.model_dump(mode="json"), indent=2).replace("T-0000", "$TASK")
    return {
        ".orchestra-task/report.json": text + "\n",
        ".orchestra-task/attempt.md": (
            "# Attempt\n\n## What was tried\nStand-in.\n\n## Result\nDelivered.\n\n"
            "## Why it failed\nNothing.\n\n## Next steps\nNone.\n"
        ),
    }


def turn(*, write: dict[str, str] | None = None, hold: Path | None = None) -> dict[str, Any]:
    """A user-turn rule: one normal turn, optionally writing files and waiting for ``hold``."""
    lines: list[dict[str, Any]] = list(normal_turn_lines())
    if hold is not None:
        lines.insert(1, {"$wait_file": str(hold)})
    rule: dict[str, Any] = {"on": "user", "emit": lines}
    if write is not None:
        rule["write"] = write
    return rule


def usage_rule() -> dict[str, Any]:
    return {"on": "control", "subtype": "get_usage", "emit": [fixture("get_usage")]}


def limit_rule(reset_epoch: int, *, once: str = "limit-hit") -> dict[str, Any]:
    """A user-turn rule that ends in the CLI's real usage-limit result (recorded format)."""
    error = dict(fixture("errors")["rate_limit"])
    error["result"] = f"Claude AI usage limit reached|{reset_epoch}"
    return {"on": "user", "once": once, "emit": [normal_turn_lines()[0], error]}


def install_fake_claude(box: Sandbox, rules: list[dict[str, Any]]) -> None:
    """Put a ``claude`` on the sandbox ``PATH`` that follows ``rules`` (see claude_fake_cli)."""
    scenario = box.base / "scenario.json"
    scenario.write_text(json.dumps({"dir": str(box.fake), "rules": rules}), encoding="utf-8")
    if sys.platform == "win32":
        shim = box.bin / "claude.cmd"
        shim.write_text(
            f'@"{sys.executable}" "{FAKE_CLAUDE}" "{scenario}" %*\r\n', encoding="ascii", newline=""
        )
    else:
        shim = box.bin / "claude"
        shim.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{FAKE_CLAUDE}" "{scenario}" "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        shim.chmod(0o755)


def fake_pids(box: Sandbox) -> list[int]:
    """Pids of every fake ``claude`` process started so far."""
    found: list[int] = []
    for path in box.fake.glob("pid-*.txt"):
        with contextlib.suppress(ValueError):
            found.append(int(path.stem.split("-")[1]))
    return sorted(found)


def user_messages(box: Sandbox) -> int:
    """How many user turns the fake ``claude`` processes have received."""
    count = 0
    for path in box.fake.glob("log-*.jsonl"):
        for line in path.read_text(encoding="utf-8").splitlines():
            with contextlib.suppress(ValueError):
                count += json.loads(line).get("msg", {}).get("type") == "user"
    return count


# ---------------------------------------------------------------------------- the kernel


class Service:
    """One real ``orchestra serve`` process of a sandbox."""

    def __init__(self, box: Sandbox, *extra: str) -> None:
        self.box = box
        self.extra = extra
        self.info: KernelInfo | None = None
        self._log_path = box.base / f"kernel-{len(list(box.base.glob('kernel-*.log')))}.log"
        self._log: IO[bytes] | None = None
        self.proc: subprocess.Popen[bytes] | None = None

    @property
    def log_text(self) -> str:
        return self._log_path.read_text(encoding="utf-8", errors="replace")

    def spawn(self) -> subprocess.Popen[bytes]:
        self._log = self._log_path.open("wb")
        self.proc = subprocess.Popen(  # noqa: S603 - the interpreter running the tests
            [
                sys.executable,
                "-c",
                CLI_CODE,
                "serve",
                str(self.box.project),
                "--config-dir",
                str(self.box.config),
                "--port",
                "0",
                *self.extra,
            ],
            cwd=self.box.project,
            env=self.box.env(),
            stdout=self._log,
            stderr=subprocess.STDOUT,
        )
        return self.proc

    async def start(self) -> Self:
        """Spawn the process and wait until it answers ``/health``."""
        info_file = kernel_info_path(self.box.config, self.box.project)
        # A crashed kernel leaves its registration behind. Its pid alone cannot tell it apart:
        # on a loaded machine Windows soon hands that pid to another process, and the test
        # would then talk to the dead kernel's port. Only a registration that differs from
        # the one present before the spawn is the new kernel's.
        stale = info_file.read_bytes() if info_file.is_file() else None
        proc = self.spawn()

        def listening() -> bool:
            """The registration of the kernel just spawned, or the process having exited."""
            if proc.poll() is not None:
                return True
            with contextlib.suppress(ValueError, OSError):
                raw = info_file.read_bytes()
                if raw == stale:
                    return False
                self.info = KernelInfo.model_validate_json(raw)
                return pid_alive(self.info.pid)
            return False

        try:
            await poll_until(listening, WAIT)
        except TimeoutError:
            self.kill()
            raise
        assert self.info is not None and pid_alive(self.info.pid), (
            f"the kernel exited early:\n{self.log_text}"
        )
        async with self.client() as client:
            (await client.get("/health")).raise_for_status()
        return self

    def client(self) -> httpx.AsyncClient:
        assert self.info is not None
        return httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{self.info.port}/api/v1",
            headers={"Authorization": f"Bearer {TOKEN}"},
            trust_env=False,
            timeout=30,
        )

    def crash(self) -> int:
        """End the kernel at once, as a crash would: TerminateProcess, no shutdown code runs."""
        assert self.info is not None
        pid = self.info.pid
        os.kill(pid, signal.SIGTERM)  # on Windows this is TerminateProcess
        self.reap()
        return pid

    def reap(self) -> None:
        if self.proc is not None:
            with contextlib.suppress(OSError):
                self.proc.kill()  # the venv launcher that started the real interpreter
            with contextlib.suppress(subprocess.TimeoutExpired):
                self.proc.wait(10)
        if self._log is not None:
            self._log.close()
            self._log = None

    def kill(self) -> None:
        """Test cleanup: the kernel with everything it started."""
        if self.info is not None:
            force_kill(self.info.pid)
        if self.proc is not None:
            force_kill(self.proc.pid)
        self.reap()

    async def wait_exit(self, limit: float = WAIT) -> int:
        assert self.proc is not None
        proc = self.proc
        await poll_until(lambda: proc.poll() is not None, limit)
        self.reap()
        assert proc.returncode is not None
        return proc.returncode


@contextlib.asynccontextmanager
async def running(box: Sandbox, *extra: str) -> AsyncGenerator[Service]:
    """A started kernel that is always taken down (with its children) afterwards."""
    service = Service(box, *extra)
    try:
        await service.start()
        yield service
    finally:
        service.kill()


def run_cli(
    box: Sandbox, *args: str, session: str | None = None, timeout: float = 60
) -> subprocess.CompletedProcess[str]:
    """``orchestra <args>`` as its own process, in the project directory, in the sandbox."""
    extra = {"CLAUDE_CODE_SESSION_ID": session} if session else {}
    return subprocess.run(  # noqa: S603 - the interpreter running the tests
        [sys.executable, "-c", CLI_CODE, *args],
        cwd=box.project,
        env=box.env(**extra),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )


@dataclass(slots=True)
class McpResult:
    is_error: bool
    text: str


@dataclass
class McpSession:
    """One ``orchestra mcp --harness claude`` process, which is one Claude Code session."""

    box: Sandbox
    session: str
    proc: subprocess.Popen[bytes] = field(init=False)
    _lines: queue.Queue[str] = field(init=False, default_factory=queue.Queue[str])
    _next: int = field(init=False, default=1)

    def __post_init__(self) -> None:
        self.proc = subprocess.Popen(  # noqa: S603 - the interpreter running the tests
            [
                sys.executable,
                "-c",
                CLI_CODE,
                "mcp",
                "--harness",
                "claude",
                "--config-dir",
                str(self.box.config),
            ],
            cwd=self.box.project,
            env=self.box.env(CLAUDE_CODE_SESSION_ID=self.session),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=self._pump, daemon=True).start()
        self.request("initialize", {"protocolVersion": "2025-06-18"})

    def _pump(self) -> None:
        assert self.proc.stdout is not None
        for raw in self.proc.stdout:
            self._lines.put(raw.decode("utf-8"))

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        assert self.proc.stdin is not None
        rid = self._next
        self._next += 1
        message = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params}
        self.proc.stdin.write((json.dumps(message) + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        reply: dict[str, Any] = json.loads(self._lines.get(timeout=60))
        assert reply["id"] == rid, reply
        return reply

    def call(self, tool: str, **arguments: Any) -> McpResult:
        reply = self.request("tools/call", {"name": tool, "arguments": arguments})
        result = reply["result"]
        text = "\n".join(part["text"] for part in result["content"])
        return McpResult(bool(result.get("isError")), text)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(10)
        if self.proc.stdout is not None:
            self.proc.stdout.close()


@contextlib.contextmanager
def mcp_sessions(box: Sandbox, *names: str) -> Generator[list[McpSession]]:
    sessions = [McpSession(box, name) for name in names]
    try:
        yield sessions
    finally:
        for session in sessions:
            session.close()


# ---------------------------------------------------------------------------- reading the log


async def all_events(client: httpx.AsyncClient) -> list[Event]:
    """The whole log through ``GET /events``."""
    events: list[Event] = []
    while True:
        response = await client.get("/events", params={"after": events[-1].seq if events else 0})
        response.raise_for_status()
        page = [Event.model_validate(item) for item in response.json()]
        if not page:
            return events
        events.extend(page)


def of_type(events: list[Event], kind: EventType, task: str | None = None) -> list[Event]:
    return [e for e in events if e.type is kind and (task is None or e.payload.get("task") == task)]


async def wait_task(client: httpx.AsyncClient, task: str, status: str, limit: float = WAIT) -> None:
    """Wait until ``GET /tasks/<id>`` reports ``status``."""
    seen: list[str] = []

    async def reached() -> bool:
        response = await client.get(f"/tasks/{task}")
        if response.status_code != 200:
            return False
        current = str(response.json()["summary"]["status"])
        if not seen or seen[-1] != current:
            seen.append(current)
        return current == status

    try:
        async with asyncio.timeout(limit):
            while not await reached():  # noqa: ASYNC110 - polling a remote kernel
                await asyncio.sleep(0.05)
    except TimeoutError:
        ended = [
            f"{e.type.value}: {e.payload.get('reason', '')} {e.payload.get('detail', '')}".strip()
            for e in await all_events(client)
            if e.payload.get("task") == task
            and e.type in {EventType.TASK_INTERRUPTED, EventType.TASK_FAILED}
        ]
        raise AssertionError(
            f"{task} never became {status}; it went through {seen}; endings: {ended}"
        ) from None


async def wait_event(
    client: httpx.AsyncClient,
    kind: EventType,
    predicate: Callable[[Event], bool] = lambda _e: True,
    limit: float = WAIT,
) -> Event:
    """Wait for the first event of ``kind`` that satisfies ``predicate``."""
    found: list[Event] = []

    async def seen() -> bool:
        found[:] = [e for e in of_type(await all_events(client), kind) if predicate(e)][:1]
        return bool(found)

    try:
        async with asyncio.timeout(limit):
            while not await seen():  # noqa: ASYNC110 - polling a remote kernel
                await asyncio.sleep(0.05)
    except TimeoutError:
        raise AssertionError(f"no {kind.value} event arrived within {limit} s") from None
    return found[0]


def task_body(task: str | None = None, **overrides: Any) -> dict[str, Any]:
    """A work order as the API takes it: a small implement task whose check passes."""
    body: dict[str, Any] = {
        "mission": MISSION,
        "kind": "implement",
        "title": "offline acceptance",
        "objective": "Do the thing.",
        "size": "S",
        "checks": [{"name": "ok", "cmd": "exit 0", "timeout_s": 20}],
    }
    if task is not None:
        body["id"] = task
    body.update(overrides)
    return body


async def prepare_mission(client: httpx.AsyncClient) -> None:
    """Create, give a branch to and activate ``M-0001`` as the user."""
    from support import mission_spec  # noqa: PLC0415

    created = await client.post("/missions", json=mission_spec().model_dump(mode="json"))
    assert created.status_code == 201, created.text
    branch = await client.post(
        f"/missions/{MISSION}/branches", json={"id": BRANCH, "title": "main"}
    )
    assert branch.status_code == 201, branch.text
    active = await client.post(f"/missions/{MISSION}:activate")
    assert active.status_code == 200, active.text


def assert_dead(pids: list[int], limit: float = 15.0) -> None:
    """Every pid is gone (waits up to ``limit`` seconds)."""
    deadline = time.monotonic() + limit
    while any(pid_alive(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.1)
    alive = [pid for pid in pids if pid_alive(pid)]
    assert not alive, f"processes still alive: {alive}"
