"""The Console login cookie and the fixed port (T-160)."""

import logging
import socket
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from starlette.types import ASGIApp
from typer.testing import CliRunner

from orchestra.cli import console_open
from orchestra.cli.main import app
from orchestra.cli.service import ServiceDeps
from orchestra.client import KernelClient, PersonalConnection, PersonalServiceNotRunningError
from orchestra.kernel.api import create_app, session_cookie_name, session_value
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.server import _bind_preferred_socket  # pyright: ignore[reportPrivateUsage]
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.config import ConsoleConfig
from orchestra.schemas.personal import ServiceInfo

PORT = 8765
TOKEN = "t" * 32
BASE = f"http://127.0.0.1:{PORT}"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
SESSION = "/api/v1/console/session"
PROTECTED = "/api/v1/status"
FORGERY_GUARD = {"X-Orchestra-Console": "1"}
COOKIE_NAME = session_cookie_name(PORT)
COOKIE = {"Cookie": f"{COOKIE_NAME}={session_value(TOKEN)}"}


def make_client(app_obj: ASGIApp, cookie: str | None = None) -> httpx.AsyncClient:
    transport = httpx.ASGITransport(app=app_obj, raise_app_exceptions=False)
    jar = {COOKIE_NAME: cookie} if cookie else None
    return httpx.AsyncClient(transport=transport, base_url=BASE, cookies=jar)


@pytest.fixture
async def kernel(tmp_path: Path) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path / "state", clock=ManualClock()) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client(create_app(kernel, TOKEN, PORT, personal=True)) as c:
        yield c


async def test_session_sets_a_safe_cookie(client: httpx.AsyncClient) -> None:
    response = await client.post(SESSION, headers=BEARER)
    assert response.status_code == 200
    raw = response.headers["set-cookie"]
    assert raw.startswith(f"{COOKIE_NAME}={session_value(TOKEN)}")
    lowered = raw.lower()
    assert "httponly" in lowered
    assert "samesite=strict" in lowered
    assert "path=/api/v1" in lowered
    assert "max-age=2592000" in lowered
    assert TOKEN not in raw


async def test_session_needs_the_token_itself(client: httpx.AsyncClient) -> None:
    assert (await client.post(SESSION)).status_code == 401
    wrong = await client.post(SESSION, headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    cookie_only = await client.post(SESSION, headers={**COOKIE, **FORGERY_GUARD})
    assert cookie_only.status_code == 401


async def test_two_services_keep_their_own_login_cookie(kernel: Kernel) -> None:
    """T-184: a browser holds cookies per host, not per port, so the name carries the port."""
    other_port = PORT + 1
    assert session_cookie_name(other_port) != COOKIE_NAME
    async with make_client(create_app(kernel, TOKEN, PORT, personal=True)) as first:
        raw = (await first.post(SESSION, headers=BEARER)).headers["set-cookie"]
        assert raw.startswith(f"{COOKIE_NAME}=")
        assert f"{session_cookie_name(other_port)}=" not in raw
    other_cookie = {"Cookie": f"{session_cookie_name(other_port)}={session_value(TOKEN)}"}
    async with make_client(create_app(kernel, TOKEN, PORT, personal=True)) as first:
        # The other service's cookie neither logs in here nor is overwritten by this service's.
        denied = await first.get(PROTECTED, headers={**other_cookie, **FORGERY_GUARD})
        assert denied.status_code == 401
        body = denied.json()
        assert "orchestra chat" in body["hint"]


async def test_cookie_with_the_guard_header_passes(client: httpx.AsyncClient) -> None:
    ok = await client.get(PROTECTED, headers={**COOKIE, **FORGERY_GUARD})
    assert ok.status_code == 200
    probe = await client.get(SESSION, headers={**COOKIE, **FORGERY_GUARD})
    assert probe.json() == {"ok": True}
    for origin in (BASE, f"http://localhost:{PORT}"):
        again = await client.get(PROTECTED, headers={**COOKIE, **FORGERY_GUARD, "Origin": origin})
        assert again.status_code == 200


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 401),  # no custom header: a plain cross-site form or image request
        ({"X-Orchestra-Console": "0"}, 401),
        ({**FORGERY_GUARD, "Origin": "http://127.0.0.1:9999"}, 401),  # another local site
        ({**FORGERY_GUARD, "Origin": "https://evil.example"}, 401),
        ({**FORGERY_GUARD, "Origin": "null"}, 401),
        ({**FORGERY_GUARD, "Host": "evil.example"}, 403),  # DNS rebinding
    ],
)
async def test_forged_cookie_requests_are_refused(
    client: httpx.AsyncClient, headers: dict[str, str], status: int
) -> None:
    response = await client.get(PROTECTED, headers={**COOKIE, **headers})
    assert response.status_code == status


async def test_a_replaced_token_kills_old_cookies(kernel: Kernel) -> None:
    old = session_value(TOKEN)
    async with make_client(create_app(kernel, "n" * 32, PORT, personal=True), old) as c:
        response = await c.get(PROTECTED, headers=FORGERY_GUARD)
        assert response.status_code == 401
        assert (await c.get(PROTECTED, headers={"Authorization": f"Bearer {'n' * 32}"})).is_success


async def test_bearer_keeps_working_and_wins_over_the_cookie(client: httpx.AsyncClient) -> None:
    assert (await client.get(PROTECTED, headers=BEARER)).status_code == 200
    wrong = await client.get(
        PROTECTED, headers={**COOKIE, **FORGERY_GUARD, "Authorization": "Bearer nope"}
    )
    assert wrong.status_code == 401


async def test_the_project_service_ignores_the_cookie(tmp_path: Path) -> None:
    async with (
        Kernel.open(tmp_path / "repo", clock=ManualClock()) as k,
        make_client(create_app(k, TOKEN, PORT), session_value(TOKEN)) as c,
    ):
        assert (await c.get(PROTECTED, headers=FORGERY_GUARD)).status_code == 401
        assert (await c.get(PROTECTED, headers=BEARER)).status_code == 200


# ---------------------------------------------------------------------------- port


def test_default_port_is_configured() -> None:
    assert 1024 < ConsoleConfig().port < 65536


def test_a_taken_port_falls_back_to_a_free_one(caplog: pytest.LogCaptureFixture) -> None:
    holder = socket.socket()
    holder.bind(("127.0.0.1", 0))
    taken = int(holder.getsockname()[1])
    try:
        with caplog.at_level(logging.WARNING):
            sock = _bind_preferred_socket(taken)
        try:
            assert int(sock.getsockname()[1]) not in (0, taken)
        finally:
            sock.close()
    finally:
        holder.close()
    assert any(str(taken) in r.getMessage() and "taken" in r.getMessage() for r in caplog.records)


def test_a_free_preferred_port_is_used() -> None:
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    free = int(probe.getsockname()[1])
    probe.close()
    sock = _bind_preferred_socket(free)
    try:
        assert int(sock.getsockname()[1]) == free
    finally:
        sock.close()
    zero = _bind_preferred_socket(0)
    zero.close()


def test_service_run_defaults_to_the_configured_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[dict[str, object]] = []

    def fake_serve(project: object, **kwargs: Any) -> None:
        calls.append(kwargs)

    monkeypatch.setattr("orchestra.kernel.server.serve", fake_serve)
    base = ["service", "run", "--config-dir", str(tmp_path / "cfg"), "--state-dir"]
    base.append(str(tmp_path / "state"))
    assert CliRunner().invoke(app, base).exit_code == 0
    assert CliRunner().invoke(app, [*base, "--port", "0"]).exit_code == 0
    assert [c["port"] for c in calls] == [None, 0]


# ---------------------------------------------------------------------------- chat command


class FakeService:
    """A personal service that a fake spawn starts; records what was opened."""

    def __init__(self, state: Path, *, running: bool) -> None:
        self.state = state
        self.running = running
        self.spawned: list[Sequence[str]] = []
        self.clock = 0.0
        self.capabilities: tuple[str, ...] = ("console",)

    def connect(self, state: Path) -> PersonalConnection:
        if not self.running:
            raise PersonalServiceNotRunningError("没有运行", stale=False)
        http = httpx.Client(
            base_url="http://127.0.0.1:9",
            transport=httpx.MockTransport(lambda r: httpx.Response(404)),
        )
        now = datetime(2026, 12, 1, tzinfo=UTC)
        return PersonalConnection(
            client=KernelClient(http, token=TOKEN, owns_client=True),
            registration=KernelInfo(port=51234, pid=5, project=str(state), started_at=now),
            info=ServiceInfo(
                pid=5, state_dir=str(state), version="t", capabilities=self.capabilities, running=()
            ),
        )

    def spawn(self, argv: Sequence[str], cwd: Path, log_path: Path) -> int:
        self.spawned.append(argv)
        self.running = True
        return 5

    def deps(self) -> ServiceDeps:
        return ServiceDeps(
            connect=self.connect,
            spawn=self.spawn,
            pid_alive=lambda pid: True,
            sleep=lambda s: None,
            monotonic=lambda: 0.0,
            executable="python-test",
        )


@pytest.mark.parametrize("running", [True, False])
def test_chat_opens_the_page_with_the_token_after_the_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, running: bool
) -> None:
    state = (tmp_path / "state").resolve()
    state.mkdir()
    (state / "token").write_text(TOKEN + "\n", encoding="utf-8")
    service = FakeService(state, running=running)
    opened: list[str] = []
    monkeypatch.setattr(console_open, "open_in_browser", opened.append)
    result = CliRunner().invoke(
        app,
        ["chat", "--config-dir", str(tmp_path / "cfg"), "--state-dir", str(state)],
        obj=service.deps(),
    )
    assert result.exit_code == 0, result.output
    assert opened == [f"http://127.0.0.1:51234/v2/app.html#token={TOKEN}"]
    assert bool(service.spawned) is (not running)
    assert TOKEN not in result.output
    assert "?" not in opened[0].split("#")[0]


def test_chat_refuses_a_service_without_the_console(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """T-184: no page that can only answer 404; the reason and the next step instead."""
    state = (tmp_path / "state").resolve()
    state.mkdir()
    (state / "token").write_text(TOKEN + "\n", encoding="utf-8")
    service = FakeService(state, running=True)
    service.capabilities = ()
    opened: list[str] = []
    monkeypatch.setattr(console_open, "open_in_browser", opened.append)
    result = CliRunner().invoke(
        app,
        ["chat", "--config-dir", str(tmp_path / "cfg"), "--state-dir", str(state)],
        obj=service.deps(),
    )
    assert result.exit_code == 1
    assert "console.enabled" in result.output and "orchestra service stop" in result.output
    assert opened == []
    assert TOKEN not in result.output


def test_chat_without_a_token_file_explains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = (tmp_path / "state").resolve()
    state.mkdir()
    opened: list[str] = []
    monkeypatch.setattr(console_open, "open_in_browser", opened.append)
    result = CliRunner().invoke(
        app,
        ["chat", "--config-dir", str(tmp_path / "cfg"), "--state-dir", str(state)],
        obj=FakeService(state, running=True).deps(),
    )
    assert result.exit_code == 1
    assert "建议" in result.output
    assert opened == []
