"""T-079: the pure judgement of what a brain's CLI may do (shared by Claude and Gemini)."""

import json

import pytest
from pydantic import JsonValue

from orchestra.kernel.permissions import (
    PermissionPolicy,
    ToolKind,
    ToolRequest,
    Verdict,
    asked_command,
    judge,
    merges_into_mainline,
    request_from_acp,
    request_from_claude,
    segments,
)
from orchestra.schemas.config import DEFAULT_ASK_COMMANDS

POLICY = PermissionPolicy(
    project="D:/Programs/proj",
    state_dir="C:/Users/Ann/AppData/Local/Orchestra",
)


def shell(command: str, *, branch: str | None = "feature") -> Verdict:
    return judge(
        ToolRequest("Bash", ToolKind.EXECUTE, command=command), POLICY, branch=branch
    ).verdict


def edit(path: str) -> Verdict:
    return judge(ToolRequest("Edit", ToolKind.EDIT, paths=(path,)), POLICY).verdict


@pytest.mark.parametrize(
    "command",
    [
        "git push",
        "git push origin main",
        "git -C ../x push --force",
        "cd sub && git push",
        "git reset --hard HEAD~1",
        "git branch -D old",
        "git branch -d old",
        "git branch --delete old",
        "rm -rf build",
        "rm -fr build",
        "rm -r build",
        "rm -R build",
        "rm *.py",
        "Remove-Item build -Recurse -Force",
        'powershell -Command "Remove-Item x -Recurse"',
        "rmdir /s /q build",
        "git clean -fd",
        "echo hi; git push",
        "bash -c 'git push origin x'",
    ],
)
def test_the_sensitive_commands_always_go_to_the_user(command: str) -> None:
    assert shell(command) is Verdict.ASK, command


@pytest.mark.parametrize(
    "command",
    [
        "git status",
        "git add -A && git commit -m x",
        "git diff",
        "git log --oneline",
        "git checkout -b topic",
        "pip install requests",
        "uv add httpx",
        "uv sync",
        "npm install",
        "pnpm add left-pad",
        "cargo add serde",
        "pytest -q",
        "rm file.txt",
        "ls -la",
        "python -m build",
    ],
)
def test_ordinary_commands_and_installing_dependencies_need_no_question(command: str) -> None:
    assert shell(command) is Verdict.ALLOW, command


def test_merging_is_asked_only_when_it_lands_on_the_mainline() -> None:
    assert shell("git merge topic", branch="main") is Verdict.ASK
    assert shell("git merge topic", branch="master") is Verdict.ASK
    assert shell("git merge topic", branch="integration/M-0001") is Verdict.ALLOW
    assert shell("git merge topic", branch=None) is Verdict.ASK  # unknown: ask
    assert shell("git -C ../wt merge topic", branch="main") is Verdict.ASK


def test_a_checkout_of_the_mainline_in_the_same_command_is_followed() -> None:
    assert shell("git checkout main && git merge topic", branch="feature") is Verdict.ASK
    assert shell("git switch main; git merge topic", branch="feature") is Verdict.ASK
    assert shell("git checkout feature && git merge topic", branch="main") is Verdict.ALLOW
    assert shell("git merge --abort", branch="main") is Verdict.ALLOW


def test_a_merge_that_is_not_onto_the_mainline_overrules_claudes_coarse_rule() -> None:
    found = judge(
        ToolRequest("Bash", ToolKind.EXECUTE, command="git merge x"), POLICY, branch="dev"
    )
    assert found.verdict is Verdict.ALLOW and found.refined


def test_the_mainline_names_are_configurable() -> None:
    policy = PermissionPolicy(
        project=POLICY.project, state_dir=POLICY.state_dir, mainline_branches=("trunk",)
    )
    request = ToolRequest("Bash", ToolKind.EXECUTE, command="git merge x")
    assert judge(request, policy, branch="trunk").verdict is Verdict.ASK
    assert judge(request, policy, branch="main").verdict is Verdict.ALLOW


def test_the_ask_list_is_the_configured_one() -> None:
    policy = PermissionPolicy(
        project=POLICY.project, state_dir=POLICY.state_dir, ask_commands=("docker push *",)
    )
    docker = ToolRequest("Bash", ToolKind.EXECUTE, command="docker push img")
    push = ToolRequest("Bash", ToolKind.EXECUTE, command="git push")
    assert judge(docker, policy).verdict is Verdict.ASK
    assert judge(push, policy).verdict is Verdict.ALLOW


@pytest.mark.parametrize(
    "command",
    [
        "cat .orchestra/events.jsonl",
        "type .orchestra\\events.jsonl",
        "rg sealed D:/Programs/proj/.orchestra/",
        "cat C:/Users/Ann/AppData/Local/Orchestra/token",
        "Get-Content $env:LOCALAPPDATA\\Orchestra\\token",
        "cat %LOCALAPPDATA%/Orchestra/kernels/x.json",
        "type C:\\Users\\Ann\\AppData\\Local\\Orchestra\\claude-chat\\a\\mcp.json",
    ],
)
def test_a_command_that_names_the_state_folders_is_denied(command: str) -> None:
    assert shell(command) is Verdict.DENY, command


def test_the_work_order_workspaces_below_the_state_folder_stay_usable() -> None:
    workspace = "C:/Users/Ann/AppData/Local/Orchestra/wt/T-0001"
    assert shell(f"cd {workspace} && git status") is Verdict.ALLOW
    assert shell("ls %LOCALAPPDATA%\\Orchestra\\wt") is Verdict.ALLOW
    assert edit(f"{workspace}/src/a.py") is Verdict.ALLOW


def test_a_file_tool_on_the_protected_folders_is_denied_and_the_rest_of_the_project_is_open() -> (
    None
):
    assert edit(".orchestra/missions/M-0001/docs/x.md") is Verdict.DENY
    assert edit("D:/Programs/proj/.orchestra/events.jsonl") is Verdict.DENY
    assert edit("D:\\Programs\\proj\\.orchestra\\events.jsonl") is Verdict.DENY
    assert edit("sub/../.orchestra/x") is Verdict.DENY
    assert edit("C:/Users/Ann/AppData/Local/Orchestra/token") is Verdict.DENY
    read = ToolRequest("Read", ToolKind.READ, paths=("D:/Programs/proj/.orchestra/events.jsonl",))
    assert judge(read, POLICY).verdict is Verdict.DENY
    assert edit("src/a.py") is Verdict.ALLOW
    assert edit("D:/Programs/proj/src/a.py") is Verdict.ALLOW
    assert edit(".orchestrator/x") is Verdict.ALLOW  # only the exact folder name counts


def test_writing_outside_the_project_goes_to_the_user() -> None:
    assert edit("D:/other/x.txt") is Verdict.ASK
    assert edit("../x.txt") is Verdict.ASK
    assert edit("~/notes.txt") is Verdict.ASK
    relaxed = PermissionPolicy(
        project=POLICY.project, state_dir=POLICY.state_dir, ask_outside_project=False
    )
    request = ToolRequest("Edit", ToolKind.EDIT, paths=("D:/other/x.txt",))
    assert judge(request, relaxed).verdict is Verdict.ALLOW


def test_reading_searching_and_the_web_are_allowed() -> None:
    for kind in (ToolKind.READ, ToolKind.FETCH):
        assert judge(ToolRequest("t", kind, paths=("D:/elsewhere/a.txt",)), POLICY).verdict is (
            Verdict.ALLOW
        )


def test_the_orchestra_mcp_server_is_allowed_and_other_servers_are_asked() -> None:
    ours = request_from_claude("mcp__orchestra__task_get", {})
    other = request_from_claude("mcp__github__create_issue", {})
    assert ours.kind is ToolKind.MCP and judge(ours, POLICY).verdict is Verdict.ALLOW
    assert judge(other, POLICY).verdict is Verdict.ASK
    assert other.server == "github"


def test_an_unknown_tool_is_asked_about() -> None:
    assert judge(ToolRequest("Teleport", ToolKind.OTHER), POLICY).verdict is Verdict.ASK


def test_claude_requests_are_read_from_the_tool_name_and_input() -> None:
    bash = request_from_claude("Bash", {"command": "git push", "description": "x"})
    assert bash.kind is ToolKind.EXECUTE and bash.command == "git push"
    power = request_from_claude("PowerShell", {"command": "Remove-Item x -Recurse"})
    assert power.kind is ToolKind.EXECUTE
    write = request_from_claude("Write", {"file_path": "a.py", "content": "x"})
    assert write.kind is ToolKind.EDIT and write.paths == ("a.py",)
    note = request_from_claude("NotebookEdit", {"notebook_path": "a.ipynb"})
    assert note.paths == ("a.ipynb",)
    fetch = request_from_claude("WebFetch", {"url": "https://example.com"})
    assert fetch.kind is ToolKind.FETCH and fetch.summary() == "https://example.com"
    assert request_from_claude("Bash", "not an object").command == ""


def test_agy_requests_are_read_from_the_tool_call() -> None:
    mcp = request_from_acp(
        {"toolCall": {"name": "call_mcp_tool", "rawInput": {"ServerName": "orchestra"}}}
    )
    assert mcp.kind is ToolKind.MCP and judge(mcp, POLICY).verdict is Verdict.ALLOW
    run = request_from_acp(
        {"toolCall": {"name": "run_command", "rawInput": {"CommandLine": "git push origin x"}}}
    )
    assert run.kind is ToolKind.EXECUTE and judge(run, POLICY).verdict is Verdict.ASK
    write = request_from_acp(
        {"toolCall": {"name": "write_to_file", "rawInput": {"TargetFile": "D:/x/y.txt"}}}
    )
    assert write.kind is ToolKind.EDIT and judge(write, POLICY).verdict is Verdict.ASK
    kinded = request_from_acp(
        {"toolCall": {"title": "Edit a.py", "kind": "edit", "locations": [{"path": "a.py"}]}}
    )
    assert kinded.kind is ToolKind.EDIT and kinded.paths == ("a.py",)
    assert judge(kinded, POLICY).verdict is Verdict.ALLOW
    web = request_from_acp(
        {"toolCall": {"name": "read_url_content", "rawInput": {"Url": "https://x.org"}}}
    )
    assert web.kind is ToolKind.FETCH and judge(web, POLICY).verdict is Verdict.ALLOW
    odd = request_from_acp({"options": []})
    assert odd.kind is ToolKind.OTHER and judge(odd, POLICY).verdict is Verdict.ASK


def test_agy_cannot_read_the_protected_folders_either() -> None:
    view = request_from_acp(
        {
            "toolCall": {
                "name": "view_file",
                "rawInput": {"AbsolutePath": "D:/Programs/proj/.orchestra/events.jsonl"},
            }
        }
    )
    assert judge(view, POLICY).verdict is Verdict.DENY


def test_segments_split_at_the_shell_operators_and_see_through_wrappers() -> None:
    assert segments("a && b || c; d | e") == ("a", "b", "c", "d", "e")
    assert segments('cmd /c "git push"') == ("git push",)
    assert segments("git -C x -c a=b push") == ("git push",)
    assert segments("FOO=1 sudo git push") == ("git push",)


def test_the_default_ask_list_names_what_the_brief_requires() -> None:
    wanted = ("git push", "git reset --hard", "git branch -D", "rm -rf", "Remove-Item")
    listed = " | ".join(DEFAULT_ASK_COMMANDS)
    for command in wanted:
        assert command in listed
    for installer in ("pip", "uv ", "npm", "yarn", "pnpm"):
        assert installer not in listed


def test_matching_ignores_case_and_matches_the_bare_command() -> None:
    assert asked_command("GIT PUSH", DEFAULT_ASK_COMMANDS) is not None
    assert asked_command("git pushes", DEFAULT_ASK_COMMANDS) is None
    assert merges_into_mainline("git merge x", "Main", ("main",))
    assert not merges_into_mainline("git status", "main", ("main",))


def test_the_shipped_default_config_carries_the_same_ask_list_as_the_schema() -> None:
    from orchestra.kernel.config import load_configs, ensure_default_configs  # noqa: PLC0415, I001
    import tempfile  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as tmp:
        ensure_default_configs(Path(tmp))
        shipped = load_configs(Path(tmp)).global_config.chat.permissions
    assert shipped.ask_commands == DEFAULT_ASK_COMMANDS
    assert shipped.wait_minutes == 1 and shipped.ask_outside_project
    assert shipped.mainline_branches == ("main", "master")


def test_a_config_without_the_permissions_section_gets_the_defaults() -> None:
    from orchestra.schemas.config import ChatConfig  # noqa: PLC0415

    found = ChatConfig().permissions
    assert found.ask_commands == DEFAULT_ASK_COMMANDS and found.wait_minutes == 1


LIVE_SHELL_REQUEST: dict[str, JsonValue] = {
    "sessionId": "s-1",
    "toolCall": {
        "sessionUpdate": "tool_call",
        "toolCallId": "call_1",
        "name": "run_command",
        "args": {
            "CommandLine": "echo first",
            "WaitMsBeforeAsync": 5000,
            "toolSummary": "Run echo first",
        },
        "status": "pending",
        "kind": "execute",
        "title": "echo first",
        "rawInput": {
            "CommandLine": "echo first",
            "WaitMsBeforeAsync": 5000,
            "toolSummary": "Run echo first",
        },
    },
    "options": [
        {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
        {"optionId": "deny", "name": "Deny", "kind": "reject_once"},
    ],
}


def test_the_shell_request_recorded_from_a_live_agy_run_is_read_and_answered() -> None:
    """Recorded from a real agy acp run (T-079 follow-up): no ``locations``; the command is
    ``rawInput.CommandLine``; the answer is one of the two options."""
    from orchestra.drivers.agy.protocol import permission_outcome  # noqa: PLC0415

    request = request_from_acp(LIVE_SHELL_REQUEST)
    assert request.kind is ToolKind.EXECUTE and request.command == "echo first"
    assert request.paths == () and judge(request, POLICY).verdict is Verdict.ALLOW
    pushed = json.loads(json.dumps(LIVE_SHELL_REQUEST).replace("echo first", "git push"))
    assert judge(request_from_acp(pushed), POLICY).verdict is Verdict.ASK
    assert permission_outcome(LIVE_SHELL_REQUEST, allow=False) == {
        "outcome": "selected",
        "optionId": "deny",
    }
