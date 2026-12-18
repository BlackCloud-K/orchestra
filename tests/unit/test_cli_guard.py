"""A delegate (ORCHESTRA_DELEGATED=1) starts no new work through Orchestra (COOP-07, T-088)."""

from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli.guard import (
    DISPATCH_COMMANDS,
    DISPATCH_TOOLS,
    dispatch_command,
    is_delegated,
    mcp_refusal,
)
from orchestra.cli.main import app as cli_app
from orchestra.client import KernelClient
from orchestra.drivers.delegate_env import DELEGATED_ENV
from orchestra.mcp.server import McpProxyServer
from orchestra.mcp.tools import TOOLS_BY_NAME
from orchestra.schemas.common import Vendor

DELEGATED = {DELEGATED_ENV: "1"}


@pytest.mark.parametrize(
    ("value", "expected"),
    [("1", True), ("yes", True), ("", False), ("0", False), ("false", False), (" FALSE ", False)],
)
def test_the_mark(value: str, expected: bool) -> None:
    assert is_delegated({DELEGATED_ENV: value}) is expected
    assert not is_delegated({})


def test_dispatch_command_paths() -> None:
    assert dispatch_command(("task", "dispatch")) == "task dispatch"
    assert dispatch_command(("ask", None)) == "ask"
    assert dispatch_command(("task", None)) is None
    assert dispatch_command(("task", "list")) is None
    assert dispatch_command(("status",)) is None


def _invoke(args: list[str], env: dict[str, str]) -> Any:
    return CliRunner().invoke(cli_app, args, env=env)


@pytest.mark.parametrize("path", sorted(p for p in DISPATCH_COMMANDS if p != ("ask",)))
def test_every_dispatch_command_is_refused_with_a_reason_and_next_step(
    path: tuple[str, ...], tmp_path: Path
) -> None:
    result = _invoke([*path, "--config-dir", str(tmp_path), "x"], DELEGATED)
    assert result.exit_code == 1
    assert f"{DELEGATED_ENV}=1" in result.output
    assert f"orchestra {' '.join(path)}" in result.output
    assert "建议" in result.output and "发起方" in result.output


def test_job_start_is_refused_before_the_token_check() -> None:
    result = _invoke(["job", "start", "--name", "b", "--", "echo", "hi"], DELEGATED)
    assert result.exit_code == 1
    assert "orchestra job start" in result.output
    assert "ORCHESTRA_TASK_TOKEN" not in result.output


@pytest.mark.parametrize(
    "args",
    [["--version"], ["task", "--help"], ["mission", "--help"], ["job", "--help"], ["--help"]],
)
def test_read_only_and_help_still_work_in_a_delegate(args: list[str]) -> None:
    result = _invoke(args, DELEGATED)
    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("args", [["task", "list"], ["status"]])
def test_read_only_commands_are_not_refused(args: list[str], tmp_path: Path) -> None:
    result = _invoke([*args, "--config-dir", str(tmp_path)], DELEGATED)
    assert DELEGATED_ENV not in result.output  # fails, if at all, for lack of a kernel


def test_without_the_mark_dispatch_is_not_refused(tmp_path: Path) -> None:
    result = _invoke(["task", "dispatch", "--config-dir", str(tmp_path), "x"], {DELEGATED_ENV: ""})
    assert DELEGATED_ENV not in result.output


def test_every_dispatch_tool_exists_or_is_still_to_come() -> None:
    assert DISPATCH_TOOLS - set(TOOLS_BY_NAME) <= {"ask"}


def _server(env: dict[str, str], calls: list[httpx.Request]) -> McpProxyServer:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500, json={})

    http = httpx.Client(base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler))
    client = KernelClient(http, token="test-token")  # noqa: S106 - a throwaway test value
    return McpProxyServer(Vendor.CLAUDE, client=client, env=env)


def _call(server: McpProxyServer, name: str) -> dict[str, Any]:
    out = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": {"task_id": "T-0001"}},
        }
    )
    assert out is not None
    return out["result"]


@pytest.mark.parametrize("tool", sorted(DISPATCH_TOOLS & set(TOOLS_BY_NAME)))
def test_mcp_dispatch_tools_are_refused_without_reaching_the_kernel(tool: str) -> None:
    calls: list[httpx.Request] = []
    result = _call(_server(DELEGATED, calls), tool)
    assert result["isError"] is True
    text = result["content"][0]["text"]
    assert f"{DELEGATED_ENV}=1" in text and "Hint:" in text
    assert calls == []


def test_mcp_read_only_tools_still_reach_the_kernel() -> None:
    calls: list[httpx.Request] = []
    _call(_server(DELEGATED, calls), "task_get")
    assert calls != []


def test_mcp_refusal_needs_both_the_mark_and_a_dispatch_tool() -> None:
    assert mcp_refusal("task_dispatch", {}) is None
    assert mcp_refusal("task_get", DELEGATED) is None
    assert mcp_refusal("task_dispatch", DELEGATED) is not None
