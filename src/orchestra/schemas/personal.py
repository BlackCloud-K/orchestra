"""Contracts of the personal service (COOP-06, COOP-18 to COOP-23, architecture 6.2, T-092).

* The four personal MCP tools: ``ask_models``, ``ask``, ``ask_get`` and ``ask_cancel``. Their
  inputs and results are fixed here; D1 implements the kernel side without changing a field.
* The model directory a caller reads before choosing (COOP-20): models, defaults and quota pools,
  each pool listed once however many models draw on it.
* The per-vendor default models the user sets (COOP-19), kept in the personal state directory.
* What the personal service says about itself (``GET /service``) and how it is stopped.
"""

from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import (
    AwareDatetime,
    BeforeValidator,
    Field,
    StringConstraints,
    WithJsonSchema,
    model_validator,
)

from orchestra.schemas.common import FrozenModel, NonEmptyStr, Vendor

# ---------------------------------------------------------------------------- waiting

DEFAULT_WAIT_SECONDS = 50
"""How long ``ask`` and ``ask_get`` wait for a result when the caller does not say."""

MAX_WAIT_SECONDS = 55
"""The longest wait a caller may ask for; a longer one runs as this and the result says so."""

HOST_DEADLINE_MARGIN_SECONDS = 5
"""How much shorter than a known host tool deadline a wait is kept."""


def effective_wait(requested: float | None, host_deadline: float | None = None) -> float:
    """The wait actually used: ``requested`` (default :data:`DEFAULT_WAIT_SECONDS`) clamped to
    :data:`MAX_WAIT_SECONDS`, and kept :data:`HOST_DEADLINE_MARGIN_SECONDS` below a known host
    deadline. ``0`` stays ``0`` (return at once). Pure."""
    wait = DEFAULT_WAIT_SECONDS if requested is None else max(0.0, float(requested))
    wait = min(wait, float(MAX_WAIT_SECONDS))
    if host_deadline is not None:
        wait = min(wait, max(0.0, host_deadline - HOST_DEADLINE_MARGIN_SECONDS))
    return wait


# ---------------------------------------------------------------------------- targets and ids


def _gemini_is_agy(value: object) -> object:
    """Gemini runs through agy, so ``gemini`` names the agy target (6.2.1)."""
    if isinstance(value, str) and value.strip().lower() == "gemini":
        return Vendor.AGY.value
    return value


AskTarget = Annotated[
    Vendor,
    BeforeValidator(_gemini_is_agy),
    WithJsonSchema(
        {
            "type": "string",
            "enum": ["claude", "codex", "agy", "gemini"],
            "description": "claude, codex, or agy (gemini is the same as agy)",
        }
    ),
]
"""A vendor to ask; ``gemini`` is accepted for agy."""


def parse_target(text: str) -> Vendor:
    """``text`` as a vendor (``gemini`` is agy); raises ``ValueError`` with the choices."""
    value = _gemini_is_agy(text.strip().lower())
    try:
        return Vendor(str(value))
    except ValueError:
        raise ValueError(
            f"'{text}' is not a vendor; use claude, codex, agy or gemini (the same as agy)"
        ) from None


AskId = Annotated[str, StringConstraints(pattern=r"^Q-\d+$")]
"""A personal request, e.g. ``Q-021``."""

RequestKey = Annotated[str, StringConstraints(min_length=1, max_length=200)]

ASK_GET_MAX_IDS = 20
"""The most ids one ``ask_get`` (or one delivery record) names."""
"""The caller's key that makes a retried submission return the original ids instead of
dispatching again."""

WaitSeconds = Annotated[
    float,
    Field(
        ge=0,
        description=(
            f"Seconds to wait for a result: default {DEFAULT_WAIT_SECONDS}, at most "
            f"{MAX_WAIT_SECONDS} (a longer value runs as {MAX_WAIT_SECONDS} and the result "
            "reports the wait actually used); 0 returns at once."
        ),
    ),
]


class AskStatus(StrEnum):
    """Where one personal request is (architecture 1.3)."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"
    INTERRUPTED = "interrupted"
    """The service stopped while it ran; the outcome is unknown and it is not dispatched again."""


TERMINAL_ASK_STATUSES: frozenset[AskStatus] = frozenset(
    {
        AskStatus.SUCCEEDED,
        AskStatus.PARTIAL,
        AskStatus.FAILED,
        AskStatus.CANCELLED,
        AskStatus.INTERRUPTED,
    }
)


# ---------------------------------------------------------------------------- tool inputs


class AskRequest(FrozenModel):
    """Input of ``ask`` (6.2): one target or two, a message, optional model and wait.

    There is no mode field: the target works with its own native tools and permissions."""

    target: AskTarget | None = None
    """One vendor; give either this or ``targets``."""
    targets: Annotated[tuple[AskTarget, ...], Field(min_length=1, max_length=2)] | None = None
    """One or two vendors that each answer the same message independently, each with its own
    default model."""
    prompt: NonEmptyStr
    """The message or task, as it should reach the target."""
    model: NonEmptyStr | None = None
    """An exact model id or alias for a single target; omit it to use that vendor's default."""
    effort: NonEmptyStr | None = None
    """Thinking effort for a single target, if the model supports it."""
    cwd: NonEmptyStr | None = None
    """Working directory for the target; materials and results stay where they are."""
    request_key: RequestKey | None = None
    """Reuse the same key when retrying the same request: it returns the original ids."""
    wait_seconds: WaitSeconds = DEFAULT_WAIT_SECONDS
    continue_from: AskId | None = None
    """Continue the session of this earlier request (COOP-24): one target, the same vendor,
    model, effort and working directory; omitted ones are taken from it."""

    @model_validator(mode="after")
    def _one_way_to_name_targets(self) -> Self:
        if self.target is not None and self.targets is not None:
            raise ValueError("give exactly one of 'target' or 'targets'")
        if self.continue_from is not None:
            if self.targets is not None and len(self.targets) > 1:
                raise ValueError(
                    "'continue_from' continues the session of one target; give 'target' or "
                    "omit it to keep the earlier request's target"
                )
            return self
        if self.target is None and self.targets is None:
            raise ValueError("give exactly one of 'target' or 'targets'")
        if self.targets is not None and len(set(self.targets)) != len(self.targets):
            raise ValueError("'targets' names a vendor twice; name each vendor once")
        many = self.targets is not None and len(self.targets) > 1
        if many and (self.model is not None or self.effort is not None):
            raise ValueError(
                "'model' and 'effort' apply to a single target; with two targets each uses its "
                "own default. To choose a model for each, send one ask per target"
            )
        return self

    def vendors(self) -> tuple[Vendor, ...]:
        """The targets, in the order given (none for a continuation that omits it)."""
        if self.target is not None:
            return (self.target,)
        return self.targets or ()


DeliveryRecord = Literal["now", "deferred"]
"""Who records the final results an MCP session's ``ask`` or ``ask_get`` returns as delivered
(COOP-26): the service, ``now``; or the MCP proxy, ``deferred``, with ``POST /asks:delivered``
once its reply reached the host, since a reply the host cancelled or never read delivers nothing
(M2 integration review, item 1). Only the proxy sets it; it is no tool argument."""


class AskSubmission(AskRequest):
    """``POST /asks``: an :class:`AskRequest` plus what only the MCP proxy fills in (T-106).

    ``host_cwd`` is the working directory of the harness the proxy runs under: the folder a
    model's ``cwd`` must stay inside (COOP-16). It is not a tool argument (the proxy validates
    the model's arguments as an :class:`AskRequest`, which refuses unknown fields), so a model
    cannot set it; nor ``delivery`` (:data:`DeliveryRecord`)."""

    host_cwd: NonEmptyStr | None = None
    delivery: DeliveryRecord = "now"


class AskGetRequest(FrozenModel):
    """Input of ``ask_get``: wait for one or several requests of this session."""

    id: AskId | None = None
    ids: Annotated[tuple[AskId, ...], Field(min_length=1, max_length=ASK_GET_MAX_IDS)] | None = None
    until: Literal["any", "all"] = "any"
    """With several ids: return when any of them (default) or all of them are finished."""
    wait_seconds: WaitSeconds = DEFAULT_WAIT_SECONDS

    @model_validator(mode="after")
    def _one_way_to_name_ids(self) -> Self:
        if (self.id is None) == (self.ids is None):
            raise ValueError("give exactly one of 'id' or 'ids'")
        return self

    def all_ids(self) -> tuple[str, ...]:
        if self.id is not None:
            return (self.id,)
        return self.ids or ()


class AskGetSubmission(AskGetRequest):
    """``POST /asks:get``: an :class:`AskGetRequest` plus how its delivery is recorded."""

    delivery: DeliveryRecord = "now"


class AskCancelRequest(FrozenModel):
    """Input of ``ask_cancel``: cancel one request of this session."""

    id: AskId


# ---------------------------------------------------------------------------- tool results


DenialKind = Literal["no_approval", "policy"]
"""Why an action was refused (COOP-17, T-106): ``no_approval``, the delegate asked for an
approval and its driver refused it because nobody can approve in the background; ``policy``, a
rule refused it or the cause is not reported (Claude's ``permission_denials`` cannot tell)."""


class DeniedAction(FrozenModel):
    """An action the target was refused, as far as it can be observed (COOP-17). ``kind`` is
    ``None`` in records written before it existed: read as ``policy`` (the cause unknown)."""

    action: NonEmptyStr
    reason: str | None = None
    kind: DenialKind | None = None


class ModelReport(FrozenModel):
    """The three models of a request (COOP-23); ``None`` means unknown, never a guess."""

    requested: str | None = None
    """What the caller or the user named; ``None`` when omitted."""
    resolved: str | None = None
    """What the configuration resolved it to (the named model, or the vendor's default)."""
    observed: str | None = None
    """What the vendor reported it actually ran."""


class FileChange(FrozenModel):
    """One path that differs between two ``git status`` looks around a run (T-173)."""

    path: str
    status: str
    """The two-letter ``git status --porcelain`` code (``??`` new, `` M`` modified, ...), or
    ``--`` for a path listed before the run and no longer listed after it."""


class AskReceipt(FrozenModel):
    """Recorded facts about how a finished request ended (T-173); nothing is inferred."""

    changes: tuple[FileChange, ...] | None = None
    """Paths whose git status differs before and after the run; ``None`` when the working
    directory is not a git work tree or git could not be read."""
    changes_total: int = 0
    """How many paths differ in all (``changes`` may be cut)."""
    changes_note: str | None = None
    """What the list is: changes in the working directory during the run, other writers
    included."""
    steps: int | None = None
    """Tool calls (steps) the driver recorded for a request that did not succeed: not the steps
    of the task itself."""
    resumes_at: AwareDatetime | None = None
    """When the vendor's quota resumes, if the service already knows."""
    can_continue: bool | None = None
    """For a request that did not succeed: whether its session may be continued now."""
    continuation: str | None = None
    """How to continue it (``continue_from``), or why it cannot be continued."""


class AskItem(FrozenModel):
    """One target's request and, once finished, its result."""

    id: AskId
    target: Vendor
    status: AskStatus
    model: ModelReport = ModelReport()
    effort: str | None = None
    answer: str | None = None
    path: str | None = None
    """Where the target left its result, if it saved one."""
    denied_actions: tuple[DeniedAction, ...] = ()
    reason: str | None = None
    """Why it failed, was interrupted, or still waits (e.g. the vendor's quota is paused)."""
    hint: str | None = None
    receipt: AskReceipt | None = None
    """Recorded facts about the end of a finished request (T-173)."""


class AskResponse(FrozenModel):
    """Result of ``ask``: one item per target, in the order asked."""

    request_key: RequestKey
    items: tuple[AskItem, ...]
    wait_seconds: float
    """The wait actually used (a request above the limit is clamped)."""
    hint: str | None = None
    """What to do next, e.g. how to fetch the result later."""


class AskGetResponse(FrozenModel):
    """Result of ``ask_get``."""

    items: tuple[AskItem, ...]
    until: Literal["any", "all"]
    done: bool
    """Whether the ``until`` condition was met within the wait."""
    pending: tuple[AskId, ...] = ()
    """Ids not finished yet: ask for these only next time."""
    wait_seconds: float


class AskCancelResponse(FrozenModel):
    """Result of ``ask_cancel``. A finished request keeps its final status."""

    item: AskItem
    cancelled: bool
    note: str | None = None


# ---------------------------------------------------------------------------- D1 additions


class AskSource(FrozenModel):
    """Who submitted a personal request (T-093, COOP-08): the entry, and for the MCP entry the
    harness and its session when known. Requests keys and MCP visibility are scoped by it."""

    entry: NonEmptyStr
    vendor: Vendor | None = None
    session: NonEmptyStr | None = None

    def key_scope(self) -> str:
        """The scope a ``request_key`` is unique in."""
        vendor = self.vendor.value if self.vendor is not None else "-"
        return f"{self.entry}|{vendor}|{self.session or '-'}"


class AskSummary(FrozenModel):
    """One line of ``GET /asks`` and ``orchestra ask list``: no answer, no prompt."""

    id: AskId
    target: Vendor
    status: AskStatus
    model: ModelReport = ModelReport()
    effort: str | None = None
    entry: str
    """The entry that submitted it (``mcp``, ``cli``)."""
    accepted_at: AwareDatetime
    finished_at: AwareDatetime | None = None
    answer_chars: int = 0
    denied_count: int = 0
    reason: str | None = None


class AskListResponse(FrozenModel):
    """``GET /asks``: the personal requests the caller may see, newest first."""

    items: tuple[AskSummary, ...] = ()


# ---------------------------------------------------------------------------- delivery, N2

AskDeliveryLevel = Literal["notified", "delivered"]
"""How far a final result reached the session that asked for it (COOP-26, T-121):
``notified``, a hook gave it a short notice while it worked; ``delivered``, it was handed the
result (``ask`` or ``ask_get`` returned it, or a hook handed it over at the end of a turn)."""

ClaimPhase = Literal["working", "turn_end"]
"""When a notify hook claims results: ``working`` (a tool boundary, the user's next prompt)
claims the results not yet noticed or delivered and records them ``notified``; ``turn_end``
(the turn is about to end) claims every result not yet delivered and records it
``delivered``."""


class AskClaimRequest(FrozenModel):
    """``POST /asks:claim``: a notify hook, as its MCP session, claims finished results."""

    phase: ClaimPhase


class AskDeliveredRequest(FrozenModel):
    """``POST /asks:delivered``: the MCP proxy, as its session, records that the final results
    of ``ids`` reached its host (COOP-26). Ids not finished, not of this session or delivered
    already are ignored."""

    ids: Annotated[tuple[AskId, ...], Field(min_length=1, max_length=ASK_GET_MAX_IDS)]


class AskClaimResponse(FrozenModel):
    """What a claim handed over: the ids, and one notice for all of them, written for any
    harness (the hook only wraps it). Both empty when there was nothing new."""

    ids: tuple[AskId, ...] = ()
    text: str = ""


# ---------------------------------------------------------------------------- the service


class RunningAsk(FrozenModel):
    """A request the service is still working on (listed before it is stopped)."""

    id: AskId
    target: Vendor
    status: AskStatus
    started_at: AwareDatetime | None = None


class ServiceInfo(FrozenModel):
    """``GET /service``: what the personal service says about itself (COOP-21/22)."""

    pid: int
    state_dir: str
    version: str
    capabilities: tuple[str, ...] = ()
    """What it serves: ``models`` and ``stop`` now; ``ask`` once the request queue exists."""
    running: tuple[RunningAsk, ...] = ()


class ServiceStopBody(FrozenModel):
    """``POST /service:stop``."""

    confirm_running: bool = False
    """Stop even though requests are still running (they end and are recorded as
    ``interrupted`` at the next start)."""


class ServiceStopResult(FrozenModel):
    stopping: bool
    running: tuple[RunningAsk, ...] = ()
    reason: str | None = None


# ---------------------------------------------------------------------------- default models


class DefaultModelChoice(FrozenModel):
    """The model the user chose as one vendor's default for personal requests (COOP-19)."""

    model: NonEmptyStr
    cautious_confirmed: bool = False
    """The user explicitly confirmed a cautious model (ACC-10); it is never set otherwise."""
    effort: str | None = None
    """The default thinking effort (T-174); ``None`` leaves the model's or the CLI's own."""
    set_at: AwareDatetime


class AskDefaults(FrozenModel):
    """``ask-defaults.json`` in the personal state directory. Independent of the group chat's
    choices and of the project routing."""

    version: Literal[1] = 1
    default_models: dict[Vendor, DefaultModelChoice] = Field(
        default_factory=dict[Vendor, DefaultModelChoice]
    )
    notes: dict[Vendor, dict[str, str]] = Field(default_factory=dict[Vendor, dict[str, str]])
    """The user's own short notes on models (by key), shown as their traits."""


# ---------------------------------------------------------------------------- model directory

PoolState = Literal["fresh", "stale", "exhausted", "paused", "unknown"]
"""``unknown``: never read; ``stale``: the last reading is too old to trust; ``exhausted``: a
window is used up; ``paused``: the vendor is paused after hitting its limit."""


class PoolWindow(FrozenModel):
    name: str
    used_percent: float
    remaining_percent: float
    resets_at: AwareDatetime | None = None


class QuotaPool(FrozenModel):
    """One quota pool. Every model of a vendor draws on the same pool, so it is listed once."""

    id: str
    vendor: Vendor
    state: PoolState
    windows: tuple[PoolWindow, ...] = ()
    sampled_at: AwareDatetime | None = None
    estimated: bool = False
    """The windows are an estimate from booked tokens since the last real reading."""
    paused_until: AwareDatetime | None = None
    source: str
    """Where the numbers come from."""


CapabilityLayer = Literal["model", "delegate", "current"]
"""Where a capability comes from: ``model`` (the model itself, whatever runs it), ``delegate``
(what the vendor's CLI can do when Orchestra runs it in the background for a delegate),
``current`` (what is usable under the present Orchestra configuration and state, worked out at
query time)."""
CapabilityValue = Literal["yes", "no", "unknown"]
CapabilitySource = Literal["measured", "vendor_declared", "unknown", "config"]
"""``measured``: a probe or test in this repository showed it (the basis names which and when);
``vendor_declared``: the vendor's documentation or CLI says so (the basis names where);
``unknown``: no basis, never guessed; ``config``: only for layer ``current``, read from the
present configuration and state."""


class CapabilityItem(FrozenModel):
    """One capability with its layer, value and where the value comes from (T-172)."""

    name: str
    layer: CapabilityLayer
    value: CapabilityValue
    source: CapabilitySource
    note: str | None = None
    """The basis for ``measured`` and ``vendor_declared``, or what the value means here."""


class DirectoryModel(FrozenModel):
    """One model as a caller sees it before choosing (COOP-20)."""

    key: str
    """What to pass as ``model``."""
    id: str
    name: str
    traits: str | None = None
    """Short description; ``None`` means unknown (no score is made up)."""
    traits_source: Literal["user", "vendor"] | None = None
    capabilities: tuple[str, ...] = ()
    """Names of the capabilities known to be ``yes`` (layers ``model`` and ``delegate``);
    empty means none is known. ``capability_items`` has the detail."""
    capability_items: tuple[CapabilityItem, ...] = ()
    """Layer ``model``: what this model can do, whatever runs it."""
    usable_now: CapabilityValue = "unknown"
    usable_reason: str | None = None
    """Why ``usable_now`` is ``no`` (or a caveat when ``yes``)."""
    efforts: tuple[str, ...] = ()
    default_effort: str | None = None
    tier: int | None = None
    is_default: bool = False
    cautious: bool = False
    """Costly: never chosen automatically; using it needs the user's explicit confirmation."""
    availability: PoolState
    """The state of the pool it draws on."""
    pool: str
    source: Literal["cli", "config"] = "config"


class VendorDirectory(FrozenModel):
    vendor: Vendor
    default_model: str | None = None
    default_effort: str | None = None
    """The saved default thinking effort of the vendor (T-174); ``None``: the CLI's own."""
    default_set_at: AwareDatetime | None = None
    default_problem: str | None = None
    """Why the saved default cannot be used as it is (no longer listed, unconfirmed cautious)."""
    list_source: Literal["cli", "config"] = "config"
    list_error: str | None = None
    pool: str
    models: tuple[DirectoryModel, ...] = ()
    delegate_capabilities: tuple[CapabilityItem, ...] = ()
    """Layer ``delegate``: what this vendor's CLI can do as a background delegate."""
    current: tuple[CapabilityItem, ...] = ()
    """Layer ``current``: what the present configuration and state allow."""


class ModelDirectoryView(FrozenModel):
    """``GET /models`` and the ``ask_models`` tool. Reading it starts no model."""

    generated_at: AwareDatetime
    vendors: tuple[VendorDirectory, ...] = ()
    pools: tuple[QuotaPool, ...] = ()


# ---------------------------------------------------------------------------- setup record


class RegisteredEntry(FrozenModel):
    """An MCP entry ``orchestra setup`` wrote into one vendor's user-level configuration."""

    command: str
    args: tuple[str, ...]
    config_file: str
    installed_at: AwareDatetime


class InstalledSkill(FrozenModel):
    path: str
    sha256: str


class AutostartRecord(FrozenModel):
    name: str
    value: str
    installed_at: AwareDatetime


class HookEventRecord(FrozenModel):
    """One notify hook ``orchestra setup --notify-hooks`` wrote: enough to rebuild the exact
    entry (``{"type": "command", "command": ..., "timeout": ...}``) so uninstalling removes
    only an entry that still equals it."""

    event: str
    command: str
    timeout: int
    matcher: str | None = None
    """Codex only: the matcher of the group the entry sits in (``None``: no matcher key)."""


class NotifyHooksRecord(FrozenModel):
    """The notify hooks setup wrote into one vendor's user-level hooks file."""

    file: str
    events: tuple[HookEventRecord, ...]
    installed_at: AwareDatetime


class SetupRecord(FrozenModel):
    """``setup.json`` in the Orchestra config directory: what ``orchestra setup`` wrote, so
    uninstalling removes exactly that and nothing the user changed."""

    version: Literal[1] = 1
    entries: dict[Vendor, RegisteredEntry] = Field(default_factory=dict[Vendor, RegisteredEntry])
    skills: dict[Vendor, InstalledSkill] = Field(default_factory=dict[Vendor, InstalledSkill])
    autostart: AutostartRecord | None = None
    hooks: dict[Vendor, NotifyHooksRecord] = Field(default_factory=dict[Vendor, NotifyHooksRecord])
    """Notify hooks (``--notify-hooks``); records written before they existed have none."""


# ---------------------------------------------------------------------------- setup report

EntryState = Literal["absent", "ours", "conflict", "unreadable"]
"""The ``orchestra`` entry in a vendor's user-level MCP configuration: none, the one setup
writes, a different one (``--replace`` needed), or a file that cannot be parsed."""

SetupAction = Literal["none", "add", "replace", "remove", "keep", "blocked", "skipped"]


HookState = Literal["not_installed", "installed", "mismatch", "unreadable", "not_applicable"]
"""Notify hooks in a vendor's hooks file: none of ours, installed as recorded, the record and the
file disagree, the file cannot be parsed, or the vendor takes no hooks (Claude uses MCP Tasks)."""


class HookEventSetup(FrozenModel):
    event: str
    action: SetupAction
    detail: str | None = None


class HookSetup(FrozenModel):
    """The notify hooks of one vendor in ``orchestra setup --notify-hooks``."""

    file: str | None = None
    state: HookState
    action: SetupAction
    command_template: str | None = None
    events: tuple[HookEventSetup, ...] = ()
    detail: str | None = None
    backup: str | None = None
    notes: tuple[str, ...] = ()


class VendorSetup(FrozenModel):
    """One vendor in ``orchestra setup``. Other servers appear by name only, never their
    command, arguments, environment or other values."""

    vendor: Vendor
    method: str
    """How it is written, e.g. ``claude mcp add --scope user``."""
    scope: str
    config_file: str
    cli: str | None = None
    """The vendor CLI that was found; ``None`` when it is not installed."""
    entry: EntryState
    entry_command: str | None = None
    entry_args: tuple[str, ...] = ()
    other_servers: tuple[str, ...] = ()
    action: SetupAction
    detail: str | None = None
    backup: str | None = None
    skill_path: str | None = None
    skill: Literal["absent", "ours", "conflict", "not_requested"] = "not_requested"
    skill_action: SetupAction = "none"
    hooks: HookSetup | None = None


class AutostartSetup(FrozenModel):
    location: str
    installed: bool
    ours: bool
    action: SetupAction
    command: str | None = None
    detail: str | None = None


class SetupReport(FrozenModel):
    """``orchestra setup --json``."""

    mode: Literal["preview", "apply", "uninstall-preview", "uninstall"]
    command: str
    args_template: tuple[str, ...]
    vendors: tuple[VendorSetup, ...]
    autostart: AutostartSetup | None = None
    record: str
    ok: bool = True


# ---------------------------------------------------------------------------- service status


class ServiceStatus(FrozenModel):
    """``orchestra service status --json``."""

    running: bool
    state_dir: str
    pid: int | None = None
    port: int | None = None
    version: str | None = None
    capabilities: tuple[str, ...] = ()
    running_requests: tuple[RunningAsk, ...] = ()
    stale_registration: bool = False
    reason: str | None = None
    start_command: str = "orchestra service start"
    foreground_command: str = "orchestra serve --personal"
    log_dir: str
    autostart: bool | None = None
    """Whether the login autostart value is installed; ``None`` when it cannot be read."""
    autostart_location: str
    host_notes: tuple[str, ...] = ()


# ---------------------------------------------------------------------------- personal doctor

HandshakeState = Literal["ok", "failed", "skipped"]


class VendorDiagnosis(FrozenModel):
    """One vendor in ``orchestra doctor --personal``: each stage separately (MCP-04)."""

    vendor: Vendor
    discovered: bool
    """Its CLI was found."""
    cli: str | None = None
    registered: EntryState
    """The user-level ``orchestra`` entry: Orchestra's personal entry, absent, or a conflict."""
    config_file: str
    other_servers: int = 0
    """How many other MCP servers it has (names and values are not shown here)."""
    handshake: HandshakeState
    """The registered command answered ``initialize`` and listed the personal tools."""
    handshake_detail: str | None = None
    dispatchable: bool
    """A request to this vendor could run now."""
    reason: str | None = None
    notify_hooks: HookState = "not_applicable"
    """The optional result-notification hooks (``orchestra setup --notify-hooks``)."""
    notify_hooks_file: str | None = None
    notify_hooks_detail: str | None = None


class PersonalDiagnosis(FrozenModel):
    """``orchestra doctor --personal --json``. Producing it starts no model."""

    version: str
    install_source: str
    command: str
    service: ServiceStatus
    vendors: tuple[VendorDiagnosis, ...]
    start_commands: tuple[str, ...]
    notes: tuple[str, ...] = ()


class AskDetail(FrozenModel):
    """``GET /asks/{id}`` (T-095): one request in full, for a caller who may see it (COOP-08).

    The personal console's detail view: the list line, the owner's item (answer, the three
    models, refusals, reason and hint) and, from the private store, the message as sent and
    the working directory. It is read on demand only: never part of an event, the stream, the
    pending summary, a notification or an export."""

    summary: AskSummary
    item: AskItem
    prompt: str | None = None
    """The message as the target was sent it; ``None`` when the private file cannot be read."""
    cwd: str | None = None
    """The working directory the target ran in; ``None`` when unknown."""
    started_at: AwareDatetime | None = None
    cancel_requested: bool = False
    """A stop was asked for and is not confirmed yet (the status stays ``running`` until the
    target has stopped)."""


class DefaultModelBody(FrozenModel):
    """``PUT /models/defaults/{vendor}`` (T-095): the personal console sets a default."""

    model: NonEmptyStr
    """A model key or id from ``GET /models``."""
    confirm_cautious: bool = False
    """The user confirmed a cautious (costly) model; without it such a model is refused."""
    effort: str | None = None
    """The default thinking effort (T-174), one the model lists; ``None`` clears it (the model's
    or the CLI's own default). The call replaces the vendor's whole choice."""


class PersonalServiceView(FrozenModel):
    """``GET /service/status`` (T-095): the personal service as its console shows it."""

    pid: int
    version: str
    state_dir: str
    started_at: AwareDatetime
    uptime_seconds: float
    running: tuple[RunningAsk, ...] = ()
    autostart: bool | None = None
    """Whether the login autostart value is installed; ``None`` when it cannot be read."""
    autostart_location: str
    start_command: str = "orchestra service start"
