"""The brain's orchestra tools are in the prompt from the first turn (T-045, part 2).

Claude Code defers MCP tools behind its ``ToolSearch`` tool by default: before a brain may call
an orchestra tool it spends a model turn loading it. The MCP config entry of a server may say
``"alwaysLoad": true`` (documented by the Claude Code 2.1.339 binary: "all tools from this server
are always included in the prompt and never deferred behind tool search"). Orchestra writes that
into the config file it generates for a hosted Claude brain, and nowhere else.
"""

import json
from pathlib import Path
from typing import cast

from orchestra.drivers.agy import mcp_servers_config
from orchestra.drivers.claude.launch import KernelMcpServer, mcp_config_text
from orchestra.kernel.brain_drivers import claude_lean, kernel_mcp_for
from orchestra.schemas.common import Vendor


def servers(text: str) -> dict[str, dict[str, object]]:
    found = json.loads(text)["mcpServers"]
    assert isinstance(found, dict)
    return cast("dict[str, dict[str, object]]", found)


def test_the_hosted_claude_brain_loads_its_orchestra_tools_up_front() -> None:
    mcp = kernel_mcp_for(Vendor.CLAUDE, "orchestra", Path("cfg"))
    assert mcp.always_load is True
    entry = servers(mcp_config_text(mcp))["orchestra"]
    assert entry["alwaysLoad"] is True
    lean = claude_lean(
        mcp, project_root=Path("p"), worktree_root=Path("wt"), state_dir=Path("state")
    )
    assert lean.kernel_mcp is mcp


def test_other_sessions_keep_the_default_config() -> None:
    plain = KernelMcpServer(name="orchestra", command="orchestra", args=("mcp",))
    assert plain.always_load is False
    assert "alwaysLoad" not in servers(mcp_config_text(plain))["orchestra"]
    assert "alwaysLoad" not in json.dumps(mcp_servers_config(plain))


def test_the_agy_brain_config_is_not_changed() -> None:
    mcp = kernel_mcp_for(Vendor.AGY, "orchestra", Path("cfg"))
    assert mcp.always_load is False
    assert "alwaysLoad" not in json.dumps(mcp_servers_config(mcp))
