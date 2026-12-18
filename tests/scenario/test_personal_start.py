"""The personal kernel (T-087, COOP-10): it starts without a project and builds none of the
project machinery, writes only into its own state directory and serves only its routes."""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

import httpx
import pytest

from effects_support import load_policy
from orchestra.client import KernelClient, KernelNotRunningError
from orchestra.kernel import server
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import kernel_info_path, personal_state_dir
from orchestra.kernel.store import StoreLockedError
from orchestra.schemas.api import KernelInfo

TOKEN = "personal-test-only"  # noqa: S105 - a test value

# Class ``__init__`` and function names of the project machinery, as ``module:attribute``.
PROJECT_MACHINERY = (
    "orchestra.kernel.gitops.GitOps.__init__",
    "orchestra.kernel.effects.runner.EffectRunner.__init__",
    "orchestra.kernel.jobs.JobManager.__init__",
    "orchestra.kernel.effects.commander.CommanderFiles.__init__",
    "orchestra.kernel.recovery.record_recovery",
    "orchestra.kernel.effects.runtime.record_recovery",
    "orchestra.kernel.effects.runtime.live_effects",
)


@dataclass(frozen=True, slots=True)
class Env:
    cwd: Path
    config: Path
    state: Path
    clock: ManualClock


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    local = tmp_path / "local"
    cwd = tmp_path / "plain"
    cwd.mkdir()
    local.mkdir()
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("ORCHESTRA_PROJECT", raising=False)
    monkeypatch.chdir(cwd)

    def local_credential(state: Path) -> str:
        state.mkdir(parents=True, exist_ok=True)
        (state / "token").write_text(TOKEN + "\n", encoding="utf-8", newline="\n")
        return TOKEN

    monkeypatch.setattr(server, "load_or_create_token", local_credential)
    config = local / "Orchestra"
    load_policy(config)
    return Env(cwd, config, personal_state_dir(config), ManualClock())


def forbid_project_machinery(monkeypatch: pytest.MonkeyPatch, hits: list[str]) -> None:
    """Replace every project constructor with one that records the call and raises."""
    for target in PROJECT_MACHINERY:

        def blocked(*_args: object, _name: str = target, **_kwargs: object) -> None:
            hits.append(_name)
            raise AssertionError(f"project machinery built in personal mode: {_name}")

        monkeypatch.setattr(target, blocked)


@asynccontextmanager
async def serving(
    env: Env,
    *,
    project: Path | None = None,
    personal: bool = True,
    state_dir: Path | None = None,
) -> AsyncGenerator[tuple[httpx.AsyncClient, KernelInfo]]:
    stop = asyncio.Event()
    ready: asyncio.Future[KernelInfo] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(
        server.run_kernel(
            project,
            config_dir=env.config,
            port=0,
            clock=env.clock,
            stop=stop,
            on_ready=ready.set_result,
            fake_drivers=True,
            personal=personal,
            state_dir=state_dir,
        )
    )
    try:
        done, _ = await asyncio.wait({task, ready}, timeout=20, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            await task  # surface the start-up error
        info = ready.result()
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{info.port}/api/v1",
            headers={"Authorization": f"Bearer {TOKEN}"},
            trust_env=False,
        ) as client:
            yield client, info
    finally:
        stop.set()
        await asyncio.wait_for(task, 20)


async def event_types(client: httpx.AsyncClient) -> list[str]:
    result = await client.get("/events")
    assert result.status_code == 200, result.text
    return [event["type"] for event in result.json()]


async def test_personal_kernel_runs_without_project_machinery(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    hits: list[str] = []
    forbid_project_machinery(monkeypatch, hits)
    before = sorted(env.cwd.rglob("*"))
    async with serving(env) as (client, info):
        assert (await client.get("/health")).json()["ok"] is True
        assert Path(info.project) == env.state.resolve()
        assert (env.state / "kernel.json").is_file()
        assert (env.state / ".orchestra" / "events.jsonl").is_file()
        assert (env.state / "logs" / "kernel.log").is_file()
        # The startup read writes a quota snapshot; a refresh keeps working.
        env.clock.advance(timedelta(seconds=60))
        assert (await client.post("/quota:refresh")).status_code == 200
        async with asyncio.timeout(20):
            while "quota.snapshot" not in await event_types(client):  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        quota = (await client.get("/quota")).json()
        assert quota["vendors"]
        assert (await client.get("/status")).status_code == 200
        assert (await client.get("/project/models")).status_code == 200
    assert hits == []
    assert not (env.state / "kernel.json").exists()  # removed on shutdown
    assert sorted(env.cwd.rglob("*")) == before  # nothing in the working directory


async def test_personal_state_stays_out_of_the_project_inference(env: Env) -> None:
    async with serving(env):
        assert not (env.config / "kernels").exists()
        assert not (env.config / "kernel.json").exists()
        assert not (env.config / "logs").exists()
        with pytest.raises(KernelNotRunningError):
            KernelClient.from_config_dir(env.config)  # the project clients do not find it
        personal = KernelClient.for_personal(env.config)
        assert personal is not None
        personal.close()


async def test_personal_client_finds_the_kernel_and_reports_a_missing_one(env: Env) -> None:
    with pytest.raises(KernelNotRunningError) as missing:
        KernelClient.for_personal(env.config)
    assert "orchestra serve --personal" in missing.value.hint
    async with serving(env) as (_client, info):
        client = await asyncio.to_thread(KernelClient.for_personal, env.config)
        try:
            health = await asyncio.to_thread(client.health)
            assert health.ok
        finally:
            client.close()
        assert info.port > 0


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/missions"),
        ("POST", "/tasks"),
        ("GET", "/tasks/T-0001"),
        ("POST", "/jobs"),
        ("GET", "/jobs"),
        ("POST", "/approvals/A-0001:resolve"),
        ("POST", "/missions/M-0001/seat:claim"),
        ("POST", "/missions/M-0001/repo-init"),
        ("POST", "/skills:install"),
        ("PUT", "/project/autonomy"),
        ("POST", "/utterances"),
        ("POST", "/chat/messages"),
        ("GET", "/tasks/T-0001/diff"),
    ],
)
async def test_project_routes_answer_404_with_a_reason(env: Env, method: str, path: str) -> None:
    async with serving(env) as (client, _info):
        result = await client.request(method, path, json={})
        assert result.status_code in (404, 409), result.text
        body = result.json()
        assert body["code"] == "not_in_personal_kernel"
        assert body["reason"] and body["hint"]


async def test_second_personal_kernel_is_refused(env: Env) -> None:
    async with serving(env):
        with pytest.raises(StoreLockedError):
            async with serving(env):
                pass


async def test_personal_and_project_kernels_run_side_by_side(env: Env, tmp_path: Path) -> None:
    project = tmp_path / "repo"
    project.mkdir()
    async with serving(env, project=project, personal=False) as (proj_client, proj_info):
        async with serving(env) as (pers_client, pers_info):
            assert proj_info.port != pers_info.port
            assert (await proj_client.get("/health")).status_code == 200
            assert (await pers_client.get("/health")).status_code == 200
            assert (await proj_client.get("/missions/M-0001/docs")).status_code != 200
            info_file = kernel_info_path(env.config, project)
            assert info_file.is_file()
            # The project client still picks the project kernel, not the personal one.
            found = await asyncio.to_thread(
                KernelClient.from_config_dir, env.config, project=project
            )
            found.close()
        # The project kernel is unaffected by the personal one stopping.
        assert (await proj_client.get("/health")).status_code == 200
        assert info_file.is_file()


async def test_the_stubs_trip_in_project_mode(
    env: Env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The guard is live: the same stubs make a project kernel fail to start."""
    hits: list[str] = []
    forbid_project_machinery(monkeypatch, hits)
    project = tmp_path / "repo2"
    project.mkdir()
    with pytest.raises(AssertionError, match="project machinery"):
        async with serving(env, project=project, personal=False):
            pass
    assert hits


async def test_personal_state_dir_can_be_overridden(env: Env, tmp_path: Path) -> None:
    other = tmp_path / "elsewhere"
    async with serving(env, state_dir=other):
        assert (other / "kernel.json").is_file()
        assert not env.state.exists()


async def test_personal_needs_no_project_and_project_needs_one(env: Env) -> None:
    with pytest.raises(ValueError, match="no project"):
        await server.run_kernel(env.cwd, config_dir=env.config, personal=True)
    with pytest.raises(ValueError, match="needs a project"):
        await server.run_kernel(None, config_dir=env.config)
    assert list(env.cwd.iterdir()) == []


# ---------------------------------------------------------------------------- T-093 asks

SENTINEL = "SENTINEL-d1-ask-text-4c9b"
MCP_ONE = {"X-Orchestra-Entry": "mcp", "X-Orchestra-Vendor": "claude", "X-Orchestra-Session": "s1"}
MCP_TWO = {"X-Orchestra-Entry": "mcp", "X-Orchestra-Vendor": "claude", "X-Orchestra-Session": "s2"}
MCP_NOBODY = {"X-Orchestra-Entry": "mcp", "X-Orchestra-Vendor": "claude"}


async def stream_text(client: httpx.AsyncClient, until: str) -> str:
    """The SSE frames of ``/stream`` from the start until one names ``until``."""
    frames: list[str] = []
    async with asyncio.timeout(20):
        async with client.stream("GET", "/stream", params={"after": 0}) as response:
            assert response.status_code == 200
            async for line in response.aiter_lines():
                if line.startswith("data: "):
                    frames.append(line)
                    if until in line:
                        break
    return "\n".join(frames)


async def test_the_ask_flow_runs_on_the_personal_kernel_alone(
    env: Env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    hits: list[str] = []
    forbid_project_machinery(monkeypatch, hits)
    work = tmp_path / "work"
    work.mkdir()
    body = {
        "target": "codex",
        "prompt": SENTINEL,
        "cwd": str(work),
        "wait_seconds": 60,
        "host_cwd": str(tmp_path),  # what the MCP proxy adds: its harness's directory (T-106)
    }
    async with serving(env) as (client, _info):
        service = (await client.get("/service")).json()
        assert "ask" in service["capabilities"]
        answer = await client.post("/asks", json=body, headers=MCP_ONE)
        assert answer.status_code == 200, answer.text
        result = answer.json()
        assert result["wait_seconds"] == 55  # longer waits are cut to the limit
        (item,) = result["items"]
        assert item["status"] == "succeeded"
        assert item["answer"] == f"fake answer for {item['id']}"
        assert item["model"]["observed"] == "fake-model"
        again = await client.post(
            "/asks", json={**body, "request_key": result["request_key"]}, headers=MCP_ONE
        )
        assert [i["id"] for i in again.json()["items"]] == [item["id"]]
        quick = await client.post("/asks", json={**body, "wait_seconds": 0}, headers=MCP_ONE)
        assert quick.json()["wait_seconds"] == 0
        assert quick.json()["items"][0]["id"] != item["id"]
        events = (await client.get("/events")).text
        streamed = await stream_text(client, "ask.finished")
        listed = (await client.get("/asks")).json()["items"]
        assert {i["id"] for i in listed} >= {item["id"]}
        running = (await client.get("/service")).json()["running"]  # the quick one may be done
        assert [i["id"] for i in running] in ([], [quick.json()["items"][0]["id"]])
    assert hits == []
    assert SENTINEL not in events
    assert SENTINEL not in streamed
    assert str(work) not in events.replace("\\\\", "\\")
    assert "fake answer" not in events
    assert "ask.accepted" in events


async def test_asks_are_kept_per_mcp_session_and_need_the_token(env: Env, tmp_path: Path) -> None:
    body = {
        "target": "claude",
        "prompt": "hello",
        "cwd": str(tmp_path),
        "wait_seconds": 5,
        "host_cwd": str(tmp_path),
    }
    async with serving(env) as (client, info):
        mine = (await client.post("/asks", json=body, headers=MCP_ONE)).json()["items"][0]
        get = {"id": mine["id"], "wait_seconds": 0}
        own = await client.post("/asks:get", json=get, headers=MCP_ONE)
        assert own.status_code == 200
        assert own.json()["items"][0]["answer"]
        for headers in (MCP_TWO, MCP_NOBODY):
            hidden = await client.post("/asks:get", json=get, headers=headers)
            assert hidden.status_code == 404, hidden.text
            assert "answer" not in hidden.text
        cancel = await client.post(f"/asks/{mine['id']}:cancel", headers=MCP_TWO)
        assert cancel.status_code == 404
        assert (await client.get("/asks", headers=MCP_TWO)).json()["items"] == []
        cli = await client.post("/asks:get", json=get, headers={"X-Orchestra-Entry": "cli"})
        assert cli.status_code == 200
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{info.port}/api/v1", trust_env=False
        ) as anonymous:
            refused = await anonymous.post("/asks:get", json=get)
            assert refused.status_code == 401
            assert (await anonymous.get("/asks")).status_code == 401


async def test_an_mcp_caller_may_name_only_its_own_or_the_configured_folders(
    env: Env, tmp_path: Path
) -> None:
    """``delegates.permissions.extra_dirs`` of config.yaml reaches the ask service (COOP-16)."""
    host = tmp_path / "host"
    extra = tmp_path / "shared"
    other = tmp_path / "other"
    for folder in (host, extra, other):
        folder.mkdir()
    config = env.config / "config.yaml"
    with config.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(f"\ndelegates:\n  permissions:\n    extra_dirs: ['{extra.as_posix()}']\n")
    body = {"target": "claude", "prompt": "hello", "wait_seconds": 0, "host_cwd": str(host)}
    async with serving(env) as (client, _info):
        shared = await client.post("/asks", json={**body, "cwd": str(extra)}, headers=MCP_ONE)
        assert shared.status_code == 200, shared.text
        outside = await client.post("/asks", json={**body, "cwd": str(other)}, headers=MCP_ONE)
        assert outside.status_code == 403, outside.text
        assert "cwd_not_authorized" in outside.text
