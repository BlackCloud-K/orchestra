"""The version of what a chat brain is told (T-050).

A resumed session keeps the instructions, skill text and tool definitions it started with. The
version is a hash of all three: a stored session whose version differs from the current one is
not resumed, a new session is opened instead.
"""

# ruff: noqa: RUF001

import hashlib
import json
from importlib.resources import files

from orchestra.mcp.tools import TOOL_SPECS

COMMANDER_SKILL = "orchestra-commander"
UPDATED_NOTICE = "系统说明已更新，先用 mission_status 了解当前状态。"
"""The line that opens the first turn of a session started because the version changed."""


def commander_skill_text() -> str:
    resource = files("orchestra.defaults").joinpath("skills", COMMANDER_SKILL, "SKILL.md")
    return resource.read_text(encoding="utf-8")


def instructions_version(instructions: str) -> str:
    """A short hash of ``instructions`` (the template, without the member's name), the commander
    skill and the tool definitions."""
    tools = [spec.to_mcp_tool() for spec in TOOL_SPECS]
    digest = hashlib.sha256()
    for part in (
        instructions,
        commander_skill_text().replace("\r\n", "\n"),
        json.dumps(tools, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
    ):
        digest.update(part.encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()[:16]
