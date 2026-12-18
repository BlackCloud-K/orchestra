"""Initial capability table from architecture 3.10 and the M0 probes."""

from orchestra.drivers.base import Capabilities
from orchestra.schemas.common import Vendor

CLAUDE_CAPABILITIES = Capabilities(
    steer=True,
    quota_command="get_usage",
    quota_precision="tenths",
    wakeable=True,
    user_message_hook=True,
    mcp_session_id="environment",
    reads_agents_md=True,
    skill_directories=(".claude/skills/",),
    concurrency=1,
    plugins=True,
)

CODEX_CAPABILITIES = Capabilities(
    steer=True,
    quota_command="account/rateLimits/read",
    quota_precision="integer",
    wakeable=None,
    user_message_hook=True,
    mcp_session_id="metadata",
    reads_agents_md=True,
    skill_directories=(".agents/skills/", ".codex/skills/"),
    sandbox="workspace-write",
    concurrency=2,
    plugins=True,
)

# agy uses ACP (``agy acp``) with ``session/cancel`` for clean interrupts (no process kill)
# and ``/usage`` for quota reading.
AGY_CAPABILITIES = Capabilities(
    steer=False,
    quota_command="/usage",
    quota_precision="noisy",
    wakeable=True,
    user_message_hook=False,
    mcp_session_id="metadata",
    reads_agents_md=True,
    skill_directories=(".agents/skills/", ".agent/skills/"),
    concurrency=2,
)


def capabilities_for(vendor: Vendor) -> Capabilities:
    return {
        Vendor.CLAUDE: CLAUDE_CAPABILITIES,
        Vendor.CODEX: CODEX_CAPABILITIES,
        Vendor.AGY: AGY_CAPABILITIES,
    }[vendor]
