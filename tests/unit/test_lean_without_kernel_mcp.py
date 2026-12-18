"""Executors run lean before the kernel MCP exists (EXE-08, M2 demo finding)."""

import json
from pathlib import Path

from codex_support import FakeCodex, running
from orchestra.drivers.base import SessionSpec
from orchestra.drivers.claude.launch import KernelMcpServer, LeanMode, mcp_config_text


def test_claude_lean_mode_without_kernel_mcp_allows_no_server() -> None:
    lean = LeanMode()
    assert lean.kernel_mcp is None
    assert json.loads(mcp_config_text(None)) == {"mcpServers": {}}
    kernel = KernelMcpServer(name="orchestra", command="py")
    assert list(json.loads(mcp_config_text(kernel))["mcpServers"]) == ["orchestra"]


async def test_codex_disables_every_user_mcp_server_but_the_kernels(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    servers = {"github": {"command": "gh"}, "notion": {"url": "x"}, "orchestra": {"command": "o"}}
    fake.add("config/read", result={"config": {"mcp_servers": servers}})
    kernel = KernelMcpServer(name="orchestra", command="python", args=("-m", "orc"))
    spec = SessionSpec(task="T-0001", worktree=tmp_path, model="gpt-6-luna")
    async with running(fake, kernel_mcp=kernel, disable_user_mcp=True) as driver:
        session = await driver.open(spec)
        await driver.close(session)
        await driver.resume(session.id, spec)
    assert len(fake.requests("config/read")) == 1  # read once, reused for the resume
    for start in (*fake.requests("thread/start"), *fake.requests("thread/resume")):
        mcp = start["params"]["config"]["mcp_servers"]
        assert mcp["github"] == {"enabled": False}
        assert mcp["notion"] == {"enabled": False}
        assert mcp["orchestra"]["command"] == "python"


async def test_codex_keeps_user_mcp_servers_unless_asked(tmp_path: Path) -> None:
    fake = FakeCodex(tmp_path)
    fake.standard()
    spec = SessionSpec(task="T-0001", worktree=tmp_path, model="gpt-6-luna")
    async with running(fake) as driver:
        await driver.open(spec)
    assert fake.requests("config/read") == []
