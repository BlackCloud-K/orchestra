"""T-105 (COOP-16): the three delegate drivers apply the pre-authorization on every open and
resume (fake CLIs and a fake app-server; no real vendor CLI, no user home)."""

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from agy_support import FakeAgy
from agy_support import make_spec as agy_spec
from agy_support import running as agy_running
from claude_support import FakeClaude, collect, make_spec
from claude_support import fixture as claude_fixture
from claude_support import running as claude_running
from codex_support import THREAD, FakeCodex, fixture
from codex_support import running as codex_running
from orchestra.drivers.agy import AgyDriver
from orchestra.drivers.base import SessionSpec, TurnCompleted, TurnInput
from orchestra.drivers.claude import ClaudeDriver
from orchestra.drivers.claude.launch import LeanMode
from orchestra.drivers.codex import CodexDriver, CodexDriverError
from orchestra.drivers.delegate_env import delegate_env
from orchestra.drivers.preauth import DelegateGrant, delegate_grant
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.effects.personal import build_delegate_drivers
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import DelegatePermissionsConfig, PreauthLevel

MARK = delegate_env({"PATH": "x"})


def make_grant(tmp_path: Path, level: PreauthLevel = "extended", **kwargs: Any) -> DelegateGrant:
    config = DelegatePermissionsConfig.model_validate(
        {
            "level": level,
            "extra_dirs": [str(tmp_path / "extra")],
            "mcp_tools": ["github/get_issue"],
            **kwargs,
        }
    )
    return delegate_grant(config, home=tmp_path / "home", orchestra_dirs=(tmp_path / "state",))


def flag_values(argv: list[str], flag: str) -> list[str]:
    return [argv[i + 1] for i, word in enumerate(argv) if word == flag]


# ---------------------------------------------------------------------------- Claude

CLAUDE_DELEGATE: dict[str, Any] = {
    "skip_permissions": False,
    "permission_prompts": "none",
    "blocked_mcp_servers": ("orchestra",),
}


def claude_turn() -> list[dict[str, Any]]:
    data = claude_fixture("normal_turn")
    return [data["init"], data["text"], data["result"]]


async def test_claude_open_and_resume_pass_the_same_settings(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard(claude_turn())
    grant = make_grant(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    async with claude_running(fake, tmp_path, grant=grant, **CLAUDE_DELEGATE) as driver:
        session = await driver.open(make_spec(work, task="Q-1", env=MARK))
        await driver.send(session, TurnInput(text="go"))
        await collect(driver, session, lambda e: isinstance(e, TurnCompleted))
        await driver.close(session)
        file = tmp_path / "runtime" / session.id / "preauth.json"
        file.write_text("{}", encoding="utf-8")  # a stale file is rewritten on resume
        again = await driver.resume(session.id, make_spec(work, task="Q-1", env=MARK))
        await driver.send(again, TurnInput(text="more"))
        await collect(driver, again, lambda e: isinstance(e, TurnCompleted))
        argvs = fake.argvs(expect=2)
    settings = json.loads(file.read_text(encoding="utf-8"))
    allow = settings["permissions"]["allow"]
    assert "Bash" in allow
    assert any(rule.startswith("Write(//") and rule.endswith("/work/**)") for rule in allow)
    assert settings["permissions"]["additionalDirectories"] == [str(tmp_path / "extra")]
    assert "Bash(git push:*)" in settings["permissions"]["deny"]
    assert "--resume" in argvs[1]
    for argv in argvs:
        assert flag_values(argv, "--settings") == [str(file)]
        assert flag_values(argv, "--add-dir") == [str(tmp_path / "extra")]
        assert flag_values(argv, "--permission-prompts") == ["none"]
        assert "mcp__orchestra__*" in argv
        assert "--dangerously-skip-permissions" not in argv


async def test_claude_off_or_no_grant_passes_no_settings(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard(claude_turn())
    grant = make_grant(tmp_path, "off")
    async with claude_running(fake, tmp_path, grant=grant, **CLAUDE_DELEGATE) as driver:
        await driver.open(make_spec(tmp_path, task="Q-1"))
        (argv,) = fake.argvs()
    assert "--settings" not in argv
    assert "--add-dir" not in argv
    assert not list((tmp_path / "runtime").rglob("preauth.json"))


async def test_a_bare_claude_session_gets_no_grant(tmp_path: Path) -> None:
    fake = FakeClaude(tmp_path)
    fake.standard(claude_turn())
    grant = make_grant(tmp_path)
    async with claude_running(fake, tmp_path, grant=grant, **CLAUDE_DELEGATE) as driver:
        await driver.open(make_spec(tmp_path, task="Q-1", bare=True))
        (argv,) = fake.argvs()
    assert "--add-dir" not in argv
    assert not list((tmp_path / "runtime").rglob("preauth.json"))


def test_claude_grant_and_lean_mode_do_not_mix(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="lean"):
        ClaudeDriver(lean=LeanMode(), grant=make_grant(tmp_path))


# ---------------------------------------------------------------------------- Codex

CODEX_DELEGATE: dict[str, Any] = {"delegate": True, "block_orchestra_mcp": True}


def codex_scenario(fake: FakeCodex, config: dict[str, Any]) -> None:
    data = fixture("normal_turn")
    fake.add("config/read", result={"config": config})
    fake.add("thread/start", result=data["thread_start_result"])
    fake.add("thread/resume", result=data["thread_start_result"])
    fake.add("account/rateLimits/read", result=fixture("rate_limits_read")["result"])
    fake.add("turn/start", result=data["turn_start_result"], after=[])


def codex_spec(tmp_path: Path, **kwargs: Any) -> SessionSpec:
    values: dict[str, Any] = {"task": "Q-1", "model": "gpt-6-luna", "worktree": tmp_path}
    return SessionSpec.model_validate({**values, "env": MARK, **kwargs})


async def test_codex_open_resume_and_restart_send_the_same_grant(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    servers = {"orchestra": {"command": "orchestra"}, "github": {"command": "gh"}}
    codex_scenario(fake, {"mcp_servers": servers})
    grant = make_grant(tmp_path)
    async with codex_running(fake, grant=grant, **CODEX_DELEGATE) as driver:
        session = await driver.open(codex_spec(tmp_path, network=True))
        await driver.send(session, TurnInput(text="go"))
        server = driver._server  # pyright: ignore[reportPrivateUsage] - restart the fake
        assert server is not None
        await server.kill()
        await driver.read_quota()  # a new server resumes the open thread
        await driver.close(session)
        await driver.resume(session.id, codex_spec(tmp_path))
        (start,) = fake.requests("thread/start")
        resumes = fake.requests("thread/resume")
        (turn,) = fake.requests("turn/start")
        reads = fake.requests("config/read")
    assert len(resumes) == 2
    # One read switches the Orchestra servers off; the grant reads again for each thread the
    # caller opens or resumes (the user's limits may have changed). The restart resumes the
    # open thread with the grant it was opened with.
    assert len(reads) == 3
    for params in (start["params"], *(r["params"] for r in resumes)):
        assert params["approvalPolicy"] == "on-request"
        assert params["sandbox"] == "workspace-write"
        assert params["approvalsReviewer"] == "user"
        config = params["config"]
        assert config["sandbox_workspace_write"] == {
            "writable_roots": [str(tmp_path / "extra")],
            "network_access": True,
        }
        assert config["mcp_servers"] == {
            "orchestra": {"enabled": False},
            "github": {"tools": {"get_issue": {"approval_mode": "approve"}}},
        }
        assert config["shell_environment_policy"]["set"] == dict(MARK)
    assert "cwd" not in turn["params"]
    assert "sandboxPolicy" not in turn["params"]  # spec.network cannot widen the thread
    assert resumes[-1]["params"]["threadId"] == THREAD


async def test_codex_keeps_the_users_stricter_settings(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    codex_scenario(
        fake,
        {
            "sandbox_mode": "read-only",
            "approval_policy": "untrusted",
            "mcp_servers": {"github": {"default_tools_approval_mode": "prompt"}},
        },
    )
    async with codex_running(fake, grant=make_grant(tmp_path), **CODEX_DELEGATE) as driver:
        await driver.open(codex_spec(tmp_path))
        (start,) = fake.requests("thread/start")
    params = start["params"]
    assert params["sandbox"] == "read-only"
    assert "approvalPolicy" not in params
    assert params["approvalsReviewer"] == "user"
    assert "sandbox_workspace_write" not in params["config"]
    assert "github" not in params["config"].get("mcp_servers", {})


async def test_codex_refuses_a_thread_when_the_user_config_cannot_be_judged(
    tmp_path: Path,
) -> None:
    fake = FakeCodex(tmp_path)
    codex_scenario(fake, {"sandbox_workspace_write": "everything"})
    async with codex_running(fake, grant=make_grant(tmp_path), **CODEX_DELEGATE) as driver:
        with pytest.raises(CodexDriverError, match=r"config\.toml"):
            await driver.open(codex_spec(tmp_path))
        assert fake.requests("thread/start") == []


async def test_codex_off_starts_threads_as_before(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    codex_scenario(fake, {"mcp_servers": {"orchestra": {"command": "o"}}})
    grant = make_grant(tmp_path, "off")
    async with codex_running(fake, grant=grant, **CODEX_DELEGATE) as driver:
        await driver.open(codex_spec(tmp_path))
        (start,) = fake.requests("thread/start")
    params = start["params"]
    assert "approvalsReviewer" not in params
    assert set(params["config"]) == {"mcp_servers", "shell_environment_policy"}


def test_a_codex_grant_needs_a_delegate_driver(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="delegate"):
        CodexDriver(grant=make_grant(tmp_path))


# ---------------------------------------------------------------------------- agy

AGY_DELEGATE: dict[str, Any] = {"delegate": True, "skip_permissions": False}


def agy_paths(tmp_path: Path) -> dict[str, Any]:
    home = tmp_path / "home" / ".gemini"
    return {
        "app_data_dir": tmp_path / "state" / "delegates" / "agy" / "app",
        "gemini_home": home,
        "user_settings_file": home / "antigravity-cli" / "settings.json",
    }


async def test_agy_open_and_resume_pass_the_same_app_data_dir(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    paths = agy_paths(tmp_path)
    user_file: Path = paths["user_settings_file"]
    user_file.parent.mkdir(parents=True)
    user_file.write_text(
        json.dumps({"permissions": {"deny": ["command(curl evil)"], "ask": ["mcp(x/y)"]}}),
        encoding="utf-8",
    )
    work = tmp_path / "work"
    work.mkdir()
    kwargs = {**AGY_DELEGATE, **paths, "grant": make_grant(tmp_path)}
    async with agy_running(fake, tmp_path, **kwargs) as driver:
        session = await driver.open(agy_spec(work, task="Q-1", model="", effort=None, env=MARK))
        await driver.close(session)
        await driver.resume(session.id, agy_spec(work, task="Q-2", model="", effort=None))
        argvs = fake.acp_argvs(expect=2)
    settings_file = paths["app_data_dir"] / "settings.json"
    settings = json.loads(settings_file.read_text(encoding="utf-8"))
    permissions = settings["permissions"]
    assert permissions["deny"][0] == "command(curl evil)"
    assert permissions["ask"] == ["mcp(x/y)"]
    assert "mcp(orchestra/*)" in permissions["deny"]
    assert f"write_file({work.as_posix()})" in permissions["allow"]
    assert r"command(regex:[\s\S]*)" in permissions["allow"]
    assert not list(settings_file.parent.glob("*.tmp"))
    for argv in argvs:
        assert flag_values(argv, "--app-data-dir") == ["../../state/delegates/agy/app"]
        assert flag_values(argv, "--add-dir") == [str(tmp_path / "extra")]
        assert "--gemini_dir" not in argv
    assert json.loads(user_file.read_text(encoding="utf-8"))["permissions"]["deny"] == [
        "command(curl evil)"
    ]
    (load,) = fake.methods("session/load")
    assert load["params"]["cwd"] == str(work)


async def test_agy_falls_back_to_its_own_settings_when_the_dir_is_not_relative(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeAgy(tmp_path)
    paths = {**agy_paths(tmp_path), "gemini_home": Path("Q:/elsewhere/.gemini")}
    kwargs = {**AGY_DELEGATE, **paths, "grant": make_grant(tmp_path)}
    with caplog.at_level(logging.WARNING, logger="orchestra.drivers.agy.driver"):
        async with agy_running(fake, tmp_path, **kwargs) as driver:
            await driver.open(agy_spec(tmp_path, task="Q-1", model="", effort=None))
            (argv,) = fake.acp_argvs()
    assert "--app-data-dir" not in argv
    assert flag_values(argv, "--add-dir") == [str(tmp_path / "extra")]
    assert not (paths["app_data_dir"] / "settings.json").exists()
    assert "cannot be written relative" in caplog.text


async def test_agy_falls_back_when_the_user_settings_cannot_be_read(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeAgy(tmp_path)
    paths = agy_paths(tmp_path)
    user_file: Path = paths["user_settings_file"]
    user_file.parent.mkdir(parents=True)
    user_file.write_text("{not json", encoding="utf-8")
    kwargs = {**AGY_DELEGATE, **paths, "grant": make_grant(tmp_path)}
    with caplog.at_level(logging.WARNING, logger="orchestra.drivers.agy.driver"):
        async with agy_running(fake, tmp_path, **kwargs) as driver:
            await driver.open(agy_spec(tmp_path, task="Q-1", model="", effort=None))
            (argv,) = fake.acp_argvs()
    assert "--app-data-dir" not in argv
    assert "valid JSON" in caplog.text


async def test_agy_off_adds_no_flag(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    kwargs = {**AGY_DELEGATE, **agy_paths(tmp_path), "grant": make_grant(tmp_path, "off")}
    async with agy_running(fake, tmp_path, **kwargs) as driver:
        await driver.open(agy_spec(tmp_path, task="Q-1", model="", effort=None))
        (argv,) = fake.acp_argvs()
    assert "--app-data-dir" not in argv
    assert "--add-dir" not in argv


def test_an_agy_grant_needs_a_delegate_driver(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="delegate"):
        AgyDriver(gemini_root=tmp_path, grant=make_grant(tmp_path))


# ---------------------------------------------------------------------------- wiring


def test_the_delegate_drivers_carry_the_grant_and_start_nothing(tmp_path: Path) -> None:
    state = tmp_path / "state"
    permissions = DelegatePermissionsConfig(level="basic")
    drivers = build_delegate_drivers(
        state,
        ManualClock(),
        {Vendor.CODEX: None, Vendor.CLAUDE: None, Vendor.AGY: None},
        permissions=permissions,
        home=tmp_path / "home",
        orchestra_dirs=(state,),
    )
    agy = drivers[Vendor.AGY]
    codex = drivers[Vendor.CODEX]
    claude = drivers[Vendor.CLAUDE]
    assert isinstance(agy, AgyDriver)
    assert isinstance(codex, CodexDriver)
    assert isinstance(claude, ClaudeDriver)
    # The settings have no getters: the private attributes are read directly.
    agy_grant = agy._grant  # pyright: ignore[reportPrivateUsage]
    assert agy_grant is not None
    assert agy_grant.level == "basic"
    assert state in agy_grant.protected_dirs
    assert tmp_path / "home" / ".claude" in agy_grant.protected_dirs
    assert agy._app_data_dir == state / "delegates" / "agy" / "app"  # pyright: ignore[reportPrivateUsage]
    assert agy._gemini_home == tmp_path / "home" / ".gemini"  # pyright: ignore[reportPrivateUsage]
    assert codex._grant == agy_grant  # pyright: ignore[reportPrivateUsage]
    assert claude._grant == agy_grant  # pyright: ignore[reportPrivateUsage]
    assert not state.exists()
    assert not (tmp_path / "home").exists()


def test_without_permissions_the_delegate_drivers_have_no_grant(tmp_path: Path) -> None:
    drivers = build_delegate_drivers(
        tmp_path, ManualClock(), {Vendor.CODEX: None, Vendor.CLAUDE: None, Vendor.AGY: None}
    )
    agy, codex, claude = drivers[Vendor.AGY], drivers[Vendor.CODEX], drivers[Vendor.CLAUDE]
    assert isinstance(agy, AgyDriver)
    assert isinstance(codex, CodexDriver)
    assert isinstance(claude, ClaudeDriver)
    assert agy._grant is None  # pyright: ignore[reportPrivateUsage]
    assert codex._grant is None  # pyright: ignore[reportPrivateUsage]
    assert claude._grant is None  # pyright: ignore[reportPrivateUsage]
