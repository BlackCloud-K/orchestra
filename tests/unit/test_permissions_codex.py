"""T-083: a Codex approval request as the shared permission judgement sees it."""

import pytest

from orchestra.kernel.permissions import (
    PermissionPolicy,
    ToolKind,
    Verdict,
    judge,
    request_from_codex,
    strip_shell,
)

COMMAND = "item/commandExecution/requestApproval"
PATCH = "item/fileChange/requestApproval"
EXE = "C:\\Windows\\System32\\WindowsPowerShell\\v1.0\\powershell.exe"
POLICY = PermissionPolicy(project="C:/work/proj", state_dir="C:/Users/me/AppData/Local/Orchestra")


def shell_call(original: str, *, actions: bool = True) -> dict[str, object]:
    params: dict[str, object] = {"command": f"\"{EXE}\" -Command '{original}'"}
    if actions:
        params["commandActions"] = [{"type": "unknown", "command": original}]
    return params


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (f"\"{EXE}\" -Command 'git status'", "git status"),
        (f"\"{EXE}\" -NoProfile -Command 'echo ''hi'''", "echo 'hi'"),
        (f'"{EXE}" -Command "git push origin x"', "git push origin x"),
        ("pwsh -c git log", "git log"),
        ("git status", "git status"),
    ],
)
def test_the_shell_and_its_quotes_come_off(raw: str, expected: str) -> None:
    assert strip_shell(raw) == expected


def test_the_original_command_is_what_is_judged() -> None:
    request = request_from_codex(COMMAND, shell_call("git status"))
    assert request.kind is ToolKind.EXECUTE and request.command == "git status"
    assert judge(request, POLICY).verdict is Verdict.ALLOW
    push = request_from_codex(COMMAND, shell_call("git push origin x"))
    assert judge(push, POLICY).verdict is Verdict.ASK


def test_without_command_actions_the_wrapper_is_stripped_from_the_command() -> None:
    push = request_from_codex(COMMAND, shell_call("git push", actions=False))
    assert push.command == "git push" and judge(push, POLICY).verdict is Verdict.ASK


def test_a_part_that_only_one_of_the_two_shows_is_still_judged() -> None:
    params = shell_call("git status; git push")
    params["commandActions"] = [{"type": "unknown", "command": "git status"}]
    assert judge(request_from_codex(COMMAND, params), POLICY).verdict is Verdict.ASK


def test_the_protected_folders_are_denied_by_command_and_by_read_path() -> None:
    read = shell_call("Get-Content .orchestra/events.jsonl")
    assert judge(request_from_codex(COMMAND, read), POLICY).verdict is Verdict.DENY
    action = {
        "command": "x",
        "commandActions": [{"type": "read", "command": "x", "path": ".orchestra/a"}],
    }
    assert judge(request_from_codex(COMMAND, action), POLICY).verdict is Verdict.DENY


def test_a_patch_is_judged_by_the_paths_of_its_item() -> None:
    item = {"type": "fileChange", "changes": [{"path": "C:/work/proj/a.py"}]}
    assert judge(request_from_codex(PATCH, {}, item), POLICY).verdict is Verdict.ALLOW
    outside = {"type": "fileChange", "changes": [{"path": "C:/other/a.py"}]}
    assert judge(request_from_codex(PATCH, {}, outside), POLICY).verdict is Verdict.ASK
    protected = {"type": "fileChange", "changes": [{"path": "C:/work/proj/.orchestra/x"}]}
    assert judge(request_from_codex(PATCH, {}, protected), POLICY).verdict is Verdict.DENY


def test_a_patch_whose_paths_are_unknown_is_a_question_and_so_is_anything_else() -> None:
    assert judge(request_from_codex(PATCH, {}, None), POLICY).verdict is Verdict.ASK
    assert judge(request_from_codex(PATCH, {"grantRoot": "C:/work/proj"}), POLICY).verdict is (
        Verdict.ALLOW
    )
    assert judge(request_from_codex("item/permissions/requestApproval", {}), POLICY).verdict is (
        Verdict.ASK
    )
    assert judge(request_from_codex(COMMAND, {}), POLICY).verdict is Verdict.ASK
