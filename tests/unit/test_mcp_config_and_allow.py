"""T-084 (B2, B3): MCP servers for the hosted Gemini and the MCP allow list."""

from pathlib import Path

import pytest

from agy_support import FakeAgy, running
from codex_support import FakeCodex
from codex_support import running as codex_running
from orchestra.drivers.agy import AgyDriver, KernelMcpServer, mcp_servers_config
from orchestra.drivers.base import SessionSpec
from orchestra.drivers.codex import KernelMcpServer as CodexKernelMcp
from orchestra.kernel.brain_drivers import brain_policy, build_brain_drivers
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import ConfigError, load_configs
from orchestra.kernel.permissions import (
    PermissionPolicy,
    ToolKind,
    ToolRequest,
    Verdict,
    judge,
    request_from_acp,
    request_from_claude,
)
from orchestra.schemas.config import BrainPermissionsConfig, McpServerSpec
from orchestra.schemas.payloads import ChatMember

from support import dump_yaml, write_default_configs

SESSION = "00000000-0000-4000-8000-0000000000c1"


def make_spec(tmp_path: Path) -> SessionSpec:
    return SessionSpec(task="T-0001", worktree=tmp_path, model="hydrogen")


# ---------------------------------------------------------------------------- B2


def test_extra_servers_follow_the_kernel_server_in_the_list() -> None:
    kernel = KernelMcpServer(name="orchestra", command="python")
    extra = KernelMcpServer(name="notes", command="npx", args=("-y", "n"), env={"K": "v"})
    config = mcp_servers_config(kernel, (extra,))
    assert [entry["name"] for entry in config] == ["orchestra", "notes"]  # type: ignore[index]  # entries are dicts
    assert config[1] == {
        "name": "notes",
        "command": "npx",
        "args": ["-y", "n"],
        "env": [{"name": "K", "value": "v"}],
    }


async def test_the_hosted_gemini_gets_the_configured_servers_on_new_and_load(
    tmp_path: Path,
) -> None:
    fake = FakeAgy(tmp_path)
    extra = KernelMcpServer(name="notes", command="npx", args=("-y", "n"))
    kernel = KernelMcpServer(name="orchestra", command="python")
    async with running(fake, tmp_path, kernel_mcp=kernel, extra_mcp=(extra,)) as driver:
        s = await driver.open(make_spec(tmp_path))
        news = fake.methods("session/new", expect=1)
        names = [e["name"] for e in news[0]["params"]["mcpServers"]]
        assert names == ["orchestra", "notes"]
        await driver.close(s)
        await driver.resume(SESSION, make_spec(tmp_path))
        loads = fake.methods("session/load", expect=1)
        assert loads[0]["params"]["mcpServers"] == news[0]["params"]["mcpServers"]


async def test_a_bare_gemini_session_gets_no_extra_server(tmp_path: Path) -> None:
    fake = FakeAgy(tmp_path)
    extra = KernelMcpServer(name="notes", command="npx")
    async with running(fake, tmp_path, extra_mcp=(extra,)) as driver:
        spec = SessionSpec(task="T-0001", worktree=tmp_path, model="hydrogen", bare=True)
        await driver.open(spec)
        assert fake.methods("session/new", expect=1)[0]["params"]["mcpServers"] == []


async def test_build_brain_drivers_hands_the_configured_servers_to_gemini(tmp_path: Path) -> None:
    drivers = build_brain_drivers(
        tmp_path / "state",
        tmp_path / "cfg",
        ManualClock(),
        project_root=tmp_path,
        command="orchestra",
        gemini_mcp_servers=(McpServerSpec(name="notes", command="npx", args=("-y",)),),
    )
    gemini = drivers[ChatMember.GEMINI]
    assert isinstance(gemini, AgyDriver)
    extra = gemini._extra_mcp  # pyright: ignore[reportPrivateUsage]
    assert [s.name for s in extra] == ["notes"]


def test_config_reads_gemini_mcp_servers_and_defaults_to_none(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    assert load_configs(tmp_path).global_config.chat.gemini_mcp_servers == ()
    global_data["chat"]["gemini_mcp_servers"] = [
        {"name": "notes", "command": "npx", "args": ["-y", "n"], "env": {"A": "b"}}
    ]
    dump_yaml(tmp_path / "config.yaml", global_data)
    (server,) = load_configs(tmp_path).global_config.chat.gemini_mcp_servers
    assert (server.name, server.args, server.env) == ("notes", ("-y", "n"), {"A": "b"})


@pytest.mark.parametrize(
    ("servers", "why"),
    [
        ([{"name": "orchestra", "command": "x"}], "kernel's own server"),
        ([{"name": "Orchestra", "command": "x"}], "kernel's own server"),
        (
            [{"name": "a", "command": "x"}, {"name": "A", "command": "y"}],
            "twice",
        ),
    ],
)
def test_a_reserved_or_repeated_server_name_is_refused(
    tmp_path: Path, servers: list[dict[str, str]], why: str
) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["chat"]["gemini_mcp_servers"] = servers
    dump_yaml(tmp_path / "config.yaml", global_data)
    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)
    assert any(
        why in i.reason and "chat.gemini_mcp_servers" in i.reason for i in exc_info.value.issues
    )


# ---------------------------------------------------------------------------- B3

POLICY = PermissionPolicy(
    project="D:/Programs/proj",
    state_dir="C:/Users/Ann/AppData/Local/Orchestra",
    allow_mcp_servers=("My Notes", "github"),
)


def test_a_listed_server_is_allowed_for_claude_whatever_the_case_or_punctuation() -> None:
    for tool in ("mcp__my_notes__add", "mcp__MY_NOTES__add", "mcp__github__create_issue"):
        verdict = judge(request_from_claude(tool, {}), POLICY)
        assert verdict.verdict is Verdict.ALLOW
        assert verdict.refined  # Claude Code asked on its own; this rule overrules it
    assert judge(request_from_claude("mcp__slack__post", {}), POLICY).verdict is Verdict.ASK


def test_a_listed_server_is_allowed_for_agy_by_server_name() -> None:
    def acp(server: str) -> ToolRequest:
        return request_from_acp(
            {"toolCall": {"name": "call_mcp_tool", "rawInput": {"ServerName": server}}}
        )

    assert judge(acp("My Notes"), POLICY).verdict is Verdict.ALLOW
    assert judge(acp("GitHub"), POLICY).verdict is Verdict.ALLOW
    assert judge(acp("slack"), POLICY).verdict is Verdict.ASK


def test_the_default_policy_asks_about_every_other_server() -> None:
    plain = PermissionPolicy(project="D:/p", state_dir="C:/s")
    assert judge(request_from_claude("mcp__github__x", {}), plain).verdict is Verdict.ASK
    assert BrainPermissionsConfig().allow_mcp_servers == ()


def test_the_list_does_not_open_the_forbidden_paths() -> None:
    state = ToolRequest("Read", ToolKind.READ, paths=("D:/Programs/proj/.orchestra/events.jsonl",))
    assert judge(state, POLICY).verdict is Verdict.DENY
    shell = ToolRequest("Bash", ToolKind.EXECUTE, command="cat .orchestra/events.jsonl")
    assert judge(shell, POLICY).verdict is Verdict.DENY


def test_brain_policy_carries_the_configured_list() -> None:
    config = BrainPermissionsConfig(allow_mcp_servers=("x",))
    policy = brain_policy(Path("D:/p"), Path("C:/s"), config)
    assert policy.allow_mcp_servers == ("x",)


async def test_codex_pre_approves_the_listed_servers_of_the_users_config(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    servers = {"my-notes": {"command": "n"}, "other": {"command": "o"}, "orchestra": {}}
    fake.add("config/read", result={"config": {"mcp_servers": servers}})
    spec = SessionSpec(task="T-0001", worktree=tmp_path, model="gpt-6-luna")
    kernel = CodexKernelMcp(name="orchestra", command="python")
    async with codex_running(
        fake, brain=True, kernel_mcp=kernel, approve_mcp=("My Notes", "orchestra")
    ) as driver:
        await driver.open(spec)
    (start,) = fake.requests("thread/start")
    mcp = start["params"]["config"]["mcp_servers"]
    assert mcp["my-notes"] == {"default_tools_approval_mode": "approve"}
    assert "other" not in mcp
    assert mcp["orchestra"]["command"] == "python"
