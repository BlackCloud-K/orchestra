"""Configuration schemas for global, routing, and project config (architecture.md 7)."""

import re
from enum import StrEnum
from pathlib import Path
from typing import Annotated, Literal, Self, cast

from pydantic import Field, StringConstraints, model_validator

from orchestra.schemas.common import FrozenModel, Vendor
from orchestra.schemas.payloads import LEGACY_GEMINI, ChatMember

ModelAlias = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]+$")]
"""Short alias for a model inside a vendor block, e.g. ``sol`` or ``opus``."""

ModelRefStr = Annotated[str, StringConstraints(pattern=r"^[a-z]+/[A-Za-z0-9_.-]+$")]
"""Reference to a vendor's model alias, e.g. ``codex/sol``."""

LadderRungStr = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_.-]+/[a-z]+$")]
"""One rung in a vendor's capability ladder, e.g. ``sol/medium``."""


def mcp_server_key(name: str) -> str:
    """An MCP server name as compared: lower case, every character that is not a letter or a
    digit replaced by ``_`` (Claude Code rewrites such characters in the names of its tools)."""
    return re.sub(r"[^a-z0-9]", "_", name.lower())


class StartRung(StrEnum):
    """Where on a vendor's ladder a task type starts."""

    TOP = "top"
    MIDDLE = "middle"
    BOTTOM = "bottom"


class TaskSize(StrEnum):
    """Coarse task size buckets used for initial quota cost estimates."""

    S = "S"
    M = "M"
    L = "L"


class ModelRef(FrozenModel):
    """Parsed ``<vendor>/<model_alias>`` reference."""

    vendor: Vendor
    model: ModelAlias

    @classmethod
    def parse(cls, raw: str) -> "ModelRef":
        """Parse ``vendor/model`` into a :class:`ModelRef`.

        Raises ``ValueError`` if ``raw`` is malformed or uses an unknown vendor.
        """
        vendor_part, sep, model_part = raw.partition("/")
        if not sep or not vendor_part or not model_part or "/" in model_part:
            raise ValueError(f"invalid model reference {raw!r}; expected '<vendor>/<model>'")
        return cls(vendor=Vendor(vendor_part), model=model_part)


class LadderRung(FrozenModel):
    """Parsed ``<model_alias>/<effort>`` rung."""

    model: ModelAlias
    effort: Annotated[str, Field(min_length=1)]

    @classmethod
    def parse(cls, raw: str) -> "LadderRung":
        """Parse ``model/effort`` into a :class:`LadderRung`."""
        model_part, sep, effort_part = raw.partition("/")
        if not sep or not model_part or not effort_part or "/" in effort_part:
            raise ValueError(f"invalid ladder rung {raw!r}; expected '<model>/<effort>'")
        return cls(model=model_part, effort=effort_part)


# ---------------------------------------------------------------------------- config.yaml


class ModelEntry(FrozenModel):
    """One model entry under ``vendors.<vendor>.models.<alias>``."""

    id: Annotated[str, Field(min_length=1)]
    tier: Annotated[int, Field(ge=1)]


class VendorConfig(FrozenModel):
    """Model catalog, allowed efforts, ceiling, and restrictions for one vendor."""

    models: dict[ModelAlias, ModelEntry]
    efforts: tuple[Annotated[str, Field(min_length=1)], ...]
    ceiling: ModelAlias | None = None
    deny: tuple[str, ...] = ()
    allow_only: tuple[ModelAlias, ...] | None = None
    command: Annotated[str, Field(min_length=1)] | None = None


class ReservePctConfig(FrozenModel):
    """Quota percentage reserved for interactive / emergency use."""

    weekly: float
    five_hour: float


class ConcurrencyConfig(FrozenModel):
    """Per-vendor and total concurrent worker limits."""

    codex: Annotated[int, Field(ge=0)]
    claude: Annotated[int, Field(ge=0)]
    agy: Annotated[int, Field(ge=0)]
    total: Annotated[int, Field(ge=1)]


class TimeoutsConfig(FrozenModel):
    """Worker execution timeouts in minutes."""

    task_max_minutes: Annotated[int, Field(gt=0)]
    stall_minutes: Annotated[int, Field(gt=0)]


class SessionReuseConfig(FrozenModel):
    """Brain/worker session reuse thresholds for one vendor."""

    max_idle_minutes: Annotated[int, Field(ge=0)]
    max_context_tokens: Annotated[int, Field(gt=0)]


class NightConfig(FrozenModel):
    """Night-mode quota budget."""

    budget_pct: float


class QuotaConfig(FrozenModel):
    """Quota service settings (architecture.md 7.1, QTA-01/10). Every field has a default,
    so a ``config.yaml`` without a ``quota`` section keeps loading."""

    pause_at_used_pct: Annotated[float, Field(ge=0, le=100)] = 95
    """A window used at or above this stops new dispatches to its vendor."""
    resume_delay_minutes: Annotated[int, Field(ge=0)] = 10
    """How long after the reported reset the kernel refreshes the quota and resumes."""
    read_interval_minutes: Annotated[int, Field(gt=0)] = 10
    """Idle read period; also the retry delay when a refresh still shows no quota."""
    cached_token_weight: Annotated[float, Field(ge=0, le=1)] = 0.1
    """How much a prompt-cache hit counts next to a fresh input token in the conversion."""
    task_redline_pct: Annotated[float, Field(ge=0, le=100)] = 20
    """A task whose estimated share of a pool's weekly quota is above this needs the user's
    approval before it is dispatched (DEC-03, QTA-04). The estimate is the task size's weekly
    entry in ``cost_estimates`` of ``routing.yaml``."""


class RetryConfig(FrozenModel):
    """Automatic retries (TSK-10, NFR-02). A ``config.yaml`` without ``retry`` keeps loading."""

    max_auto: Annotated[int, Field(ge=0)] = 1
    """How often the kernel retries a task by itself after a transient error, or after a restart
    in night mode for an idempotent task. 0 turns automatic retries off."""


class IntegrationConfig(FrozenModel):
    """Merging verified work into the integration branch (REV-03). A ``config.yaml`` without
    ``integration`` keeps loading."""

    auto_on_verified: bool = False
    """``True``: the kernel requests the merge of every task as soon as it is verified.
    ``False``: the user (or the conductor) asks for it with ``orchestra integrate``."""


class BrainDefault(FrozenModel):
    """The model alias and thinking effort a chat brain starts with (CON-06)."""

    model: ModelAlias
    effort: Annotated[str, Field(min_length=1)]


DEFAULT_ASK_COMMANDS: tuple[str, ...] = (
    "git push *",
    "git reset --hard *",
    "git branch -d *",
    "git branch -D *",
    "git branch --delete *",
    "git clean *",
    "git rm -r *",
    "git rm -f *",
    "rm -rf *",
    "rm -fr *",
    "rm -r *",
    "rm -R *",
    "Remove-Item * -Recurse*",
    "rd /s *",
    "rmdir /s *",
    "del /s *",
    "rm *[*]*",
)
"""Command patterns that always go to the user, whatever else is allowed (case does not matter;
``*`` is any text; a pattern ending in `` *`` also matches the bare command). Merging into the
mainline branch is judged separately because it depends on the checked-out branch."""
DEFAULT_MAINLINE_BRANCHES: tuple[str, ...] = ("main", "master")


class BrainPermissionsConfig(FrozenModel):
    """What the chat brains' CLIs may do without asking (T-079). A ``config.yaml`` without
    ``chat.permissions`` keeps loading with these defaults."""

    ask_commands: tuple[Annotated[str, Field(min_length=1)], ...] = DEFAULT_ASK_COMMANDS
    """Shell command patterns that always go to the user on a console card (case does not
    matter, ``*`` is any text). Installing dependencies is not on the list: it needs no
    question."""
    mainline_branches: tuple[Annotated[str, Field(min_length=1)], ...] = DEFAULT_MAINLINE_BRANCHES
    """A ``git merge`` while one of these is checked out goes to the user."""
    ask_outside_project: bool = True
    """Writing a path outside the project (and the work-order workspaces) goes to the user."""
    wait_minutes: Annotated[float, Field(gt=0, le=1440)] = 1
    """How long a question waits for the user before the brain is told to carry on with
    other work; the card stays on the console."""
    reuse_minutes: Annotated[float, Field(gt=0, le=1440)] = 30
    """After the user allows a call, the same brain in the same thread may run the identical
    call once more within this many minutes without a new card (T-080)."""
    allow_mcp_servers: tuple[Annotated[str, Field(min_length=1)], ...] = ()
    """MCP servers (other than the kernel's own) whose tools need no question (T-084). Names
    match without regard to case, and a character other than a letter or digit counts as ``_``
    (Claude Code rewrites such characters in tool names). Only MCP tool calls are affected:
    the rules that protect ``.orchestra/``, the state directory and tokens stay."""


class McpServerSpec(FrozenModel):
    """An MCP server the kernel hands to the hosted Gemini (T-084)."""

    name: Annotated[str, Field(min_length=1)]
    command: Annotated[str, Field(min_length=1)]
    args: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)


class ChatConfig(FrozenModel):
    """The project's group chat (CHT-03, CHT-04). A ``config.yaml`` without ``chat`` keeps
    loading."""

    default_member: ChatMember = ChatMember.CLAUDE
    """Who answers a message that mentions nobody when the commander is not in the chat."""
    sequential_order: tuple[ChatMember, ...] = (
        ChatMember.CLAUDE,
        ChatMember.GEMINI,
        ChatMember.CODEX,
    )
    """Who answers first when the user asks for every answer one after the other; also who is
    asked by "all". A brain left out is not asked. Each brain at most once, at least two."""
    enabled: bool = True
    """``False``: the kernel hosts no chat brains (the chat still records messages)."""
    claude: BrainDefault = BrainDefault(model="opus", effort="high")
    gemini: BrainDefault = BrainDefault(model="hydrogen", effort="medium")
    codex: BrainDefault = BrainDefault(model="gpt-6.2-sol", effort="medium")
    """What each brain starts with until the user chooses otherwise; the model alias and effort
    must be on the vendor's whitelist (``vendors.<vendor>``). Before T-076 this key was called
    ``hydrogen``; the old key is still read."""
    wake_settle_seconds: Annotated[int, Field(gt=0)] = 5
    """A hosted commander is woken once the newest event that needs it is this old, so a burst
    of events becomes one wake (T-045)."""
    wake_max_hold_seconds: Annotated[int, Field(gt=0)] = 30
    """The longest the oldest such event is held back, so a steady trickle cannot starve a wake."""
    permissions: BrainPermissionsConfig = BrainPermissionsConfig()
    """The brains' tool permissions (T-079)."""
    gemini_mcp_servers: tuple[McpServerSpec, ...] = ()
    """MCP servers started for the hosted Gemini besides the kernel's own (T-084). The hosted
    Gemini uses an Antigravity configuration of Orchestra's own, so the servers the user set up
    in Antigravity are not visible to it; list the ones it should have here. Listing a server
    does not allow its tools: add its name to ``permissions.allow_mcp_servers`` for that."""

    @model_validator(mode="before")
    @classmethod
    def _old_key(cls, data: object) -> object:
        """Read the old ``hydrogen`` key as ``gemini`` (T-076)."""
        if isinstance(data, dict) and LEGACY_GEMINI in data:
            found = cast("dict[str, object]", data)
            if "gemini" in found:
                raise ValueError(
                    "chat has both 'hydrogen' (the old name) and 'gemini'; keep only 'gemini'"
                )
            return {("gemini" if k == LEGACY_GEMINI else k): v for k, v in found.items()}
        return cast("object", data)

    @model_validator(mode="after")
    def _gemini_servers(self) -> Self:
        seen: set[str] = set()
        for server in self.gemini_mcp_servers:
            key = server.name.lower()
            if key == "orchestra":
                raise ValueError(
                    "chat.gemini_mcp_servers must not use the name 'orchestra': it is the "
                    "kernel's own server and is always added. Rename the entry."
                )
            if key in seen:
                raise ValueError(
                    f"chat.gemini_mcp_servers lists the name {server.name!r} twice. Give each "
                    "server a name of its own."
                )
            seen.add(key)
        return self

    @model_validator(mode="after")
    def _brains_only(self) -> Self:
        if not self.default_member.is_brain:
            raise ValueError("chat.default_member must be 'claude', 'gemini' or 'codex'")
        order = self.sequential_order
        if (
            len(order) < 2
            or len(set(order)) != len(order)
            or not all(member.is_brain for member in order)
        ):
            raise ValueError(
                "chat.sequential_order must list at least two of 'claude', 'gemini' and "
                "'codex', each once"
            )
        if self.wake_max_hold_seconds < self.wake_settle_seconds:
            raise ValueError("chat.wake_max_hold_seconds must not be below wake_settle_seconds")
        return self


class NotificationsConfig(FrozenModel):
    """Notifications the kernel sends by itself (T-084). A ``config.yaml`` without
    ``notifications`` keeps loading."""

    desktop: bool = True
    """Show a Windows notification when something waits for the user (an approval, a work order
    that failed or asks a question, the morning report), with or without a console window open."""


PreauthLevel = Literal["off", "basic", "extended"]
"""How much a personal delegate may do without asking (COOP-16): ``off`` adds nothing to the
vendors' own settings, ``basic`` opens class 1 (read and write the granted directories, web
search and fetch, skills, native sub-agents, the listed MCP tools), ``extended`` adds class 2
(the normal development shell; Codex also gets network access)."""

_MCP_TOOL = re.compile(r"^[^/\s*]+/[^/\s*]+$")


class DelegatePermissionsConfig(FrozenModel):
    """The pre-authorization of personal delegates (COOP-16, T-105). Class 3 (push, publishing,
    recursive deletes, vendor and credential folders) is never granted."""

    level: PreauthLevel = "extended"
    """The personal trial opens classes 1 and 2 (the user's decision of 2026-12-13); an
    installer will let the user choose later."""
    extra_dirs: tuple[Path, ...] = ()
    """Directories a delegate may read and write besides its working directory; absolute."""
    mcp_tools: tuple[str, ...] = ()
    """MCP tools a delegate may call without asking, each written ``server/tool``."""

    @model_validator(mode="after")
    def _check(self) -> Self:
        for path in self.extra_dirs:
            if not path.is_absolute():
                raise ValueError(
                    f"delegates.permissions.extra_dirs has the relative path {str(path)!r}: a "
                    "delegate's directory must not depend on where the service starts. Write "
                    "the full path, for example 'C:\\Users\\me\\shared'."
                )
        for tool in self.mcp_tools:
            if not _MCP_TOOL.match(tool):
                raise ValueError(
                    f"delegates.permissions.mcp_tools has {tool!r}, which is not 'server/tool'"
                    " (one '/', no spaces, no '*'). Write each tool as the server name as "
                    "registered, a '/', and the tool name, for example 'github/get_issue'."
                )
            if mcp_server_key(tool.partition("/")[0]) == "orchestra":
                raise ValueError(
                    f"delegates.permissions.mcp_tools has {tool!r}: Orchestra's own tools stay "
                    "closed to delegates so they cannot dispatch again (COOP-07). Remove the "
                    "entry."
                )
        return self


class DelegatesConfig(FrozenModel):
    """Personal delegates (COOP-16). A ``config.yaml`` without ``delegates`` keeps loading."""

    permissions: DelegatePermissionsConfig = DelegatePermissionsConfig()


class ConsoleIdleConfig(FrozenModel):
    """Minutes a member process may stay idle before it is recycled (13.5); provisional."""

    claude: Annotated[int, Field(gt=0)] = 30
    codex: Annotated[int, Field(gt=0)] = 10
    agy: Annotated[int, Field(gt=0)] = 5


class ConsoleConfig(FrozenModel):
    """Personal Console V2 (architecture 13.8). On by default (T-184); a user who writes
    ``enabled: false`` gets the 404-with-reason routes and nothing else changes. Values
    provisional."""

    enabled: bool = True
    port: Annotated[int, Field(ge=0, le=65535)] = 47615
    """The port the personal service prefers (T-160), so a bookmark of the Console page keeps
    working across restarts. Taken by another program: a free port is used instead. 0: always a
    free port. An explicit ``--port`` wins."""
    max_live_sessions: Annotated[int, Field(gt=0)] = 6
    """Member processes open at once; independent of ``concurrency`` (the ask queue)."""
    idle_minutes: ConsoleIdleConfig = ConsoleIdleConfig()
    max_delivery_chars: Annotated[int, Field(gt=0)] = 200_000
    stop_confirm_seconds: Annotated[int, Field(gt=0)] = 30
    approval_minutes: Annotated[int, Field(gt=0)] = 30
    """An unanswered approval expires (a refusal) after this long."""
    progress_seconds: Annotated[int, Field(gt=0)] = 2
    """At most one ``console.turn_progress`` (and partial-answer checkpoint) per turn per
    this many seconds."""


class GlobalConfig(FrozenModel):
    """Global kernel configuration loaded from ``config.yaml`` (architecture.md 7.1)."""

    vendors: dict[Vendor, VendorConfig]
    reserve_pct: ReservePctConfig
    concurrency: ConcurrencyConfig
    timeouts: TimeoutsConfig
    wake_batch_seconds: Annotated[int, Field(gt=0)]
    review_max_rounds: Annotated[int, Field(ge=0)] = 2
    """Deprecated (T-063): reviews no longer start by themselves or loop into fix tasks, so
    nothing reads this. Older config files that still set it keep loading."""
    session_reuse: dict[Vendor, SessionReuseConfig]
    night: NightConfig
    quota: QuotaConfig = QuotaConfig()
    retry: RetryConfig = RetryConfig()
    integration: IntegrationConfig = IntegrationConfig()
    cautious_models: tuple[Annotated[str, StringConstraints(min_length=1)], ...] = (
        "astra",
        "fable",
    )
    """Cautious models (T-076): a name matches when it appears, in any case, in a model's alias,
    id or display name. The router never picks one by itself; a work order that pins one needs
    ``routing.confirm_cautious`` with the user's words. The kernel bans no model."""
    chat: ChatConfig = ChatConfig()
    notifications: NotificationsConfig = NotificationsConfig()
    delegates: DelegatesConfig = DelegatesConfig()
    console: ConsoleConfig = ConsoleConfig()


# ---------------------------------------------------------------------------- routing.yaml


class RoleRoute(FrozenModel):
    """Primary model and ordered fallbacks for a role."""

    primary: ModelRefStr
    fallback: tuple[ModelRefStr, ...] = ()


class ReviewRoute(FrozenModel):
    """Candidate models and selection rule for peer review."""

    candidates: tuple[ModelRefStr, ...]
    rule: Annotated[str, Field(min_length=1)]


class RolesConfig(FrozenModel):
    """Routing targets for each operational role."""

    execute: RoleRoute
    research: RoleRoute
    review: ReviewRoute
    plan: RoleRoute


class StartRungConfig(FrozenModel):
    """Initial ladder rung by task kind."""

    foundation: StartRung
    explore: StartRung
    experiment: StartRung
    default: StartRung


CostEstimatePair = tuple[Annotated[float, Field(ge=0)], Annotated[float, Field(ge=0)]]


class RoutingConfig(FrozenModel):
    """Global routing rules loaded from ``routing.yaml`` (architecture.md 7.2)."""

    roles: RolesConfig
    ladders: dict[Vendor, tuple[LadderRungStr, ...]]
    start_rung: StartRungConfig
    exploration_pct: float
    cost_estimates: dict[TaskSize, dict[Vendor, CostEstimatePair]]


# ---------------------------------------------------------------------------- project.yaml


class ProjectConfig(FrozenModel):
    """Project-level configuration stored in ``.orchestra/project.yaml``."""

    name: Annotated[str, Field(min_length=1)]
    default_brain: Vendor = Vendor.CLAUDE
    routing_overrides: dict[str, ModelRefStr] = Field(default_factory=dict)
