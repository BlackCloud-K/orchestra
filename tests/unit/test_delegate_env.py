"""A personal delegate's environment (NFR-11, P0-10 sentinel test, T-088)."""

import pytest

from orchestra.drivers.delegate_env import (
    DELEGATE_STRIP_NAMES,
    DELEGATE_STRIP_PREFIXES,
    DELEGATED_ENV,
    delegate_env,
    is_delegate_stripped,
)
from orchestra.drivers.process import AGENT_MARKER_PREFIXES

PARENT_SESSION = {
    "CLAUDECODE": "1",
    "CLAUDE_CODE_SESSION_ID": "sentinel-parent-session",
    "CLAUDE_CODE_ENTRYPOINT": "sentinel-entrypoint",
    "CODEX_THREAD_ID": "sentinel-thread",
    "AI_AGENT": "sentinel-agent",
    "CLAUDE_PROJECT_DIR": "sentinel-dir",
    "CODEX_SANDBOX": "sentinel-sandbox",
    "GEMINI_CLI": "1",
}
PARENT_AUTH = {
    "CLAUDE_CODE_OAUTH_TOKEN": "sentinel-oauth",
    "CODEX_INTERNAL_ORIGINATOR_OVERRIDE": "sentinel-originator",
}
ORCHESTRA_INTERNAL = {
    "ORCHESTRA_TASK_TOKEN": "sentinel-task-token",
    "ORCHESTRA_PROJECT": "sentinel-project",
    "orchestra_seat_token": "sentinel-seat",
    "ORCHESTRA_DELEGATED": "0",
}
USER_PLAIN = {
    "SENTINEL_USER_VAR": "keep-me",
    "GITHUB_TOKEN": "user-own-token",
    "OPENAI_API_KEY": "user-own-key",
    "ANTHROPIC_API_KEY": "user-own-key",
    "MY_MCP_SERVER_KEY": "user-own-key",
    "CODEX_HOME": "C:\\Users\\u\\.codex",
    "CLAUDE_CONFIG_DIR": "C:\\Users\\u\\.claude",
}
TOOLCHAIN = {
    "PATH": "C:\\bin;C:\\tools",
    "Path": "C:\\bin",
    "HOME": "C:\\Users\\u",
    "USERPROFILE": "C:\\Users\\u",
    "HTTPS_PROXY": "http://proxy.invalid:8080",
    "NO_PROXY": "localhost",
    "JAVA_HOME": "C:\\jdk",
    "UV_CACHE_DIR": "C:\\cache",
}


def test_p0_10_sentinels() -> None:
    base = {**PARENT_SESSION, **PARENT_AUTH, **ORCHESTRA_INTERNAL, **USER_PLAIN, **TOOLCHAIN}
    snapshot = dict(base)
    env = delegate_env(base)
    for removed in (*PARENT_SESSION, *PARENT_AUTH, *ORCHESTRA_INTERNAL):
        if removed != DELEGATED_ENV:
            assert removed not in env, removed
    for kept in (USER_PLAIN, TOOLCHAIN):
        for name, value in kept.items():
            assert env.get(name) == value, name
    assert env[DELEGATED_ENV] == "1"
    assert base == snapshot  # the input is not changed
    assert env is not base


def test_only_the_mark_is_added() -> None:
    assert delegate_env({}) == {DELEGATED_ENV: "1"}
    assert delegate_env({"PATH": "x"}) == {"PATH": "x", DELEGATED_ENV: "1"}


@pytest.mark.parametrize("prefix", DELEGATE_STRIP_PREFIXES)
def test_every_prefix_is_removed_in_any_case(prefix: str) -> None:
    for name in (f"{prefix}X", f"{prefix}X".lower()):
        assert is_delegate_stripped(name)


@pytest.mark.parametrize("name", sorted(DELEGATE_STRIP_NAMES))
def test_every_exact_name_is_removed_in_any_case(name: str) -> None:
    assert is_delegate_stripped(name)
    assert is_delegate_stripped(name.lower())


def test_the_agent_marker_prefixes_are_covered() -> None:
    assert set(AGENT_MARKER_PREFIXES) <= set(DELEGATE_STRIP_PREFIXES)
    assert "ORCHESTRA_" in DELEGATE_STRIP_PREFIXES


@pytest.mark.parametrize(
    "name",
    ["GITHUB_TOKEN", "NPM_TOKEN", "AWS_SECRET_ACCESS_KEY", "OPENAI_API_KEY", "SSH_AUTH_SOCK"],
)
def test_names_are_not_judged_by_token_or_key(name: str) -> None:
    assert not is_delegate_stripped(name)


@pytest.mark.parametrize(
    "name",
    [
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_GIT_BASH_PATH",
        "claude_code_shell",
    ],
)
def test_user_claude_code_settings_stay(name: str) -> None:
    env = delegate_env({name: "sentinel-user-setting", "CLAUDE_CODE_SESSION_ID": "sentinel-parent"})
    assert env[name] == "sentinel-user-setting"
    assert "CLAUDE_CODE_SESSION_ID" not in env
