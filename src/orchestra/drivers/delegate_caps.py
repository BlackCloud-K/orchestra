"""What each vendor's CLI can do when Orchestra runs it as a background delegate (T-172).

Layer ``delegate`` of the capability directory: a declaration per vendor, not a runtime check.
Every entry names its basis. ``measured`` points at a probe or test result kept in this
repository (with its date); ``vendor_declared`` at the vendor's documentation or protocol;
anything without a basis is ``unknown``, never a guess. The table says what the CLI can do;
whether a delegate may do it now depends on the user's grant (``current`` layer) and is not
decided here. Pure data: no CLI is started.
"""

from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import CapabilityItem, CapabilitySource, CapabilityValue

A0 = "notes/a0-preauth-probe.md (A0 probe, 2026-12-13)"
R5 = "notes/r5-capability-probe.md (R5 probe, 2026-12-16)"
R6 = "notes/r6-delegate-followups.md (R6 probe, 2026-12-16)"
DESIGN_56 = "docs/design.md section 0 (local delegate trial, 2026-12)"


def _item(
    name: str, value: CapabilityValue, source: CapabilitySource, note: str | None = None
) -> CapabilityItem:
    return CapabilityItem(name=name, layer="delegate", value=value, source=source, note=note)


_MCP_NOTE = (
    f"{A0}: a single named MCP tool can be opened per vendor; only the tools listed in "
    "delegates.permissions.mcp_tools, never Orchestra's own"
)
_FILES = f"{A0} section 1: read and write of the granted directories opens in all three CLIs"
_SHELL = f"{A0} section 1, class 2: build, test and run commands pass (needs level extended)"
_RESUME = f"{A0} section 1: a resumed session works when the grant is sent again"

_TABLE: dict[Vendor, tuple[CapabilityItem, ...]] = {
    Vendor.CLAUDE: (
        _item("shell", "yes", "measured", _SHELL),
        _item("file_read_write", "yes", "measured", _FILES),
        _item(
            "web_search",
            "yes",
            "measured",
            f"{R5}: a delegate turn recorded a WebSearch tool call (haiku, effort low)",
        ),
        _item(
            "web_fetch",
            "yes",
            "measured",
            f"{R5}: a delegate turn recorded a WebFetch call on a public page; a page that "
            "resolved to localhost failed in the tool, not for lack of permission",
        ),
        _item("mcp", "yes", "measured", _MCP_NOTE),
        _item(
            "native_subagents",
            "yes",
            "measured",
            f"{R5}: a delegate turn recorded an Agent tool call; also {DESIGN_56}",
        ),
        _item("session_resume", "yes", "measured", _RESUME),
        _item(
            "image_input",
            "yes",
            "measured",
            f"{R5}: the image path named in the prompt was opened with the Read tool and the "
            "random word drawn on it was read back correctly",
        ),
        _item(
            "project_instructions",
            "yes",
            "vendor_declared",
            "reads CLAUDE.md of the working directory (launched with --setting-sources "
            "project,local, drivers/claude/launch.py)",
        ),
    ),
    Vendor.CODEX: (
        _item(
            "shell",
            "yes",
            "measured",
            f"{_SHELL}; the sandbox keeps .git read-only and has no network: {R6} recorded "
            "git commit failing on .git/index.lock (running it outside the sandbox was "
            "declined, nobody approves in the background) and curl to a public page failing; "
            "web pages go through the built-in web tool instead",
        ),
        _item("file_read_write", "yes", "measured", _FILES),
        _item(
            "web_search",
            "yes",
            "measured",
            f"{R5}: a delegate turn recorded a webSearch item (gpt-6-luna, effort low)",
        ),
        _item(
            "web_fetch",
            "yes",
            "measured",
            f"{R5}: no separate fetch tool; a webSearch item with the action openPage opened a "
            "public page",
        ),
        _item("mcp", "yes", "measured", _MCP_NOTE),
        _item(
            "native_subagents",
            "yes",
            "measured",
            f"{R5}: subAgentActivity and collabAgentToolCall items were recorded, but only when "
            "the prompt required a sub-agent; asked to delegate in general, the model did the "
            "work itself",
        ),
        _item("session_resume", "yes", "measured", _RESUME),
        _item(
            "image_input",
            "yes",
            "measured",
            f"{R5}: an imageView item for the path named in the prompt was recorded and the "
            "random word drawn on it was read back correctly (the driver shows no tool step "
            "for it)",
        ),
        _item(
            "project_instructions",
            "yes",
            "vendor_declared",
            "reads AGENTS.md of the working directory (drivers/caps.py reads_agents_md)",
        ),
    ),
    Vendor.AGY: (
        _item("shell", "yes", "measured", _SHELL),
        _item("file_read_write", "yes", "measured", _FILES),
        _item(
            "web_search",
            "yes",
            "measured",
            f"{R5}: a delegate turn recorded a web search tool call (hydrogen, effort low)",
        ),
        _item(
            "web_fetch",
            "yes",
            "measured",
            f"{R6}: no dedicated fetch tool was called in two runs, but asked to get a public "
            "page by any means it downloaded it with a shell command (Invoke-WebRequest) and "
            "returned the page's real heading",
        ),
        _item("mcp", "yes", "measured", f"{_MCP_NOTE}; fake MCP server received the call"),
        _item(
            "native_subagents",
            "yes",
            "measured",
            f"{R5}: a delegate turn recorded an invoke_subagent tool call",
        ),
        _item("session_resume", "yes", "measured", _RESUME),
        _item(
            "image_input",
            "yes",
            "measured",
            f"{R5}: the image path named in the prompt was opened with the file tool and the "
            "random word drawn on it was read back correctly",
        ),
        _item(
            "project_instructions",
            "yes",
            "vendor_declared",
            "reads AGENTS.md of the working directory (drivers/caps.py reads_agents_md)",
        ),
    ),
}


def delegate_capabilities(vendor: Vendor) -> tuple[CapabilityItem, ...]:
    """The declaration for ``vendor`` (layer ``delegate``)."""
    return _TABLE[vendor]


KEY_CAPABILITIES: tuple[str, ...] = (
    "shell",
    "file_read_write",
    "web_search",
    "web_fetch",
    "mcp",
    "native_subagents",
    "session_resume",
    "image_input",
)
"""The ones the compact view names."""
