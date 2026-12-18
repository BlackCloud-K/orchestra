"""T-093: the Codex driver as the host of personal delegates (fake app-server, no real CLI).

Permissions (``on-request`` + ``workspace-write``, every request refused and recorded), the
recursion mark only in the thread's config, the model from ``thread/read`` after the turn,
``modelNotFound`` and the settings sent again on resume."""

import asyncio
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from pydantic import JsonValue

from codex_support import THREAD, TURN, FakeCodex, collect, fixture, note, running
from orchestra.drivers.base import ErrorEvent, SessionSpec, TurnCompleted, TurnInput
from orchestra.drivers.codex import CodexDriver, CodexDriverError
from orchestra.drivers.codex.approvals import COMMAND_APPROVAL, FILE_CHANGE_APPROVAL
from orchestra.drivers.delegate import DelegateObserver
from orchestra.drivers.delegate_env import DELEGATED_ENV, delegate_env

DELEGATE = {"delegate": True, "block_orchestra_mcp": True}
MARK = delegate_env({"PATH": "x"})


def spec(tmp_path: Path, **kwargs: object) -> SessionSpec:
    values: dict[str, object] = {"task": "Q-1", "model": "gpt-6-luna", "worktree": tmp_path}
    return SessionSpec.model_validate({**values, **kwargs})


def request(request_id: int, method: str, **params: Any) -> dict[str, Any]:
    body = {"threadId": THREAD, "turnId": TURN, "itemId": f"item-{request_id}", **params}
    return {"id": request_id, "method": method, "params": body}


def completed(text: str = "done", status: str = "completed", **turn: Any) -> dict[str, Any]:
    items = [{"type": "agentMessage", "id": "m-1", "text": text}] if text else []
    body = {"id": TURN, "status": status, "items": items, **turn}
    return note("turn/completed", threadId=THREAD, turn=body)


def scenario(
    fake: FakeCodex,
    *,
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    servers: dict[str, Any] | None = None,
) -> None:
    data = fixture("normal_turn")
    fake.add("config/read", result={"config": {"mcp_servers": servers or {}}})
    fake.add("account/rateLimits/read", result=fixture("rate_limits_read")["result"])
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("thread/resume", result=data["thread_start_result"])
    fake.add("thread/read", result={"thread": {"id": THREAD, "model": "gpt-6-luna-observed"}})
    fake.add("turn/start", result=data["turn_start_result"], before=before, after=after)


def replies(fake: FakeCodex, request_id: int) -> list[dict[str, Any]]:
    return [m for m in fake.received() if m.get("id") == request_id and "method" not in m]


async def reply_to(fake: FakeCodex, request_id: int) -> dict[str, Any]:
    for _ in range(400):
        found = replies(fake, request_id)
        if found:
            return found[0]
        await asyncio.sleep(0.05)
    raise AssertionError(f"request {request_id} was never answered")


async def test_a_delegate_thread_asks_on_request_in_its_sandbox_and_hides_orchestra(
    tmp_path: Path,
) -> None:
    fake = FakeCodex(tmp_path)
    servers = {
        "orchestra": {"command": "orchestra", "args": ["mcp", "--harness", "codex"]},
        "github": {"command": "gh", "args": ["mcp"]},
    }
    scenario(fake, before=[], after=[completed()], servers=servers)
    async with running(fake, **DELEGATE) as driver:
        await driver.open(spec(tmp_path, env=MARK))
        (start,) = fake.requests("thread/start")
    params = start["params"]
    assert params["approvalPolicy"] == "on-request"
    assert params["sandbox"] == "workspace-write"
    assert "approvalsReviewer" not in params
    assert params["config"]["mcp_servers"] == {"orchestra": {"enabled": False}}
    assert params["config"]["shell_environment_policy"]["set"][DELEGATED_ENV] == "1"


def pause_mcp_discovery(
    driver: CodexDriver, monkeypatch: pytest.MonkeyPatch
) -> tuple[asyncio.Event, asyncio.Event]:
    reading_config = asyncio.Event()
    finish_config = asyncio.Event()
    read_entries = driver._configured_mcp_entries  # pyright: ignore[reportPrivateUsage]

    async def pause_read() -> Mapping[str, JsonValue]:
        reading_config.set()
        await finish_config.wait()
        return await read_entries()

    monkeypatch.setattr(driver, "_configured_mcp_entries", pause_read)
    return reading_config, finish_config


async def test_concurrent_open_and_resume_wait_for_orchestra_mcp_discovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeCodex(tmp_path)
    orchestra = {"command": "orchestra", "args": ["mcp", "--harness", "codex"]}
    servers = {"orchestra": orchestra, "team-tools": orchestra, "github": {"command": "gh"}}
    fake.add("config/read", result={"config": {"mcp_servers": servers}})
    fake.add("thread/start", result={"thread": {"id": "thread-new"}})
    fake.add("thread/resume", result={"thread": {"id": "thread-existing"}})
    starting_resume = asyncio.Event()

    async with running(fake, **DELEGATE) as driver:
        reading_config, finish_config = pause_mcp_discovery(driver, monkeypatch)

        async def resume() -> None:
            starting_resume.set()
            await driver.resume("thread-existing", spec(tmp_path, task="Q-2", env=MARK))

        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            tasks.create_task(driver.open(spec(tmp_path, env=MARK)))
            await reading_config.wait()
            tasks.create_task(resume())
            await starting_resume.wait()
            finish_config.set()

    assert len(fake.requests("config/read")) == 1
    for method in ("thread/start", "thread/resume"):
        (request,) = fake.requests(method)
        config = request["params"]["config"]
        assert config.get("mcp_servers") == {
            "orchestra": {"enabled": False},
            "team-tools": {"enabled": False},
        }
        assert config["shell_environment_policy"]["set"][DELEGATED_ENV] == "1"


async def test_cancelled_orchestra_mcp_discovery_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeCodex(tmp_path)
    fake.add("config/read", result={"config": {"mcp_servers": {"orchestra": {}}}})
    fake.add("thread/resume", result={"thread": {"id": "thread-existing"}})

    async with running(fake, **DELEGATE) as driver:
        reading_config, finish_config = pause_mcp_discovery(driver, monkeypatch)
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            opening = tasks.create_task(driver.open(spec(tmp_path, env=MARK)))
            await reading_config.wait()
            opening.cancel()
            with pytest.raises(asyncio.CancelledError):
                await opening
            finish_config.set()
            await driver.resume("thread-existing", spec(tmp_path, env=MARK))

    assert not fake.requests("thread/start")
    assert len(fake.requests("config/read")) == 1
    (resume,) = fake.requests("thread/resume")
    assert resume["params"]["config"]["mcp_servers"] == {"orchestra": {"enabled": False}}


async def test_the_mark_stays_in_the_delegate_thread_and_out_of_the_shared_server(
    tmp_path: Path,
) -> None:
    fake = FakeCodex(tmp_path)
    data = fixture("normal_turn")
    fake.add("config/read", result={"config": {"mcp_servers": {}}})
    for thread in ("thread-a", "thread-b"):
        result = {**data["thread_start_result"], "thread": {"id": thread}}
        fake.add("thread/start", times=1, result=result)
    async with running(fake, **DELEGATE) as driver:
        await driver.open(spec(tmp_path, env=MARK))
        await driver.open(spec(tmp_path, task="Q-2"))  # a root thread on the same server
        delegate, root = fake.requests("thread/start")
        server_envs = fake.server_envs()
    assert delegate["params"]["config"]["shell_environment_policy"]["set"][DELEGATED_ENV] == "1"
    assert "shell_environment_policy" not in root["params"].get("config", {})
    assert server_envs
    assert all(DELEGATED_ENV not in env for env in server_envs)


async def test_every_request_is_refused_and_recorded(tmp_path: Path) -> None:
    started = note(
        "item/started",
        threadId=THREAD,
        turnId=TURN,
        item={"type": "fileChange", "id": "item-2", "changes": [{"path": "C:/out/a.txt"}]},
    )
    elicit = request(
        3,
        "mcpServer/elicitation/request",
        serverName="hotnews",
        _meta={"codex_approval_kind": "mcp_tool_call", "tool_name": "get_hot_news"},
    )
    asks = [
        request(1, COMMAND_APPROVAL, command="git push"),
        started,
        request(2, FILE_CHANGE_APPROVAL),
        elicit,
        request(4, "item/permissions/requestApproval"),
    ]
    fake = FakeCodex(tmp_path)
    scenario(fake, before=asks, after=[])
    async with running(fake, **DELEGATE) as driver:
        assert isinstance(driver, DelegateObserver)
        session = await driver.open(spec(tmp_path, env=MARK))
        await driver.send(session, TurnInput(text="go"))
        answers = [await reply_to(fake, n) for n in (1, 2, 3, 4)]
        seen = await driver.observe(session, final=False)
    assert answers[0]["result"] == {"decision": "decline"}
    assert answers[1]["result"] == {"decision": "decline"}
    assert answers[2]["result"] == {"action": "decline"}
    assert answers[3]["error"]["code"] == -32601
    actions = [d.action for d in seen.denied]
    assert actions == [
        "command: git push",
        "file change: C:/out/a.txt",
        "MCP tool: hotnews/get_hot_news",
        "server request: item/permissions/requestApproval",
    ]
    assert all(d.reason for d in seen.denied)


async def test_a_request_of_an_unknown_thread_is_refused_without_a_record(tmp_path: Path) -> None:
    stray = {"id": 7, "method": COMMAND_APPROVAL, "params": {"threadId": "other", "command": "x"}}
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[stray], after=[completed()])
    async with running(fake, **DELEGATE) as driver:
        session = await driver.open(spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        answer = await reply_to(fake, 7)
        seen = await driver.observe(session, final=False)
    assert answer["result"] == {"decision": "decline"}
    assert seen.denied == ()


async def test_the_model_comes_from_thread_read_after_the_turn(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[], after=[completed("the answer")])
    async with running(fake, **DELEGATE) as driver:
        session = await driver.open(spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        early = await driver.observe(session, final=False)
        final = await driver.observe(session, final=True)
    assert isinstance(events[-1], TurnCompleted)
    assert events[-1].text == "the answer"
    assert early.model is None  # the thread/start echo is not taken for the model
    assert final.model == "gpt-6-luna-observed"
    assert fake.requests("thread/read")[0]["params"] == {"threadId": THREAD}


async def test_model_not_found_fails_the_turn_and_is_observed(tmp_path: Path) -> None:
    error = {
        "message": "The 'gpt-nonexistent-9' model is not supported.",
        "codexErrorInfo": "modelNotFound",
    }
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[], after=[completed("", status="failed", error=error)])
    async with running(fake, **DELEGATE) as driver:
        session = await driver.open(spec(tmp_path, model="gpt-nonexistent-9"))
        await driver.send(session, TurnInput(text="go"))
        events = await collect(driver, session, lambda e: isinstance(e, ErrorEvent))
        seen = await driver.observe(session, final=False)
    assert isinstance(events[-1], ErrorEvent)
    assert seen.model_not_found


async def test_model_not_found_in_an_error_notice_is_observed(tmp_path: Path) -> None:
    error = {"message": "not supported", "codexErrorInfo": "modelNotFound"}
    notice = note("error", threadId=THREAD, turnId=TURN, error=error, willRetry=False)
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[], after=[notice])
    async with running(fake, **DELEGATE) as driver:
        session = await driver.open(spec(tmp_path))
        await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, lambda e: isinstance(e, ErrorEvent))
        seen = await driver.observe(session, final=False)
    assert seen.model_not_found


async def test_resume_sends_permissions_sandbox_and_servers_again(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    servers = {"orchestra": {"command": "o"}}
    scenario(fake, before=[], after=[completed()], servers=servers)
    async with running(fake, **DELEGATE) as driver:
        session = await driver.open(spec(tmp_path, env=MARK))
        server = driver._server  # pyright: ignore[reportPrivateUsage]
        assert server is not None
        await server.kill()
        await driver.read_quota()  # boots a new server, which resumes the thread
        await driver.close(session)
        await driver.resume(session.id, spec(tmp_path, env=MARK))
        resumes = fake.requests("thread/resume")
    assert len(resumes) == 2
    for resume in resumes:
        params = resume["params"]
        assert params["approvalPolicy"] == "on-request"
        assert params["sandbox"] == "workspace-write"
        assert params["config"]["mcp_servers"] == {"orchestra": {"enabled": False}}
        assert params["config"]["shell_environment_policy"]["set"][DELEGATED_ENV] == "1"


async def test_an_empty_model_names_none(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    scenario(fake, before=[], after=[completed()])
    async with running(fake, **DELEGATE) as driver:
        session = await driver.open(spec(tmp_path, model=""))
        await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        (start,) = fake.requests("thread/start")
        (turn,) = fake.requests("turn/start")
    assert "model" not in start["params"]
    assert "model" not in turn["params"]


def test_a_driver_is_a_brain_host_or_a_delegate_host() -> None:
    with pytest.raises(ValueError, match="not both"):
        CodexDriver(brain=True, delegate=True)


async def test_closing_one_shared_codex_session_keeps_peer_alive_and_reports_active_turn(
    tmp_path: Path,
) -> None:
    fake = FakeCodex(tmp_path)
    fake.add("config/read", result={"config": {"mcp_servers": {}}})
    fake.add("thread/start", times=1, result={"thread": {"id": "thread-a"}})
    fake.add("thread/start", times=1, result={"thread": {"id": "thread-b"}})
    fake.add("turn/start", where={"threadId": "thread-a"}, result={"turn": {"id": "turn-a"}})
    fake.add("turn/start", where={"threadId": "thread-b"}, result={"turn": {"id": "turn-b"}})
    fake.add("turn/interrupt", result={})
    async with running(fake, **DELEGATE) as driver:
        sess_a = await driver.open(spec(tmp_path, task="Q-1"))
        sess_b = await driver.open(spec(tmp_path, task="Q-2"))
        turn_a = await driver.send(sess_a, TurnInput(text="a"))
        await driver.send(sess_b, TurnInput(text="b"))

        await driver.interrupt(sess_a, turn_a)
        await driver.close(sess_a)

        assert driver.server_pid is not None
        assert (await driver.observe(sess_a, final=True)).turn_active is True

        # Session A's remote turn eventually finishes on the server.
        driver._on_notification(  # pyright: ignore[reportPrivateUsage]
            "turn/completed",
            {
                "threadId": "thread-a",
                "turn": {"id": "turn-a", "status": "interrupted", "items": []},
            },
        )
        assert (await driver.observe(sess_a, final=True)).turn_active is False

        # Session B was never killed and completes normally.
        driver._on_notification(  # pyright: ignore[reportPrivateUsage]
            "turn/completed",
            {
                "threadId": "thread-b",
                "turn": {
                    "id": "turn-b",
                    "status": "completed",
                    "items": [{"type": "agentMessage", "id": "m1", "text": "done-b"}],
                },
            },
        )
        events_b = await collect(driver, sess_b, lambda e: isinstance(e, TurnCompleted))
        assert isinstance(events_b[-1], TurnCompleted)
        assert events_b[-1].text == "done-b"


@pytest.mark.parametrize(
    "bad_result",
    [
        {},
        {"config": "invalid"},
        {"config": {"mcp_servers": ["orchestra"]}},
    ],
)
async def test_malformed_config_read_is_not_treated_as_empty_and_can_retry(
    tmp_path: Path, bad_result: Any
) -> None:
    fake = FakeCodex(tmp_path)
    fake.add("config/read", times=1, result=bad_result)
    fake.add(
        "config/read",
        result={"config": {"mcp_servers": {"orchestra": {"command": "orchestra"}}}},
    )
    fake.add("thread/start", result={"thread": {"id": "thread-ok"}})
    async with running(fake, **DELEGATE) as driver:
        with pytest.raises(CodexDriverError):
            await driver.open(spec(tmp_path, env=MARK))
        session = await driver.open(spec(tmp_path, env=MARK))
        assert session.id == "thread-ok"

    assert len(fake.requests("config/read")) == 2
    (start,) = fake.requests("thread/start")
    assert start["params"]["config"]["mcp_servers"] == {"orchestra": {"enabled": False}}


@pytest.mark.parametrize(
    "empty_result",
    [
        {"config": {}},
        {"config": {"mcp_servers": None}},
        {"config": {"mcp_servers": {}}},
    ],
)
async def test_legitimate_empty_config_read_succeeds_and_caches(
    tmp_path: Path, empty_result: Any
) -> None:
    fake = FakeCodex(tmp_path)
    fake.add("config/read", result=empty_result)
    fake.add("thread/start", times=1, result={"thread": {"id": "thread-1"}})
    fake.add("thread/start", times=1, result={"thread": {"id": "thread-2"}})
    async with running(fake, **DELEGATE) as driver:
        await driver.open(spec(tmp_path, task="Q-1", env=MARK))
        await driver.open(spec(tmp_path, task="Q-2", env=MARK))

    assert len(fake.requests("config/read")) == 1


async def test_server_job_closes_on_boot_failure_and_stop_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import orchestra.drivers.codex.driver as codex_mod  # noqa: PLC0415

    created: list[Any] = []

    class FakeJob:
        def __init__(self) -> None:
            self.closed = 0
            created.append(self)

        def close(self) -> None:
            self.closed += 1

    monkeypatch.setattr(codex_mod, "JobObject", FakeJob)

    async def fail_start(*_args: Any, **_kwargs: Any) -> Any:
        raise OSError("boot failed")

    monkeypatch.setattr(codex_mod.AppServer, "start", fail_start)
    driver = CodexDriver(
        command=FakeCodex(tmp_path).command(),
        delegate=True,
        block_orchestra_mcp=True,
    )
    with pytest.raises(CodexDriverError, match="boot failed"):
        await driver.open(spec(tmp_path))
    assert len(created) == 2
    assert created[1].closed == 1

    class StopErrorServer:
        alive = True
        pid = 1234

        async def request(self, method: str, _params: Any) -> Any:
            if method == "config/read":
                return {"config": {"mcp_servers": {}}}
            return {"thread": {"id": "t-1"}}

        async def stop(self) -> None:
            raise RuntimeError("stop failed")

    async def ok_start(*_args: Any, **_kwargs: Any) -> Any:
        return StopErrorServer()

    monkeypatch.setattr(codex_mod.AppServer, "start", ok_start)
    session = await driver.open(spec(tmp_path))
    with pytest.raises(RuntimeError, match="stop failed"):
        await driver.close(session)
    assert created[2].closed == 1
    await driver.aclose()
    assert created[0].closed == 1


async def test_delegate_server_inherits_sanitized_user_env_without_parent_or_delegated_mark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SENTINEL_MCP_API_KEY", "user-mcp-val")
    monkeypatch.setenv("ORCHESTRA_TASK_TOKEN", "secret-task-token")
    monkeypatch.setenv("CODEX_THREAD_ID", "parent-thread")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "parent-oauth")
    monkeypatch.setenv(DELEGATED_ENV, "1")

    fake = FakeCodex(tmp_path)
    scenario(fake, before=[], after=[completed()])
    async with running(fake, **DELEGATE) as driver:
        await driver.open(spec(tmp_path, env=MARK))
        (start,) = fake.requests("thread/start")
        (server_env,) = fake.server_envs()

    assert server_env.get("SENTINEL_MCP_API_KEY") == "user-mcp-val"
    assert "ORCHESTRA_TASK_TOKEN" not in server_env
    assert "CODEX_THREAD_ID" not in server_env
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in server_env
    assert DELEGATED_ENV not in server_env
    assert start["params"]["config"]["shell_environment_policy"]["set"][DELEGATED_ENV] == "1"

    non_delegate = FakeCodex(tmp_path / "eng")
    (tmp_path / "eng").mkdir()
    scenario(non_delegate, before=[], after=[completed()])
    async with running(non_delegate) as eng_driver:
        await eng_driver.open(spec(tmp_path / "eng"))
        (eng_env,) = non_delegate.server_envs()
    assert "SENTINEL_MCP_API_KEY" not in eng_env
