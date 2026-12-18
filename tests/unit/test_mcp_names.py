"""Which MCP servers are Orchestra's, and the patterns that hide them (T-088, COOP-07)."""

import pytest

from orchestra.drivers.mcp_names import (
    claude_disallowed_tools,
    is_orchestra_name,
    is_orchestra_server,
    orchestra_servers,
    runs_orchestra_mcp,
    same_server_name,
)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("orchestra", True),
        ("Orchestra", True),
        ("ORCHESTRA", True),
        ("orchestra-dev", True),
        ("Orchestra_Local", True),
        ("orchestra.test", True),
        ("orchestrator", False),
        ("my-orchestra", False),
        ("github", False),
        ("", False),
    ],
)
def test_orchestra_names(name: str, expected: bool) -> None:
    assert is_orchestra_name(name) is expected


@pytest.mark.parametrize(
    ("command", "args", "expected"),
    [
        ("orchestra", ("mcp", "--harness", "codex"), True),
        ("C:\\Program Files\\Orchestra\\orchestra.exe", ("mcp",), True),
        ("uv", ("run", "orchestra", "mcp"), True),
        ("python", ("-m", "orchestra", "MCP"), True),
        ("cmd", ("/c", '"orchestra mcp --harness claude"'), True),
        ("orchestra", ("serve",), False),
        ("gh", ("mcp", "orchestra"), False),
        ("node", ("server.js", "--token", "s3cret"), False),
        (None, (), False),
    ],
)
def test_orchestra_command_lines(
    command: str | None, args: tuple[str, ...], expected: bool
) -> None:
    assert runs_orchestra_mcp(command, args) is expected


def test_a_server_is_orchestras_by_name_or_by_command() -> None:
    assert is_orchestra_server("relay", "orchestra", ("mcp",))
    assert is_orchestra_server("Orchestra-Dev", "uv", ("run", "x"))
    assert not is_orchestra_server("github", "gh", ("mcp",))


def test_orchestra_servers_picks_names_from_a_config_mapping_only() -> None:
    secret = "do-not-return-me"  # noqa: S105 - a throwaway test value
    servers: dict[str, object] = {
        "orchestra": {"command": "orchestra", "args": ["mcp"]},
        "relay": {"command": "orchestra", "args": ["mcp", "--token", secret]},
        "Orchestra-Dev": {"url": "https://example.invalid"},
        "github": {"command": "gh", "args": ["mcp", "--token", secret]},
        "odd": "not an object",
        "args-not-a-list": {"command": "orchestra", "args": 3},
    }
    found = orchestra_servers(servers)
    assert found == ("orchestra", "relay", "Orchestra-Dev")
    assert secret not in repr(found)


def test_claude_patterns_for_plain_and_plugin_names() -> None:
    assert claude_disallowed_tools(["Orchestra", "orchestra", "plugin:orchestra:orchestra"]) == (
        "mcp__orchestra__*",
        "mcp__plugin_orchestra_*",
        "mcp__plugin_orchestra_orchestra__*",
    )
    assert claude_disallowed_tools(["orchestra-dev"]) == (
        "mcp__orchestra_dev__*",
        "mcp__plugin_orchestra_dev_*",
    )
    assert claude_disallowed_tools([]) == ()


def test_same_server_name_compares_like_tool_names() -> None:
    assert same_server_name(["github", "orchestra", "Orchestra"]) == ("orchestra", "Orchestra")
    assert same_server_name(["a-b", "a_b"]) == ("a-b", "a_b")
    assert same_server_name(["github", "orchestra"]) is None
