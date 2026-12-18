"""The environment of a personal delegate (NFR-11, COOP-07, T-088).

A work-order executor gets the short whitelist of :mod:`orchestra.drivers.process`. A delegate
instead starts from the user's normal environment, so the user's toolchain and the variables
their other MCP servers depend on stay. Only what belongs to the parent agent's session, to its
own authorisation, or to Orchestra's internal identity and engineering permissions is removed,
by **name** (never by value, and never by a blanket "contains TOKEN or KEY": that would take the
user's own API keys and tool settings with it). Then ``ORCHESTRA_DELEGATED=1`` is added, which
makes the ``orchestra`` CLI and MCP server refuse to dispatch again.

Everything here is pure: no environment, file or log is read or written, and no value is ever
looked at beyond copying it.
"""

from collections.abc import Mapping

from orchestra.drivers.process import AGENT_MARKER_PREFIXES

DELEGATED_ENV = "ORCHESTRA_DELEGATED"
"""Set to ``1`` in every delegate process; see :mod:`orchestra.cli.guard`."""

ORCHESTRA_PREFIX = "ORCHESTRA_"

DELEGATE_STRIP_PREFIXES: tuple[str, ...] = (
    *AGENT_MARKER_PREFIXES,
    # Every Orchestra variable: the task token, the project, the delegate mark of a parent that
    # is itself a delegate, and whatever internal identity or permission comes later.
    ORCHESTRA_PREFIX,
    # Codex's internal run variables (originator override of the parent app-server).
    "CODEX_INTERNAL_",
    # The Claude Agent SDK's marks on the process it started (version, client app).
    "CLAUDE_AGENT_SDK_",
)
"""Names starting with one of these (case-insensitive) are removed. ``CLAUDECODE`` and
``CLAUDE_CODE_*`` cover Claude Code's session marks and its session OAuth token
(``CLAUDE_CODE_OAUTH_TOKEN``, ``CLAUDE_CODE_SESSION_ID``, ``CLAUDE_CODE_ENTRYPOINT``,
``CLAUDE_CODE_SSE_PORT``); ``CODEX_THREAD*`` the Codex thread id."""

DELEGATE_STRIP_NAMES: frozenset[str] = frozenset(
    {
        # Claude Code: the mark on its tool processes, and per-session hook variables.
        "AI_AGENT",
        "CLAUDE_PROJECT_DIR",
        "CLAUDE_ENV_FILE",
        # Codex: the sandbox marks it sets on the commands it runs.
        "CODEX_SANDBOX",
        "CODEX_SANDBOX_NETWORK_DISABLED",
        # Gemini CLI marks the commands it runs with this.
        "GEMINI_CLI",
    }
)
"""Exact names (case-insensitive) that are removed."""

DELEGATE_KEEP_NAMES: frozenset[str] = frozenset(
    {
        # Claude Code settings the user sets for every launch: the provider, its auth switches,
        # the shell, proxies and certificates, output limits and traffic switches. They share
        # the ``CLAUDE_CODE_`` prefix with the parent session's marks but belong to the user.
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_USE_VERTEX",
        "CLAUDE_CODE_USE_FOUNDRY",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
        "CLAUDE_CODE_SKIP_VERTEX_AUTH",
        "CLAUDE_CODE_SKIP_FOUNDRY_AUTH",
        "CLAUDE_CODE_GIT_BASH_PATH",
        "CLAUDE_CODE_SHELL",
        "CLAUDE_CODE_SHELL_PREFIX",
        "CLAUDE_CODE_CLIENT_CERT",
        "CLAUDE_CODE_CLIENT_KEY",
        "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
        "CLAUDE_CODE_API_KEY_HELPER_TTL_MS",
        "CLAUDE_CODE_MAX_OUTPUT_TOKENS",
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_DISABLE_TERMINAL_TITLE",
        "CLAUDE_CODE_IDE_SKIP_AUTO_INSTALL",
    }
)
"""Exact names (case-insensitive) kept although a strip prefix matches them (NFR-11: keep the
user's own settings). A name not listed here under a strip prefix is removed: an unknown
parent-session mark is the larger risk, and the report of T-088 lists the trade-off."""


def is_delegate_stripped(name: str) -> bool:
    """Whether a variable of this name is removed from a delegate's environment."""
    upper = name.upper()
    if upper in DELEGATE_KEEP_NAMES:
        return False
    return upper in DELEGATE_STRIP_NAMES or upper.startswith(DELEGATE_STRIP_PREFIXES)


def delegate_server_env(base: Mapping[str, str]) -> dict[str, str]:
    """A sanitized user environment for a shared delegate server (Codex app-server): keeps the
    user's normal environment and third-party MCP dependencies while stripping parent-agent
    identity, authorization, and Orchestra internal variables — without setting
    ``ORCHESTRA_DELEGATED`` at process level (that mark stays thread-scoped)."""
    return {name: value for name, value in base.items() if not is_delegate_stripped(name)}


def delegate_env(base: Mapping[str, str]) -> dict[str, str]:
    """A new environment for a delegate: ``base`` (the user's normal environment) without the
    variables :func:`is_delegate_stripped` names, plus ``ORCHESTRA_DELEGATED=1``. ``base`` is
    not changed."""
    env = delegate_server_env(base)
    env[DELEGATED_ENV] = "1"
    return env
