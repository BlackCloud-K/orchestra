"""T-079: what a hosted Claude brain may do, as the arguments handed to ``claude``.

These lock the generated allow, deny and ask rules. They were NOT checked against a real Claude
Code (no live runs here): the rule syntax follows Claude Code's documented permission rules
(``//`` is an absolute path, a Windows drive ``C:\\x`` is matched as ``/c/x``, a ``./`` path is
relative to the working directory, a ``*`` in a ``Bash(...)`` rule is any text). The report of
T-079 lists what the owner must verify with the real CLI.
"""

import json
import re
import sys
from pathlib import Path, PureWindowsPath

import pytest

from orchestra.drivers.base import SessionSpec
from orchestra.drivers.claude import LeanMode
from orchestra.drivers.claude.launch import build_argv
from orchestra.kernel.brain_drivers import (
    CLAUDE_ALLOWED,
    PERMISSION_TOOL,
    WORKTREE_DIR,
    build_brain_drivers,
    claude_allowed,
    claude_ask,
    claude_brain_lean,
    claude_denied,
    claude_lean,
    kernel_mcp_for,
    path_exact,
    path_rule,
    settings_text,
    state_dir_names,
    state_root,
    worktree_rule,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import BrainPermissionsConfig

ROOT = Path("C:/Users/Ann/AppData/Local/Orchestra/wt")
STATE = Path("C:/Users/Ann/AppData/Local/Orchestra")
PROJECT = Path("D:/Programs/my project")
WINDOWS = pytest.mark.skipif(not isinstance(Path("C:/x"), PureWindowsPath), reason="Windows paths")
SESSION = "00000000-0000-4000-8000-000000000001"


def lean_args() -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """The extra arguments split into (add-dir values, allowed tools, disallowed tools)."""
    mcp = kernel_mcp_for(Vendor.CLAUDE, "orchestra", Path("cfg"))
    extra = claude_lean(mcp, project_root=PROJECT, worktree_root=ROOT, state_dir=STATE).extra_args
    allowed_at = extra.index("--allowedTools")
    denied_at = extra.index("--disallowedTools")
    assert allowed_at < denied_at
    added = tuple(extra[i + 1] for i, arg in enumerate(extra) if arg == "--add-dir")
    return added, extra[allowed_at + 1 : denied_at], extra[denied_at + 1 :]


@WINDOWS
def test_a_windows_worktree_root_becomes_the_double_slash_drive_rule() -> None:
    assert worktree_rule(ROOT) == "//c/Users/Ann/AppData/Local/Orchestra/wt/**"
    assert worktree_rule(Path("D:/")) == "//d/**"
    assert worktree_rule(Path("d:/wt/")) == "//d/wt/**"  # the drive letter is lower case


@WINDOWS
def test_path_rule_handles_drive_case_backslashes_and_spaces() -> None:
    assert path_rule(Path("D:\\Programs\\my project")) == "//d/Programs/my project/**"
    assert path_rule(Path("c:/Users/Ann")) == "//c/Users/Ann/**"
    assert path_rule(Path("C:/Users/Ann"), ".orchestra") == "//c/Users/Ann/.orchestra/**"
    assert path_rule(Path("D:/"), ".orchestra") == "//d/.orchestra/**"
    assert path_exact(Path("C:/Users/Ann"), "token") == "//c/Users/Ann/token"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX paths")
def test_path_rule_for_a_posix_path() -> None:
    assert path_rule(Path("/home/ann/p"), ".orchestra") == "//home/ann/p/.orchestra/**"


def test_the_brain_works_in_the_project_and_the_workspace_root_without_questions() -> None:
    added, allowed, denied = lean_args()
    assert allowed == claude_allowed(ROOT)
    assert allowed[: len(CLAUDE_ALLOWED)] == CLAUDE_ALLOWED
    assert f"Edit({worktree_rule(ROOT)})" in allowed
    assert added == (str(ROOT),)  # the root is a working directory of the session
    # Neither the project nor a bare Edit is denied any more: the brain edits the project.
    assert "Edit" not in denied and "Bash" not in denied
    assert f"Edit({path_rule(PROJECT)})" not in denied


def test_shell_web_and_reading_are_allowed() -> None:
    _, allowed, _ = lean_args()
    assert {"Bash", "PowerShell", "WebSearch", "WebFetch", "Read", "Glob", "Grep"} <= set(allowed)
    assert "mcp__orchestra" in allowed


def test_the_project_state_folder_is_denied_for_every_tool_that_reads_or_writes() -> None:
    denied = claude_denied(PROJECT, STATE)
    state = path_rule(PROJECT, ".orchestra")
    for tool in ("Read", "Grep", "Glob", "Edit"):
        assert f"{tool}({state})" in denied
        assert f"{tool}(./.orchestra/**)" in denied
    assert not any(rule.startswith("Write") for rule in denied)  # an Edit rule covers writing


def test_a_shell_command_that_names_the_state_folders_is_denied() -> None:
    denied = claude_denied(PROJECT, STATE)
    assert "Bash(*.orchestra*)" in denied and "PowerShell(*.orchestra*)" in denied
    assert "Bash(*Orchestra/token*)" in denied
    assert "Bash(*Orchestra\\token*)" in denied
    assert "PowerShell(*Orchestra/claude-chat*)" in denied


def test_the_orchestra_state_directory_is_denied_except_the_workspace_folder(
    tmp_path: Path,
) -> None:
    state = tmp_path / "Orchestra"
    (state / WORKTREE_DIR / "T-0001").mkdir(parents=True)
    (state / "kernels").mkdir()
    (state / "secrets.txt").write_text("x", encoding="utf-8")
    names = state_dir_names(state)
    assert "secrets.txt" in names and "kernels" in names and "token" in names
    assert WORKTREE_DIR not in names  # the work-order workspaces stay usable
    denied = claude_denied(PROJECT, state)
    assert f"Read({path_rule(state, 'token')})" in denied
    assert f"Edit({path_exact(state, 'secrets.txt')})" in denied
    assert not any(f"/{WORKTREE_DIR}" in rule.replace("\\", "/") for rule in denied)
    assert f"Edit({path_rule(state)})" not in denied  # the whole folder is not denied


def test_no_rule_is_both_allowed_and_denied() -> None:
    _, allowed, denied = lean_args()
    assert not set(allowed) & set(denied)


def test_the_workspace_rule_covers_no_path_outside_the_worktree_root() -> None:
    rule = worktree_rule(ROOT)
    assert rule.endswith("/wt/**")
    assert re.fullmatch(r"//[a-z]/[^*]*/\*\*", rule)  # one trailing **, no wildcard before it
    assert "~" not in rule and ".." not in rule


def test_the_ask_rules_cover_the_sensitive_commands_for_both_shells() -> None:
    ask = claude_ask(BrainPermissionsConfig())
    for shell in ("Bash", "PowerShell"):
        for command in (
            "git push *",
            "git push",
            "git reset --hard *",
            "git branch -D *",
            "git branch -d *",
            "rm -rf *",
            "Remove-Item * -Recurse*",
            "git merge *",
            "git merge",
        ):
            assert f"{shell}({command})" in ask, (shell, command)


def test_installing_dependencies_is_not_asked() -> None:
    ask = " ".join(claude_ask(BrainPermissionsConfig()))
    for installer in ("pip install", "uv add", "uv sync", "npm install", "pnpm", "cargo"):
        assert installer not in ask


def test_the_ask_list_comes_from_the_configuration() -> None:
    ask = claude_ask(BrainPermissionsConfig(ask_commands=("docker push *",)))
    assert "Bash(docker push *)" in ask and "Bash(git push *)" not in ask
    assert "Bash(git merge *)" in ask  # merging is always judged by the kernel


def test_the_ask_rules_are_in_a_settings_file_of_orchestras_own_not_the_users() -> None:
    mcp = kernel_mcp_for(Vendor.CLAUDE, "orchestra", Path("cfg"))
    lean = claude_lean(mcp, project_root=PROJECT, worktree_root=ROOT, state_dir=STATE)
    assert lean.settings_json is not None
    assert json.loads(lean.settings_json) == {
        "attribution": {"commit": "", "pr": ""},
        "includeCoAuthoredBy": False,
        "permissions": {"ask": list(claude_ask(BrainPermissionsConfig()))},
    }
    assert lean.settings_json == settings_text(claude_ask(BrainPermissionsConfig()))
    assert "--settings" not in lean.extra_args  # the driver adds the path of the file it writes


def test_the_full_command_line_of_a_brain_session(tmp_path: Path) -> None:
    mcp = kernel_mcp_for(Vendor.CLAUDE, "orchestra", Path("cfg"))
    lean = claude_lean(mcp, project_root=PROJECT, worktree_root=ROOT, state_dir=STATE)
    spec = SessionSpec(task="T-0000", worktree=tmp_path, model="opus")
    argv = build_argv(
        ("claude",),
        spec=spec,
        session_id=SESSION,
        resume=False,
        contract_file=tmp_path / "contract.md",
        mcp_file=tmp_path / "mcp.json",
        settings_file=tmp_path / "settings.json",
        lean=lean,
        skip_permissions=False,
    )
    assert "--strict-mcp-config" not in argv and "--disable-slash-commands" not in argv
    assert "--dangerously-skip-permissions" not in argv
    assert argv[argv.index("--settings") + 1] == str(tmp_path / "settings.json")
    assert argv[argv.index("--setting-sources") + 1] == "user,project,local"
    assert argv[argv.index("--permission-prompt-tool") + 1] == PERMISSION_TOOL
    assert "--mcp-config" in argv


def test_no_claude_session_adds_a_co_author_line_to_commits() -> None:
    """The user's rule (12-12): workers and brains alike write no Claude attribution."""
    worker = LeanMode().settings_json
    assert worker is not None
    assert json.loads(worker) == {
        "attribution": {"commit": "", "pr": ""},
        "includeCoAuthoredBy": False,
    }


def test_a_session_in_an_executor_lean_mode_is_unchanged(tmp_path: Path) -> None:
    spec = SessionSpec(task="T-0001", worktree=tmp_path, model="opus")
    argv = build_argv(
        ("claude",),
        spec=spec,
        session_id=SESSION,
        resume=False,
        contract_file=None,
        mcp_file=tmp_path / "mcp.json",
        lean=LeanMode(),
        skip_permissions=False,
    )
    assert "--strict-mcp-config" in argv and "--disable-slash-commands" in argv
    assert "--settings" not in argv


def test_the_real_claude_brain_may_edit_in_the_state_roots_worktree_folder(
    tmp_path: Path,
) -> None:
    project = tmp_path / "proj"
    extra = claude_brain_lean(tmp_path / "state", tmp_path / "cfg", "orchestra", project).extra_args
    root = tmp_path / "state" / "wt"
    assert extra[extra.index("--add-dir") + 1] == str(root)
    assert f"Edit({worktree_rule(root)})" in extra
    assert "Edit" not in extra and "Write" not in extra


def test_the_project_root_reaches_the_built_claude_driver(tmp_path: Path) -> None:
    from orchestra.kernel.clock import SystemClock  # noqa: PLC0415

    drivers = build_brain_drivers(
        tmp_path / "state",
        tmp_path / "cfg",
        SystemClock(),
        project_root=tmp_path / "proj",
        command="orchestra",
    )
    assert len(drivers) == 3
    assert not (tmp_path / "state").exists()  # nothing is written before a session opens


def test_the_brains_root_is_where_the_kernel_makes_workspaces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``state_root`` / ``wt`` is the root ``live_effects`` gives GitOps (ADR-10)."""
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    root = state_root(tmp_path / "cfg") / WORKTREE_DIR
    if sys.platform == "win32":
        assert root == tmp_path / "local" / "Orchestra" / "wt"
    else:
        assert root == tmp_path / "cfg" / "wt"
