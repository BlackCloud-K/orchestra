"""A reusable harness that runs the whole kernel (real HTTP, log and git) with fake drivers.

:class:`KernelHarness` runs :func:`orchestra.kernel.server.run_kernel` on its own event loop in
a background thread, so scenario tests stay synchronous and can drive it with the real
:class:`~orchestra.client.KernelClient` and the real CLI. Per-task driver scripts are installed
through the fake driver's ``default`` hook. :meth:`KernelHarness.call` runs a coroutine on the
kernel's loop with the live :class:`~orchestra.kernel.core.Kernel`, for the commands the M1
HTTP API does not expose (decisions, brain actors, task.ready).
"""

import asyncio
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Self

import pytest

from effects_support import load_policy
from orchestra.client import KernelClient
from orchestra.drivers.base import QuotaReading, QuotaWindow, SessionSpec
from orchestra.drivers.fake import Delivery, FakeDriver, Reply, ScriptStep, demo_reply
from orchestra.kernel import server
from orchestra.kernel.clock import Clock, ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects import runtime
from orchestra.kernel.gitops import GitOps
from orchestra.kernel.ports import EventSink
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.store import SnapshotPolicy
from orchestra.kernel.timers import Timers
from orchestra.schemas.api import BranchBody, TaskDetail
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Actor, Event, EventType, KernelActor
from orchestra.schemas.payloads import Payload, typed_draft
from orchestra.schemas.report import Confidence, SelfCheck, WorkerReport
from orchestra.schemas.spec import TaskSpec

from support import mission_spec

MISSION = "M-0001"
BRANCH = "B-01"
TOKEN = "scenario-test-only"  # noqa: S105 - a throwaway value for a loopback test kernel
WAIT_SECONDS = 25.0

_FAILED = frozenset(
    {
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        TaskStatus.REJECTED,
        TaskStatus.INTERRUPTED,
        TaskStatus.PAUSED_QUOTA,
        TaskStatus.BLOCKED,
    }
)


def delivered(task: str, summary: str, files: dict[str, str] | None = None) -> Reply:
    """A scripted turn that writes ``files`` and a valid report with ``summary``."""
    report = WorkerReport(
        task=task,
        summary=summary,
        self_check=SelfCheck(passed=True),
        confidence=Confidence.HIGH,
        files_changed=tuple(files or ()),
    )
    return Reply(summary, delivery=Delivery(files or {}, report.model_dump(mode="json")))


def enable_auto_merge(harness: "KernelHarness") -> None:
    """Set ``integration.auto_on_verified`` in the harness's config, before the kernel starts."""
    path = harness.layout.config / "config.yaml"
    text = path.read_text(encoding="utf-8")
    assert "auto_on_verified: false" in text
    path.write_text(
        text.replace("auto_on_verified: false", "auto_on_verified: true"),
        encoding="utf-8",
        newline="\n",
    )


@dataclass(frozen=True, slots=True)
class Layout:
    root: Path
    config: Path
    worktrees: Path


class KernelHarness:
    """One project directory, one config directory, and a kernel that can be restarted."""

    def __init__(self, layout: Layout, clock: ManualClock) -> None:
        self.layout = layout
        self.clock = clock
        self.git = GitOps(layout.root, layout.worktrees)
        self._scripts: dict[str, deque[ScriptStep]] = {}
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._main: asyncio.Task[None] | None = None
        self._kernel: Kernel | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._stop: asyncio.Event | None = None
        self._client: KernelClient | None = None
        self._timers: Timers | None = None
        self._quota: dict[Vendor, QuotaReading] = {}
        self._quota_failing: set[Vendor] = set()

    # ------------------------------------------------------------------ quota readings

    def set_quota(self, vendor: Vendor, *windows: QuotaWindow) -> None:
        """What the fake driver of ``vendor`` reports from now on (no windows: nothing known)."""
        with self._lock:
            self._quota[vendor] = QuotaReading(windows=windows)

    def fail_quota(self, vendor: Vendor, *, failing: bool = True) -> None:
        """Make the fake driver's quota read raise (or work again)."""
        with self._lock:
            (self._quota_failing.add if failing else self._quota_failing.discard)(vendor)

    def quota_source(self, vendor: Vendor) -> Callable[[], QuotaReading]:
        def read() -> QuotaReading:
            with self._lock:
                if vendor in self._quota_failing:
                    raise RuntimeError("scripted quota read failure")
                return self._quota.get(vendor, QuotaReading())

        return read

    # ------------------------------------------------------------------ scripts

    def script(self, task: str, *steps: ScriptStep) -> None:
        """Queue driver outcomes for ``task``; once used up, the demo driver delivers."""
        with self._lock:
            self._scripts.setdefault(task, deque()).extend(steps)

    def next_step(self, spec: SessionSpec) -> ScriptStep:
        with self._lock:
            queue = self._scripts.get(spec.task)
            if queue:
                return queue.popleft()
        return demo_reply(spec)

    # ------------------------------------------------------------------ lifecycle

    def start(self, *, fake_drivers: bool = True) -> Self:
        assert self._thread is None, "the kernel is already running"
        self._ready.clear()
        self._error = None
        self._thread = threading.Thread(
            target=self._run, args=(fake_drivers,), name="scenario-kernel", daemon=True
        )
        self._thread.start()
        if not self._ready.wait(WAIT_SECONDS):
            raise AssertionError(f"the kernel did not start in time (error: {self._error!r})")
        return self

    def _run(self, fake_drivers: bool) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        stop = asyncio.Event()

        def on_ready(_: object) -> None:
            self._ready.set()

        async def main() -> None:
            self._main = asyncio.current_task()
            self._stop = stop
            await server.run_kernel(
                self.layout.root,
                config_dir=self.layout.config,
                port=0,
                clock=self.clock,
                stop=stop,
                on_ready=on_ready,
                fake_drivers=fake_drivers,
            )

        try:
            loop.run_until_complete(main())
        except BaseException as exc:  # noqa: BLE001 - reported to the test thread by _join
            self._error = exc
        finally:
            loop.close()

    def _join(self, *, expect_cancel: bool) -> None:
        thread, self._thread = self._thread, None
        assert thread is not None, "the kernel is not running"
        thread.join(WAIT_SECONDS)
        assert not thread.is_alive(), "the kernel did not stop in time"
        error = self._error
        if error is not None and not (expect_cancel and isinstance(error, asyncio.CancelledError)):
            raise error
        self._loop = self._main = self._kernel = self._timers = None
        self.close_client()

    def capture(self, kernel: Kernel) -> None:
        """Remember the kernel the server opened, for :meth:`call`."""
        self._kernel = kernel

    def capture_timers(self, timers: Timers) -> None:
        """Remember the kernel's timers, for :meth:`advance_and_fire`."""
        self._timers = timers

    def stop(self) -> None:
        """Stop the way ``orchestra serve`` does on Ctrl+C."""
        if self._thread is None:
            return
        loop, stop = self._loop, self._stop
        assert loop is not None and stop is not None
        loop.call_soon_threadsafe(stop.set)
        self._join(expect_cancel=False)

    def crash(self) -> None:
        """Abort the kernel task without a graceful stop: no shutdown event is ever written.

        This cancels the serving task. The log of a killed process looks the same as the log
        after this call: whatever the kernel had committed, and nothing more.
        """
        loop, main = self._loop, self._main
        assert loop is not None and main is not None
        loop.call_soon_threadsafe(main.cancel)
        self._join(expect_cancel=True)

    # ------------------------------------------------------------------ talking to it

    @property
    def client(self) -> KernelClient:
        if self._client is None:
            self._client = KernelClient.from_config_dir(self.layout.config, entry="cli")
        return self._client

    def close_client(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    def call[T](self, fn: Callable[[Kernel], Awaitable[T]]) -> T:
        """Run ``fn(kernel)`` on the kernel's own loop and return its result."""
        loop, kernel = self._loop, self._kernel
        assert loop is not None and kernel is not None, "the kernel is not running"

        async def runner() -> T:
            return await fn(kernel)

        return asyncio.run_coroutine_threadsafe(runner(), loop).result(WAIT_SECONDS)

    def emit(
        self, payload: Payload, *, actor: Actor | None = None, branch: str | None = None
    ) -> Event:
        """Commit one event directly (what a later API layer will do on behalf of an actor)."""
        draft = typed_draft(payload, actor=actor or KernelActor(), mission=MISSION, branch=branch)
        return self.call(lambda kernel: kernel.emit(draft))

    def events(self) -> list[Event]:
        return self.client.list_events(limit=1000)

    def events_of(self, type_: EventType, task: str | None = None) -> list[Event]:
        return [
            e
            for e in self.events()
            if e.type is type_ and (task is None or e.payload.get("task") == task)
        ]

    def prepare_mission(self) -> None:
        self.client.create_mission(mission_spec())
        self.client.create_branch(MISSION, BranchBody(id=BRANCH, title="main"))
        self.client.activate_mission(MISSION)

    def submit(self, spec: TaskSpec) -> None:
        self.client.dispatch_task(spec)

    def wait_status(
        self,
        task: str,
        status: TaskStatus,
        *,
        tolerate: frozenset[TaskStatus] = frozenset(),
        limit: float = WAIT_SECONDS,
    ) -> TaskDetail:
        """Poll until ``task`` reaches ``status``; fail fast on a dead end (bounded wait)."""
        deadline = time.monotonic() + limit
        last = ""
        while time.monotonic() < deadline:
            detail = self.client.get_task(task)
            last = detail.summary.status
            if last == status:
                return detail
            if TaskStatus(last) in (_FAILED - {status} - tolerate):
                raise AssertionError(f"{task} reached {last} while waiting for {status}: {detail}")
            time.sleep(0.05)
        raise AssertionError(f"{task} is {last} after {limit}s; expected {status}")

    def task_worktree(self, task: str) -> Path:
        return asyncio.run(self.git.task_worktree(MISSION, task))

    def advance(self, delta: timedelta) -> None:
        self.clock.advance(delta)

    def advance_and_fire(self, delta: timedelta) -> tuple[Event, ...]:
        """Move the manual clock and commit the timers that became due (ADR-08)."""
        self.clock.advance(delta)
        timers = self._timers
        assert timers is not None, "the kernel is not running"
        return self.call(lambda _kernel: timers.fire_due())

    def wait_events(
        self,
        type_: EventType,
        count: int,
        where: Callable[[Event], bool] = lambda _event: True,
    ) -> list[Event]:
        """Poll until at least ``count`` events of ``type_`` satisfy ``where`` (bounded)."""
        deadline = time.monotonic() + WAIT_SECONDS
        found: list[Event] = []
        while time.monotonic() < deadline:
            found = [e for e in self.events() if e.type is type_ and where(e)]
            if len(found) >= count:
                return found
            time.sleep(0.05)
        raise AssertionError(f"expected {count} {type_} event(s), found {len(found)}: {found}")


@pytest.fixture
def harness(
    tmp_path: Path, tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> Iterator[KernelHarness]:
    """A started kernel on a fresh git repo, driven by per-task fake driver scripts."""
    service_root = tmp_path_factory.mktemp("svc")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("LOCALAPPDATA", str(service_root))

    def local_token(config_dir: Path) -> str:
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / server.TOKEN_FILE).write_text(TOKEN + "\n", encoding="utf-8", newline="\n")
        return TOKEN

    monkeypatch.setattr(server, "load_or_create_token", local_token)

    root = tmp_path / "repo"
    root.mkdir()
    git = shutil.which("git")
    assert git is not None
    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "Local Test"),
        ("config", "user.email", "local@example.invalid"),
        ("commit", "--allow-empty", "-m", "baseline"),
    ):
        subprocess.run((git, *args), cwd=root, capture_output=True, check=True)  # noqa: S603
    config = service_root / "cfg"
    load_policy(config)
    worktrees = service_root / "Orchestra" / "wt" if sys.platform == "win32" else config / "wt"
    env = KernelHarness(Layout(root, config, worktrees), ManualClock())

    class CapturingKernel(Kernel):
        @classmethod
        def open(
            cls,
            project: Path,
            *,
            clock: Clock,
            snapshot_policy: SnapshotPolicy | None = None,
            ids: Callable[[], str] | None = None,
        ) -> Self:
            kernel = super().open(project, clock=clock, snapshot_policy=snapshot_policy, ids=ids)
            env.capture(kernel)
            return kernel

    class CapturingTimers(Timers):
        def __init__(self, sink: EventSink, *, clock: Clock) -> None:
            super().__init__(sink, clock=clock)
            env.capture_timers(self)

    def scripted_driver(
        script: Iterable[ScriptStep],
        *,
        vendor: Vendor,
        default: Callable[[SessionSpec], ScriptStep] | None = None,
    ) -> FakeDriver:
        return FakeDriver(
            script, vendor=vendor, default=default, quota_source=env.quota_source(vendor)
        )

    monkeypatch.setattr(server, "Kernel", CapturingKernel)
    monkeypatch.setattr(runtime, "Timers", CapturingTimers)
    monkeypatch.setattr(runtime, "FakeDriver", scripted_driver)
    monkeypatch.setattr(runtime, "demo_reply", env.next_step)
    try:
        yield env
    finally:
        env.stop()
