"""T-105 (COOP-16): the delegates' pre-authorization as pure functions, and its configuration.

One grant, three native settings: Claude's ``--settings`` permissions, Codex's thread config
under the user's stricter limits, agy's ``settings.json`` merged with the user's own; plus the
app-data directory written relative to the agy home."""

import re
from pathlib import Path, PureWindowsPath
from typing import Any

import pytest
from pydantic import JsonValue

from orchestra.drivers.preauth import (
    ORCHESTRA_MCP_TOOLS,
    DelegateGrant,
    agy_settings,
    claude_mcp_name,
    claude_path_rule,
    claude_settings,
    codex_thread_grant,
    codex_user_limits,
    delegate_grant,
    relative_app_data_dir,
)
from orchestra.kernel.config import ConfigError, load_configs
from orchestra.schemas.config import DelegatePermissionsConfig, PreauthLevel

from support import dump_yaml, write_default_configs

HOME = Path("C:/Users/me")
CWD = Path("C:/work/proj")
EXTRA = Path("D:/shared")
STATE = Path("C:/Users/me/AppData/Local/Orchestra/personal")


def grant(level: PreauthLevel = "extended", **kwargs: Any) -> DelegateGrant:
    config = DelegatePermissionsConfig.model_validate(
        {"level": level, "extra_dirs": [str(EXTRA)], "mcp_tools": ["github/get_issue"], **kwargs}
    )
    return delegate_grant(config, home=HOME, orchestra_dirs=(STATE,))


def perms(settings: dict[str, JsonValue] | None) -> dict[str, Any]:
    assert settings is not None
    found = settings["permissions"]
    assert isinstance(found, dict)
    return found


# ---------------------------------------------------------------------------- off


def test_off_adds_nothing_anywhere() -> None:
    off = grant("off")
    assert not off.active
    assert claude_settings(off, CWD) is None
    assert codex_thread_grant(off, codex_user_limits({})) is None
    assert agy_settings(off, CWD, {"permissions": {"deny": ["x"]}}) is None


def test_the_grant_protects_vendor_credential_and_orchestra_paths() -> None:
    found = grant()
    assert HOME / ".claude" in found.protected_dirs
    assert HOME / ".codex" in found.protected_dirs
    assert HOME / ".gemini" in found.protected_dirs
    assert HOME / ".ssh" in found.protected_dirs
    assert STATE in found.protected_dirs
    assert set(found.protected_files) == {
        HOME / ".claude.json",
        HOME / ".git-credentials",
        HOME / ".gitconfig",
    }


# ---------------------------------------------------------------------------- Claude


def test_windows_paths_become_claude_rules() -> None:
    assert claude_path_rule(PureWindowsPath(r"C:\Users\x")) == "//c/Users/x/**"
    assert claude_path_rule(PureWindowsPath(r"D:\a b\c")) == "//d/a b/c/**"
    assert claude_path_rule(PureWindowsPath("C:/")) == "//c/**"
    assert (
        claude_path_rule(PureWindowsPath(r"C:\Users\x\.gitconfig"), directory=False)
        == "//c/Users/x/.gitconfig"
    )


def test_mcp_names_as_claude_writes_them() -> None:
    assert claude_mcp_name("github") == "github"
    assert claude_mcp_name("plugin:p:my server") == "plugin_p_my_server"
    assert claude_mcp_name("a-b_c") == "a-b_c"


def test_claude_basic_opens_class_one_only() -> None:
    found = perms(claude_settings(grant("basic"), CWD))
    allow = found["allow"]
    for rule in ("//c/work/proj/**", "//d/shared/**"):
        assert f"Read({rule})" in allow
        assert f"Edit({rule})" in allow
        assert f"Write({rule})" in allow
    for tool in ("WebSearch", "WebFetch", "Skill", "Agent", "mcp__github__get_issue"):
        assert tool in allow
    assert "Bash" not in allow
    assert "PowerShell" not in allow
    assert found["additionalDirectories"] == [str(EXTRA)]


def test_claude_extended_allows_the_whole_shell() -> None:
    allow = perms(claude_settings(grant("extended"), CWD))["allow"]
    assert "Bash" in allow
    assert "PowerShell" in allow


@pytest.mark.parametrize("level", ["basic", "extended"])
def test_claude_deny_holds_the_direct_limits_at_both_levels(level: PreauthLevel) -> None:
    deny = perms(claude_settings(grant(level), CWD))["deny"]
    for shell in ("Bash", "PowerShell"):
        for rule in (
            "git push:*",
            "*git*push*",
            "rm -r:*",
            "rm -rf:*",
            "*rm -rf*",
            "*Remove-Item*-Recurse*",
            "rd /s:*",
            "rmdir /s:*",
            "npm publish:*",
            "uv publish:*",
            "twine upload:*",
            "cargo publish:*",
            "gh release:*",
        ):
            assert f"{shell}({rule})" in deny
    for folder in (".claude", ".codex", ".gemini", ".ssh"):
        assert f"Write(//c/Users/me/{folder}/**)" in deny
        assert f"Edit(//c/Users/me/{folder}/**)" in deny
    for file in (".claude.json", ".git-credentials", ".gitconfig"):
        assert f"Write(//c/Users/me/{file})" in deny
    assert "Write(//c/Users/me/AppData/Local/Orchestra/personal/**)" in deny
    assert not any("orchestra" in rule.lower() and rule.startswith("mcp") for rule in deny)


def test_claude_without_extra_dirs_names_no_additional_directory() -> None:
    found = perms(claude_settings(grant(extra_dirs=[], mcp_tools=[]), CWD))
    assert "additionalDirectories" not in found
    assert not any(rule.startswith("mcp__") for rule in found["allow"])


# ---------------------------------------------------------------------------- Codex


def test_codex_basic_adds_roots_and_tools_but_no_network() -> None:
    limits = codex_user_limits({"mcp_servers": {"github": {"command": "gh"}}})
    found = codex_thread_grant(grant("basic"), limits)
    assert found is not None
    assert found.sandbox is None
    assert not found.keep_user_approval
    assert found.approvals_reviewer == "user"
    assert found.config["sandbox_workspace_write"] == {"writable_roots": [str(EXTRA)]}
    assert found.config["mcp_servers"] == {
        "github": {"tools": {"get_issue": {"approval_mode": "approve"}}}
    }


def test_codex_extended_opens_the_network() -> None:
    found = codex_thread_grant(grant(), codex_user_limits({}))
    assert found is not None
    assert found.config["sandbox_workspace_write"] == {
        "writable_roots": [str(EXTRA)],
        "network_access": True,
    }
    assert "mcp_servers" not in found.config  # github is not registered: no half entry


def test_codex_keeps_a_read_only_sandbox() -> None:
    found = codex_thread_grant(grant(), codex_user_limits({"sandbox_mode": "read-only"}))
    assert found is not None
    assert found.sandbox == "read-only"
    assert "sandbox_workspace_write" not in found.config


@pytest.mark.parametrize("policy", ["untrusted", {"granular": {"sandbox_approval": True}}, "new"])
def test_codex_keeps_a_strict_or_unknown_approval_policy(policy: JsonValue) -> None:
    found = codex_thread_grant(grant(), codex_user_limits({"approval_policy": policy}))
    assert found is not None
    assert found.keep_user_approval


@pytest.mark.parametrize("policy", [None, "never", "on-request", "on-failure"])
def test_codex_sets_on_request_over_a_looser_policy(policy: JsonValue) -> None:
    found = codex_thread_grant(grant(), codex_user_limits({"approval_policy": policy}))
    assert found is not None
    assert not found.keep_user_approval


def test_codex_keeps_network_off_and_the_users_other_sandbox_keys() -> None:
    user: dict[str, JsonValue] = {
        "sandbox_workspace_write": {
            "network_access": False,
            "writable_roots": ["E:/mine"],
            "exclude_tmpdir_env_var": True,
        }
    }
    found = codex_thread_grant(grant(), codex_user_limits(user))
    assert found is not None
    assert found.config["sandbox_workspace_write"] == {
        "network_access": False,
        "writable_roots": ["E:/mine", str(EXTRA)],
        "exclude_tmpdir_env_var": True,
    }


def test_codex_leaves_explicit_mcp_approval_modes_alone() -> None:
    tools = ["github/get_issue", "github/list", "jira/read", "Slack-Bot/post"]
    user: dict[str, JsonValue] = {
        "mcp_servers": {
            "github": {"tools": {"get_issue": {"approval_mode": "prompt"}}},
            "jira": {"default_tools_approval_mode": "prompt"},
            "slack_bot": {"command": "s"},
        }
    }
    found = codex_thread_grant(grant(mcp_tools=tools), codex_user_limits(user))
    assert found is not None
    assert found.config["mcp_servers"] == {
        "github": {"tools": {"list": {"approval_mode": "approve"}}},
        "slack_bot": {"tools": {"post": {"approval_mode": "approve"}}},
    }


@pytest.mark.parametrize(
    "config",
    [
        {"sandbox_mode": 3},
        {"sandbox_workspace_write": "on"},
        {"sandbox_workspace_write": {"network_access": "yes"}},
        {"sandbox_workspace_write": {"writable_roots": "C:/x"}},
        {"mcp_servers": ["github"]},
        {"mcp_servers": {"github": "on"}},
        {"mcp_servers": {"github": {"tools": ["a"]}}},
        {"mcp_servers": {"github": {"tools": {"a": "approve"}}}},
    ],
)
def test_codex_limits_that_cannot_be_judged_raise(config: dict[str, JsonValue]) -> None:
    with pytest.raises(ValueError, match="'"):
        codex_user_limits(config)


# ---------------------------------------------------------------------------- agy


def test_agy_basic_rules() -> None:
    found = perms(agy_settings(grant("basic"), CWD, {}))
    allow = found["allow"]
    assert "read_file(C:/work/proj)" in allow
    assert "write_file(C:/work/proj)" in allow
    assert "write_file(D:/shared)" in allow
    assert "mcp(github/get_issue)" in allow
    assert "command(regex:.*)" not in allow
    assert r"command(regex:[\s\S]*)" not in allow
    assert found["ask"] == []


def _agy_command_regexes(rules: list[str]) -> list[re.Pattern[str]]:
    prefix = "command(regex:"
    return [
        re.compile(rule[len(prefix) : -1])
        for rule in rules
        if rule.startswith(prefix) and rule.endswith(")")
    ]


def test_agy_extended_allows_every_command() -> None:
    allow = perms(agy_settings(grant(), CWD, {}))["allow"]
    assert r"command(regex:[\s\S]*)" in allow
    patterns = _agy_command_regexes(allow)
    for cmd in (
        'python -c "import sys; print(sys.version)"',
        'python -c "\nimport sys\nprint(sys.version)\n"',
        'python -c "\r\nimport sys\r\nprint(sys.version)\r\n"',
    ):
        assert any(p.fullmatch(cmd) for p in patterns)


@pytest.mark.parametrize("level", ["basic", "extended"])
def test_agy_deny_holds_the_direct_limits_and_orchestra(level: PreauthLevel) -> None:
    deny = perms(agy_settings(grant(level), CWD, {}))["deny"]
    for rule in (
        "command(git push)",
        r"command(regex:[\s\S]*git[\s\S]*push[\s\S]*)",
        r"command(regex:[\s\S]*rm\s+-r[\s\S]*)",
        r"command(regex:[\s\S]*[Rr]emove-[Ii]tem[\s\S]*-[Rr]ecurse[\s\S]*)",
        r"command(regex:[\s\S]*rd\s+/s[\s\S]*)",
        r"command(regex:[\s\S]*rmdir\s+/s[\s\S]*)",
        r"command(regex:[\s\S]*npm\s+publish[\s\S]*)",
        r"command(regex:[\s\S]*uv\s+publish[\s\S]*)",
        r"command(regex:[\s\S]*twine\s+upload[\s\S]*)",
        r"command(regex:[\s\S]*cargo\s+publish[\s\S]*)",
        r"command(regex:[\s\S]*gh\s+release[\s\S]*)",
        "write_file(C:/Users/me/.claude)",
        "write_file(C:/Users/me/.claude.json)",
        "write_file(C:/Users/me/.codex)",
        "write_file(C:/Users/me/.gemini)",
        "write_file(C:/Users/me/.ssh)",
        "write_file(C:/Users/me/.git-credentials)",
        "write_file(C:/Users/me/.gitconfig)",
        "write_file(C:/Users/me/AppData/Local/Orchestra/personal)",
        "mcp(orchestra/*)",
    ):
        assert rule in deny
    for tool in ORCHESTRA_MCP_TOOLS:
        assert f"mcp(orchestra/{tool})" in deny


@pytest.mark.parametrize("level", ["basic", "extended"])
@pytest.mark.parametrize(
    "cmd",
    [
        "git push origin main",
        "git push origin main\necho done",
        "echo ok\ngit push origin main\necho done",
        "echo ok\ngit push",
        "git -C repo\npush",
        "git push origin main\r\necho done",
        "echo ok\r\nrm -rf build\r\necho done",
        "echo ok\r\nnpm publish",
        "git -C repo\r\npush",
        "Remove-Item\r\nfoo\r\n-Recurse",
    ],
)
def test_agy_deny_matches_multiline_commands_at_any_position(level: PreauthLevel, cmd: str) -> None:
    deny = perms(agy_settings(grant(level), CWD, {}))["deny"]
    patterns = _agy_command_regexes(deny)
    assert any(p.fullmatch(cmd) for p in patterns)


def test_agy_keeps_the_users_settings_and_lets_deny_and_ask_win() -> None:
    user: dict[str, JsonValue] = {
        "theme": "dark",
        "permissions": {
            "allow": ["command(regex:^make\\b.*)"],
            "deny": ["write_file(C:/work/proj)", "mcp(github/get_issue)"],
            "ask": ["command(regex:.*)"],
            "defaultMode": "ask",
        },
    }
    settings = agy_settings(grant(), CWD, user)
    assert settings is not None
    assert settings["theme"] == "dark"
    found = perms(settings)
    assert found["defaultMode"] == "ask"
    assert found["allow"][0] == "command(regex:^make\\b.*)"
    assert found["deny"][:2] == ["write_file(C:/work/proj)", "mcp(github/get_issue)"]
    assert found["ask"] == ["command(regex:.*)"]
    for held in (
        "write_file(C:/work/proj)",
        "mcp(github/get_issue)",
        "command(regex:.*)",
        r"command(regex:[\s\S]*)",
    ):
        assert held not in found["allow"]
    assert "read_file(C:/work/proj)" in found["allow"]
    assert user["permissions"] == {  # the input is not changed
        "allow": ["command(regex:^make\\b.*)"],
        "deny": ["write_file(C:/work/proj)", "mcp(github/get_issue)"],
        "ask": ["command(regex:.*)"],
        "defaultMode": "ask",
    }


@pytest.mark.parametrize("field", ["deny", "ask"])
@pytest.mark.parametrize("rule", ["command(regex:.*)", r"command(regex:[\s\S]*)"])
def test_agy_does_not_loosen_user_command_deny_or_ask(field: str, rule: str) -> None:
    user: dict[str, JsonValue] = {"permissions": {field: [rule]}}
    found = perms(agy_settings(grant(), CWD, user))
    assert rule in found[field]
    assert "command(regex:.*)" not in found["allow"]
    assert r"command(regex:[\s\S]*)" not in found["allow"]


@pytest.mark.parametrize(
    "user",
    [{"permissions": "all"}, {"permissions": {"deny": "x"}}, {"permissions": {"ask": [1]}}],
)
def test_agy_user_permissions_that_cannot_be_read_raise(user: dict[str, JsonValue]) -> None:
    with pytest.raises(ValueError, match="permissions"):
        agy_settings(grant(), CWD, user)


@pytest.mark.parametrize(
    ("target", "home", "expected"),
    [
        (
            r"C:\Users\me\AppData\Local\Orchestra\personal\delegates\agy\app",
            r"C:\Users\me\.gemini",
            "../AppData/Local/Orchestra/personal/delegates/agy/app",
        ),
        (r"c:\users\ME\.gemini\orch", r"C:\Users\me\.gemini", "orch"),
        (r"C:\Users\me\.gemini", r"C:\Users\me\.gemini", "."),
        (r"C:\state\app", r"C:\Users\me\.gemini", "../../../state/app"),
        (r"D:\state\app", r"C:\Users\me\.gemini", None),
        (r"state\app", r"C:\Users\me\.gemini", None),
        (r"C:\state\app", r".gemini", None),
        (r"C:\a\..\app", r"C:\Users\me\.gemini", None),
    ],
)
def test_the_app_data_dir_is_written_relative_to_the_agy_home(
    target: str, home: str, expected: str | None
) -> None:
    assert relative_app_data_dir(PureWindowsPath(target), PureWindowsPath(home)) == expected


# ---------------------------------------------------------------------------- configuration


def test_a_configuration_without_delegates_loads_with_extended(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    assert "delegates" not in global_data
    permissions = load_configs(tmp_path).global_config.delegates.permissions
    assert permissions.level == "extended"
    assert permissions.extra_dirs == ()
    assert permissions.mcp_tools == ()


def test_delegate_permissions_load_from_the_configuration(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["delegates"] = {
        "permissions": {
            "level": "basic",
            "extra_dirs": [str(tmp_path / "shared")],
            "mcp_tools": ["github/get_issue", "plugin:p:s/run"],
        }
    }
    dump_yaml(tmp_path / "config.yaml", global_data)
    permissions = load_configs(tmp_path).global_config.delegates.permissions
    assert permissions.level == "basic"
    assert permissions.extra_dirs == (tmp_path / "shared",)
    assert permissions.mcp_tools == ("github/get_issue", "plugin:p:s/run")


@pytest.mark.parametrize(
    ("permissions", "words"),
    [
        ({"extra_dirs": ["relative/dir"]}, ["relative path", "full path"]),
        ({"mcp_tools": ["github"]}, ["not 'server/tool'", "for example"]),
        ({"mcp_tools": ["a/b/c"]}, ["not 'server/tool'"]),
        ({"mcp_tools": ["github/*"]}, ["not 'server/tool'"]),
        ({"mcp_tools": ["git hub/x"]}, ["not 'server/tool'"]),
        ({"mcp_tools": ["Orchestra/ask"]}, ["COOP-07", "Remove the entry"]),
        ({"level": "all"}, ["level"]),
    ],
)
def test_bad_delegate_permissions_are_refused_with_a_reason_and_next_step(
    tmp_path: Path, permissions: dict[str, Any], words: list[str]
) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["delegates"] = {"permissions": permissions}
    dump_yaml(tmp_path / "config.yaml", global_data)
    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)
    text = str(exc_info.value)
    assert "delegates.permissions" in text
    for word in words:
        assert word in text
