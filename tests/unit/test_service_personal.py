"""``orchestra service`` with a fake process, fake service and fake autostart store (T-092)."""

import json
import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.autostart import (
    AUTOSTART_NAME,
    AutostartError,
    autostart_command,
    windowless_python,
)
from orchestra.cli.main import app
from orchestra.cli.service import ServiceDeps
from orchestra.client import KernelClient, PersonalConnection, PersonalServiceNotRunningError
from orchestra.drivers import process
from orchestra.kernel.store import StoreLockedError
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    AskStatus,
    RunningAsk,
    ServiceInfo,
    ServiceStatus,
    ServiceStopResult,
)

NOW = datetime(2026, 12, 1, tzinfo=UTC)
PID = 777
TOKEN = "t" * 32


class FakeAutostart:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    @property
    def location(self) -> str:
        return "FAKE\\Run"

    def read(self, name: str) -> str | None:
        return self.values.get(name)

    def write(self, name: str, value: str) -> None:
        self.values[name] = value

    def delete(self, name: str) -> None:
        self.values.pop(name, None)


class World:
    """A personal service that a fake spawn starts and a fake stop ends."""

    def __init__(self, state: Path) -> None:
        self.state = state
        self.running = False
        self.alive: set[int] = set()
        self.spawned: list[list[str]] = []
        self.requests: tuple[RunningAsk, ...] = ()
        self.stop_bodies: list[dict[str, Any]] = []
        self.killed: list[int] = []
        self.polls_until_ready = 2
        self.dies_on_start = False
        self.exits_on_stop = True
        self.clock = 0.0
        self.autostart = FakeAutostart()

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/service:stop"):
            body = json.loads(request.content)
            self.stop_bodies.append(body)
            if self.requests and not body["confirm_running"]:
                result = ServiceStopResult(stopping=False, running=self.requests, reason="busy")
            else:
                result = ServiceStopResult(stopping=True, running=self.requests)
                self.running = False
                if self.exits_on_stop:
                    self.alive.discard(PID)
            return httpx.Response(200, content=result.model_dump_json())
        return httpx.Response(404, json={"code": "x", "reason": "x", "hint": "x"})

    def connect(self, state: Path) -> PersonalConnection:
        assert state == self.state
        if not self.running:
            raise PersonalServiceNotRunningError("没有运行", stale=False)
        http = httpx.Client(
            base_url="http://127.0.0.1:9", transport=httpx.MockTransport(self.handler)
        )
        return PersonalConnection(
            client=KernelClient(http, token=TOKEN, owns_client=True),
            registration=KernelInfo(port=9, pid=PID, project=str(state), started_at=NOW),
            info=ServiceInfo(
                pid=PID,
                state_dir=str(state),
                version="test",
                capabilities=("models", "stop"),
                running=self.requests,
            ),
        )

    def spawn(self, argv: Sequence[str], cwd: Path, log_path: Path) -> int:
        self.spawned.append(list(argv))
        assert cwd == self.state
        assert log_path.parent == self.state / "logs"
        if not self.dies_on_start:
            self.alive.add(PID)
        return PID

    def sleep(self, seconds: float) -> None:
        self.clock += seconds
        if PID in self.alive and not self.dies_on_start:
            self.polls_until_ready -= 1
            if self.polls_until_ready <= 0:
                self.running = True

    def deps(self) -> ServiceDeps:
        return ServiceDeps(
            connect=self.connect,
            spawn=self.spawn,
            pid_alive=lambda pid: pid in self.alive,
            kill=self.kill,
            autostart=self.autostart,
            sleep=self.sleep,
            monotonic=lambda: self.clock,
            executable="python-test",
        )

    def kill(self, pid: int) -> None:
        self.killed.append(pid)
        self.alive.discard(pid)


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World((tmp_path / "state").resolve())


def service(world: World, tmp_path: Path, *args: str) -> tuple[int, str]:
    result = CliRunner().invoke(
        app,
        [
            "service",
            *args,
            "--config-dir",
            str(tmp_path / "cfg"),
            "--state-dir",
            str(world.state),
        ],
        obj=world.deps(),
    )
    return result.exit_code, result.output


def test_status_when_not_running(world: World, tmp_path: Path) -> None:
    code, output = service(world, tmp_path, "status")
    assert code == 0
    assert "未运行" in output
    assert "orchestra service start" in output
    code, output = service(world, tmp_path, "status", "--json")
    status = ServiceStatus.model_validate_json(output)
    assert not status.running
    assert status.autostart is False
    assert status.start_command == "orchestra service start"
    assert len(status.host_notes) == 3
    assert world.spawned == []  # status never starts anything


def test_start_runs_in_the_background_and_waits(world: World, tmp_path: Path) -> None:
    code, output = service(world, tmp_path, "start")
    assert code == 0, output
    assert f"进程 {PID}" in output
    (argv,) = world.spawned
    assert argv[0] == "python-test"
    assert argv[3:5] == ["service", "run"]
    assert argv[argv.index("--state-dir") + 1] == str(world.state)
    assert (tmp_path / "cfg" / "config.yaml").is_file()

    code, output = service(world, tmp_path, "status")
    assert "运行中" in output

    code, _output = service(world, tmp_path, "start")
    assert code == 0
    assert len(world.spawned) == 1  # already running: not started twice


def test_start_reports_a_process_that_died(world: World, tmp_path: Path) -> None:
    world.dies_on_start = True
    code, output = service(world, tmp_path, "start")
    assert code == 1
    assert "service-output.log" in output


def test_start_gives_up_after_the_timeout(world: World, tmp_path: Path) -> None:
    world.polls_until_ready = 10_000
    code, output = service(world, tmp_path, "start")
    assert code == 1
    assert "没有就绪" in output


def test_stop_and_status_after(world: World, tmp_path: Path) -> None:
    world.running = True
    world.alive.add(PID)
    code, output = service(world, tmp_path, "stop")
    assert code == 0, output
    assert "已停止" in output
    assert world.stop_bodies == [{"confirm_running": False}]
    code, output = service(world, tmp_path, "status")
    assert "未运行" in output


def test_stop_lists_running_requests_first(world: World, tmp_path: Path) -> None:
    world.running = True
    world.alive.add(PID)
    world.requests = (RunningAsk(id="Q-003", target=Vendor.AGY, status=AskStatus.RUNNING),)
    code, output = service(world, tmp_path, "stop")
    assert code == 1
    assert "Q-003" in output
    assert "--yes" in output
    assert PID in world.alive
    code, output = service(world, tmp_path, "stop", "--yes")
    assert code == 0, output
    assert world.stop_bodies[-1] == {"confirm_running": True}
    assert PID not in world.alive


def test_stop_when_not_running(world: World, tmp_path: Path) -> None:
    code, output = service(world, tmp_path, "stop")
    assert code == 0
    assert "没有运行" in output


def test_stop_that_hangs_needs_force(world: World, tmp_path: Path) -> None:
    world.running = True
    world.alive.add(PID)
    world.exits_on_stop = False
    code, output = service(world, tmp_path, "stop")
    assert code == 1
    assert "--force" in output
    world.running = True
    code, output = service(world, tmp_path, "stop", "--force")
    assert code == 0, output
    assert world.killed == [PID]
    assert "强制" in output


def test_status_shows_autostart(world: World, tmp_path: Path) -> None:
    world.autostart.values[AUTOSTART_NAME] = "x"
    code, output = service(world, tmp_path, "status", "--json")
    assert code == 0
    assert ServiceStatus.model_validate_json(output).autostart is True


def test_run_serves_the_personal_kernel(
    world: World, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, Any]] = []

    def fake_serve(project: object, **kwargs: Any) -> None:
        calls.append({"project": project, **kwargs})

    monkeypatch.setattr("orchestra.kernel.server.serve", fake_serve)
    code, output = service(world, tmp_path, "run")
    assert code == 0, output
    assert calls[0]["project"] is None
    assert calls[0]["personal"] is True
    assert calls[0]["state_dir"] == world.state

    def locked(project: object, **kwargs: Any) -> None:
        raise StoreLockedError(str(world.state))

    monkeypatch.setattr("orchestra.kernel.server.serve", locked)
    code, output = service(world, tmp_path, "run")
    assert code == 1
    assert "已有个人服务" in output


# ---------------------------------------------------------------------------- helpers


def test_autostart_command_uses_pythonw(tmp_path: Path) -> None:
    python = tmp_path / "Scripts" / "python.exe"
    python.parent.mkdir()
    python.write_text("", encoding="utf-8")
    (python.parent / "pythonw.exe").write_text("", encoding="utf-8")
    cfg = tmp_path / "my cfg"
    command = autostart_command(cfg, executable=str(python))
    assert command.startswith(str(python.parent / "pythonw.exe"))
    assert f'"{cfg}"' in command
    assert '"from orchestra.cli.main import app; app()" service run' in command
    assert windowless_python(str(python.parent / "pythonw.exe")).name == "pythonw.exe"
    (python.parent / "pythonw.exe").unlink()
    with pytest.raises(AutostartError):
        autostart_command(cfg, executable=str(python))


class DeniedError(OSError):
    def __init__(self, code: int) -> None:
        super().__init__("denied")
        self.winerror = code


class FakePopen:
    def __init__(self, fail_first: int | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_first = fail_first

    def __call__(self, argv: list[str], **kwargs: Any) -> Any:
        self.calls.append({"argv": argv, **kwargs})
        if self.fail_first is not None and len(self.calls) == 1:
            raise DeniedError(self.fail_first)

        class Proc:
            pid = 4321
            returncode: int | None = None

        return Proc()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows creation flags")
def test_spawn_background_has_no_window_and_leaves_the_job(tmp_path: Path) -> None:
    popen = FakePopen()
    log = tmp_path / "logs" / "out.log"
    pid = process.spawn_background(["x"], cwd=tmp_path, log_path=log, env={}, popen=popen)
    assert pid == 4321
    flags = popen.calls[0]["creationflags"]
    assert flags & process.CREATE_NO_WINDOW
    assert flags & subprocess.CREATE_NEW_PROCESS_GROUP
    assert flags & process.CREATE_BREAKAWAY_FROM_JOB
    assert popen.calls[0]["stdin"] is subprocess.DEVNULL
    assert log.is_file()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows creation flags")
def test_spawn_background_without_breakaway_rights(tmp_path: Path) -> None:
    popen = FakePopen(fail_first=5)
    bound: list[bool] = []
    process.spawn_background(
        ["x"],
        cwd=tmp_path,
        log_path=tmp_path / "o.log",
        popen=popen,
        on_job_bound=lambda: bound.append(True),
    )
    assert len(popen.calls) == 2
    assert bound == [True]
    assert not popen.calls[1]["creationflags"] & process.CREATE_BREAKAWAY_FROM_JOB
    with pytest.raises(OSError, match="denied"):
        process.spawn_background(
            ["x"], cwd=tmp_path, log_path=tmp_path / "o.log", popen=FakePopen(fail_first=2)
        )
