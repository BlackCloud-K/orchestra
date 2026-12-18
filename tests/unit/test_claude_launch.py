"""Claude launch helpers: command line, MCP config and executable lookup (EXE-03, EXE-07/08)."""

import json
from pathlib import Path

import pytest

from claude_support import make_spec
from orchestra.drivers.claude import (
    ClaudeNotFoundError,
    KernelMcpServer,
    LeanMode,
    build_argv,
    locate_claude,
)
from orchestra.drivers.claude.launch import mcp_config_text, quota_argv

EXE = ("claude",)
SID = "00000000-0000-4000-8000-000000000001"
BASE = [
    "claude",
    "--input-format",
    "stream-json",
    "--output-format",
    "stream-json",
    "--verbose",
    "--model",
    "haiku",
]


def argv(
    tmp_path: Path,
    *,
    bare: bool = False,
    effort: str | None = None,
    resume: bool = False,
    contract_file: Path | None = None,
    mcp_file: Path | None = None,
    lean: LeanMode | None = None,
    skip_permissions: bool = True,
) -> list[str]:
    return build_argv(
        EXE,
        spec=make_spec(tmp_path, effort=effort, bare=bare),
        session_id=SID,
        resume=resume,
        contract_file=contract_file,
        mcp_file=mcp_file,
        lean=lean,
        skip_permissions=skip_permissions,
    )


def test_new_session_flags(tmp_path: Path) -> None:
    contract = tmp_path / "contract.md"
    result = argv(tmp_path, effort="low", contract_file=contract)
    assert result == [
        *BASE,
        "--effort",
        "low",
        "--session-id",
        SID,
        "--append-system-prompt-file",
        str(contract),
        "--dangerously-skip-permissions",
    ]


def test_resume_replaces_session_id_and_optional_flags_are_omitted(tmp_path: Path) -> None:
    result = argv(tmp_path, resume=True, skip_permissions=False)
    assert result == [*BASE, "--resume", SID]


def test_lean_mode_adds_strict_mcp_flags_then_extra_args(tmp_path: Path) -> None:
    mcp_file = tmp_path / "mcp.json"
    lean = LeanMode(
        kernel_mcp=KernelMcpServer(command="python"), extra_args=("--disable-slash-commands",)
    )
    result = argv(tmp_path, lean=lean, mcp_file=mcp_file)
    tail = result[-4:]
    assert tail == [
        "--strict-mcp-config",
        "--mcp-config",
        str(mcp_file),
        "--disable-slash-commands",
    ]


def test_lean_mode_default_extra_args_disable_user_skills_and_plugins() -> None:
    assert LeanMode(kernel_mcp=KernelMcpServer(command="python")).extra_args == (
        "--disable-slash-commands",
        "--setting-sources",
        "project,local",
    )


def test_lean_mode_needs_the_mcp_file(tmp_path: Path) -> None:
    lean = LeanMode(kernel_mcp=KernelMcpServer(command="python"))
    with pytest.raises(ValueError, match="mcp_file"):
        argv(tmp_path, lean=lean)


def test_mcp_config_contains_only_the_kernel_server() -> None:
    server = KernelMcpServer(name="orc", command="py", args=("a", "b"), env={"K": "v"})
    data = json.loads(mcp_config_text(server))
    assert data == {"mcpServers": {"orc": {"command": "py", "args": ["a", "b"], "env": {"K": "v"}}}}
    bare = json.loads(mcp_config_text(KernelMcpServer(command="py")))
    assert bare["mcpServers"]["orchestra"] == {"command": "py", "args": []}


def test_quota_process_has_no_model_or_session_flags() -> None:
    assert quota_argv(EXE) == [
        "claude",
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--verbose",
    ]


def test_locate_prefers_path(tmp_path: Path) -> None:
    command = locate_claude(lambda _name: "C:/tools/claude.exe", home=tmp_path)
    assert command.argv == ("C:/tools/claude.exe",)


def test_locate_falls_back_to_the_native_install_dir(tmp_path: Path) -> None:
    exe = tmp_path / ".local" / "bin" / "claude.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    assert locate_claude(lambda _name: None, home=tmp_path).argv == (str(exe),)


def test_locate_failure_explains_cause_and_next_step(tmp_path: Path) -> None:
    with pytest.raises(ClaudeNotFoundError) as info:
        locate_claude(lambda _name: None, home=tmp_path)
    message = str(info.value)
    assert "not found" in message
    assert "claude --version" in message


def test_a_bare_session_has_no_tools_no_mcp_and_its_own_system_prompt(tmp_path: Path) -> None:
    """Naming a conversation must not touch the kernel (T-046): even a driver that carries the
    kernel's MCP server and an allow-list of its tools launches a bare session without them."""
    mcp_file, contract = tmp_path / "mcp.json", tmp_path / "contract.md"
    lean = LeanMode(
        kernel_mcp=KernelMcpServer(command="python"),
        extra_args=("--allowedTools", "mcp__orchestra", "Read"),
    )
    result = argv(tmp_path, bare=True, lean=lean, mcp_file=mcp_file, contract_file=contract)
    assert "--allowedTools" not in result and "mcp__orchestra" not in result
    assert result[result.index("--tools") + 1] == ""
    assert result[result.index("--system-prompt-file") + 1] == str(contract)
    assert "--append-system-prompt-file" not in result
    assert result[result.index("--mcp-config") + 1] == str(mcp_file)
    assert "--strict-mcp-config" in result and "--disable-slash-commands" in result


def test_a_bare_session_does_not_skip_permissions(tmp_path: Path) -> None:
    """T-184: nothing to allow in a session without tools."""
    mcp_file = tmp_path / "mcp.json"
    bare = argv(tmp_path, bare=True, mcp_file=mcp_file, skip_permissions=True)
    assert "--dangerously-skip-permissions" not in bare
    assert result_tools_off(bare)
    work = argv(tmp_path, skip_permissions=True)
    assert "--dangerously-skip-permissions" in work


def result_tools_off(result: list[str]) -> bool:
    return result[result.index("--tools") + 1] == ""


def test_a_bare_session_needs_the_mcp_file_even_without_lean_mode(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="mcp_file"):
        argv(tmp_path, bare=True)
