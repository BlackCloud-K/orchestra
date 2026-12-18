"""The personal service's own routes: itself, its stop and the model directory (T-092)."""

import os
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from orchestra.kernel import api
from orchestra.kernel.api import PERSONAL_ROUTES, create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import load_configs, save_ask_defaults
from orchestra.kernel.core import Kernel
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import QuotaConfig
from orchestra.schemas.events import EventDraft, EventType, KernelActor
from orchestra.schemas.personal import (
    AskDefaults,
    AskStatus,
    DefaultModelChoice,
    ModelDirectoryView,
    RunningAsk,
    ServiceInfo,
)

from support import poll_until, write_default_configs

PORT = 8765
TOKEN = "t" * 32
BASE = f"http://127.0.0.1:{PORT}"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
START = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


class Stopper:
    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


class Runner:
    """A model-list runner that records whether anything ran (reading must start nothing)."""

    def __init__(self) -> None:
        self.calls: list[Vendor] = []

    async def __call__(self, vendor: Vendor) -> str:
        self.calls.append(vendor)
        raise AssertionError("reading the directory must not run a CLI")


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(START)


@pytest.fixture
def runner() -> Runner:
    return Runner()


@pytest.fixture
def stopper() -> Stopper:
    return Stopper()


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path / "state", clock=clock) as k:
        yield k


@pytest.fixture
async def client(
    tmp_path: Path, kernel: Kernel, runner: Runner, stopper: Stopper
) -> AsyncIterator[httpx.AsyncClient]:
    write_default_configs(tmp_path / "cfg")
    configs = load_configs(tmp_path / "cfg")
    directory = ModelDirectory(configs.global_config, runner=runner)
    app = create_app(
        kernel,
        TOKEN,
        PORT,
        configs=configs,
        models=directory,
        quota_config=QuotaConfig(read_interval_minutes=10),
        personal=True,
        request_stop=stopper,
    )
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


async def snapshot(kernel: Kernel, vendor: str, used: float, at: datetime) -> None:
    await kernel.emit(
        EventDraft(
            type=EventType.QUOTA_SNAPSHOT,
            actor=KernelActor(),
            payload={
                "vendor": vendor,
                "read_at": at.isoformat(),
                "windows": [{"name": "weekly", "used_percent": used}],
            },
        )
    )


async def directory(client: httpx.AsyncClient, **params: str) -> ModelDirectoryView:
    resp = await client.get("/api/v1/models", params=params)
    assert resp.status_code == 200, resp.text
    return ModelDirectoryView.model_validate_json(resp.content)


def test_the_new_routes_are_personal_routes() -> None:
    for route in (("GET", "/service"), ("POST", "/service:stop"), ("GET", "/models")):
        assert route in PERSONAL_ROUTES


async def test_service_describes_itself(client: httpx.AsyncClient, tmp_path: Path) -> None:
    resp = await client.get("/api/v1/service")
    assert resp.status_code == 200
    info = ServiceInfo.model_validate_json(resp.content)
    assert info.pid == os.getpid()
    assert Path(info.state_dir).resolve() == (tmp_path / "state").resolve()
    assert "models" in info.capabilities
    assert "ask" not in info.capabilities  # D1 adds it
    assert info.running == ()


async def test_service_needs_the_token(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/v1/service", headers={"Authorization": "Bearer wrong"})
    assert resp.status_code == 401


async def test_a_project_write_route_is_still_404(client: httpx.AsyncClient) -> None:
    resp = await client.post("/api/v1/missions", json={})
    assert resp.status_code == 404
    assert resp.json()["code"] == "not_in_personal_kernel"


async def test_stop_answers_first_and_then_stops(
    client: httpx.AsyncClient, stopper: Stopper
) -> None:
    resp = await client.post("/api/v1/service:stop", json={})
    assert resp.status_code == 200
    assert resp.json()["stopping"] is True
    await poll_until(lambda: stopper.calls == 1)


async def test_stop_lists_running_requests_and_needs_confirmation(
    client: httpx.AsyncClient, stopper: Stopper, monkeypatch: pytest.MonkeyPatch
) -> None:
    running = (RunningAsk(id="Q-001", target=Vendor.CODEX, status=AskStatus.RUNNING),)

    def fake_running(_state: KernelState) -> tuple[RunningAsk, ...]:
        return running

    monkeypatch.setattr(api, "running_asks", fake_running)
    refused = await client.post("/api/v1/service:stop", json={})
    assert refused.status_code == 200
    assert refused.json()["stopping"] is False
    assert refused.json()["running"][0]["id"] == "Q-001"
    assert stopper.calls == 0

    info = ServiceInfo.model_validate_json((await client.get("/api/v1/service")).content)
    assert info.running == running

    confirmed = await client.post("/api/v1/service:stop", json={"confirm_running": True})
    assert confirmed.status_code == 200
    await poll_until(lambda: stopper.calls == 1)


async def test_directory_lists_each_pool_once_and_starts_nothing(
    client: httpx.AsyncClient, runner: Runner
) -> None:
    view = await directory(client)
    assert [v.vendor for v in view.vendors] == list(Vendor)
    assert [p.id for p in view.pools] == ["claude", "codex", "agy"]
    claude = view.vendors[0]
    assert len(claude.models) > 1
    assert {m.pool for m in claude.models} == {"claude"}
    assert all(p.state == "unknown" for p in view.pools)
    assert runner.calls == []


async def test_unknown_fresh_stale_exhausted_and_paused_differ(
    client: httpx.AsyncClient, kernel: Kernel, clock: ManualClock
) -> None:
    await snapshot(kernel, "claude", 40, START)
    await snapshot(kernel, "codex", 100, START)
    view = await directory(client)
    pools = {p.id: p for p in view.pools}
    assert pools["claude"].state == "fresh"
    assert pools["claude"].windows[0].remaining_percent == 60
    assert pools["claude"].sampled_at == START
    assert pools["codex"].state == "exhausted"
    assert pools["agy"].state == "unknown"
    assert pools["agy"].windows == ()

    clock.advance(timedelta(minutes=21))
    later = {p.id: p for p in (await directory(client)).pools}
    assert later["claude"].state == "stale"
    assert later["codex"].state == "exhausted"

    await kernel.emit(
        EventDraft(
            type=EventType.VENDOR_PAUSED,
            actor=KernelActor(),
            payload={
                "vendor": "claude",
                "until": (START + timedelta(hours=1)).isoformat(),
                "resume_at": (START + timedelta(hours=1, minutes=10)).isoformat(),
            },
        )
    )
    paused = {p.id: p for p in (await directory(client)).pools}
    assert paused["claude"].state == "paused"


async def test_defaults_are_per_vendor(client: httpx.AsyncClient, tmp_path: Path) -> None:
    save_ask_defaults(
        tmp_path / "state",
        AskDefaults(
            default_models={Vendor.CLAUDE: DefaultModelChoice(model="sonnet", set_at=START)},
            notes={Vendor.CLAUDE: {"sonnet": "fast, good at code"}},
        ),
    )
    view = await directory(client)
    claude, codex, _agy = view.vendors
    assert claude.default_model == "sonnet"
    assert [m.key for m in claude.models if m.is_default] == ["sonnet"]
    sonnet = next(m for m in claude.models if m.key == "sonnet")
    assert sonnet.traits == "fast, good at code"
    assert sonnet.traits_source == "user"
    opus = next(m for m in claude.models if m.key == "opus")
    assert opus.traits is None
    assert codex.default_model is None
    assert not any(m.is_default for m in codex.models)


async def test_a_default_that_cannot_be_used_says_why(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    save_ask_defaults(
        tmp_path / "state",
        AskDefaults(
            default_models={
                Vendor.CLAUDE: DefaultModelChoice(model="fable", set_at=START),
                Vendor.CODEX: DefaultModelChoice(model="gone-model", set_at=START),
            }
        ),
    )
    claude, codex, _agy = (await directory(client)).vendors
    assert claude.default_problem is not None
    assert "cautious" in claude.default_problem
    assert next(m for m in claude.models if m.key == "fable").cautious
    assert codex.default_problem is not None
    assert "gone-model" in codex.default_problem


async def test_directory_for_one_vendor_accepts_gemini(client: httpx.AsyncClient) -> None:
    view = await directory(client, vendor="gemini")
    assert [v.vendor for v in view.vendors] == [Vendor.AGY]
    assert [p.id for p in view.pools] == ["agy"]
    bad = await client.get("/api/v1/models", params={"vendor": "llama"})
    assert bad.status_code == 422


async def test_a_broken_defaults_file_is_explained(
    client: httpx.AsyncClient, tmp_path: Path
) -> None:
    (tmp_path / "state" / "ask-defaults.json").write_text("{not json", encoding="utf-8")
    resp = await client.get("/api/v1/models")
    assert resp.status_code == 422
    assert "set-default" in resp.json()["hint"]
