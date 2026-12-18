"""Which models each vendor offers, read from the CLIs where they can say (T-076).

* Codex prints its catalog with ``codex debug models`` (JSON); the entries the vendor marks
  ``visibility: list`` are offered.
* agy prints one model per line with ``agy models`` (``<id>\\t<name>``); the thinking effort is
  the last part of the id, so the lines of one model are merged into a model and its efforts.
* Claude Code has no such command: the list is the aliases in ``config.yaml``.

When a CLI cannot be read (missing, timeout, output of an unexpected shape) the configured list
is used and the reason is kept for the console. Reading starts only when a ``runner`` is given,
so a kernel with scripted drivers never starts a real CLI. The result lives in memory, not in an
event: it is not a change of state.

The kernel bans no model. Cautious models (``cautious_models``) are listed like the others;
:func:`is_cautious` is what the router and the work-order check ask.
"""

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from importlib.resources import files
from typing import Any, cast

import yaml

from orchestra.drivers.agy.launch import locate_agy
from orchestra.drivers.codex.launch import locate_codex
from orchestra.drivers.process import NO_WINDOW
from orchestra.kernel.config import allowed_models
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig, ModelEntry, VendorConfig
from orchestra.schemas.models import ModelOption, ModelSource, VendorListing
from orchestra.schemas.personal import CapabilityItem, CapabilityValue, PoolState

log = logging.getLogger(__name__)

LIST_TIMEOUT_SECONDS = 20.0
"""How long a vendor's list command may run."""

_AGY_EFFORT = re.compile(r"^(?P<base>.+)-(?P<effort>minimal|low|medium|high|xhigh)$", re.I)
_AGY_NAME_EFFORT = re.compile(r"\s*\((?:minimal|low|medium|high|xhigh)\)\s*$", re.I)


EFFORT_ORDER = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
"""The known thinking efforts from lowest to highest."""


def sort_efforts(efforts: Sequence[str]) -> tuple[str, ...]:
    """``efforts`` from the lowest to the highest (T-174): known ones in :data:`EFFORT_ORDER`,
    unknown ones after them in their original order; duplicates dropped. Pure."""
    rank = {name: i for i, name in enumerate(EFFORT_ORDER)}
    unique = list(dict.fromkeys(efforts))
    return tuple(sorted(unique, key=lambda e: rank.get(e.lower(), len(rank))))


class ModelListError(Exception):
    """A vendor's model list could not be read; the text says why and what to do."""


Runner = Callable[[Vendor], Awaitable[str]]
"""Runs a vendor's list command and returns its output; raises :class:`ModelListError`."""


def is_cautious(patterns: Sequence[str], *names: str) -> bool:
    """Whether any of ``names`` (alias, id, display name) contains a cautious pattern, ignoring
    case. Pure."""
    low = [p.strip().lower() for p in patterns if p.strip()]
    return any(p in name.lower() for name in names for p in low)


@dataclass(frozen=True, slots=True)
class _Found:
    id: str
    name: str
    efforts: tuple[str, ...]
    default_effort: str | None = None


# ---------------------------------------------------------------------------- parsing


def parse_codex_models(text: str) -> tuple[_Found, ...]:
    """The models ``codex debug models`` lists (``visibility`` ``list``), in the CLI's order."""
    try:
        data: object = json.loads(text)
    except ValueError as exc:
        raise ModelListError(
            f"`codex debug models` did not print JSON ({exc}); the configured list is shown. "
            "Update Codex or tell the maintainers that the output changed"
        ) from exc
    entries: object = (
        cast("dict[str, object]", data).get("models") if isinstance(data, dict) else None
    )
    if not isinstance(entries, list):
        raise ModelListError(
            "`codex debug models` printed no 'models' list; the configured list is shown. "
            "Update Codex or tell the maintainers that the output changed"
        )
    found: list[_Found] = []
    for raw in cast("list[object]", entries):
        if not isinstance(raw, dict):
            continue
        item = cast("dict[str, Any]", raw)
        slug = item.get("slug")
        if not isinstance(slug, str) or not slug or item.get("visibility") != "list":
            continue
        name = item.get("display_name")
        levels: list[str] = []
        for level in cast("list[object]", item.get("supported_reasoning_levels") or []):
            effort = (
                cast("dict[str, Any]", level).get("effort") if isinstance(level, dict) else None
            )
            if isinstance(effort, str) and effort and effort not in levels:
                levels.append(effort)
        default = item.get("default_reasoning_level")
        found.append(
            _Found(
                slug,
                name if isinstance(name, str) and name else slug,
                sort_efforts(levels),
                default if isinstance(default, str) and default in levels else None,
            )
        )
    if not found:
        raise ModelListError(
            "`codex debug models` listed no visible model; the configured list is shown. "
            "Update Codex or tell the maintainers that the output changed"
        )
    return tuple(found)


def parse_agy_models(text: str) -> tuple[_Found, ...]:
    """The models ``agy models`` prints: ``<id>\\t<name>`` per line, the effort being the id's
    last part, so ``gemini-4-hydrogen-low`` and ``-medium`` become one model with two efforts."""
    order: list[str] = []
    names: dict[str, str] = {}
    efforts: dict[str, list[str]] = {}
    for line in text.splitlines():
        ident, sep, name = line.strip().partition("\t")
        ident = ident.strip()
        if not sep or not ident or " " in ident:
            continue
        match = _AGY_EFFORT.match(ident)
        base = match["base"] if match else ident
        if base not in names:
            order.append(base)
            names[base] = _AGY_NAME_EFFORT.sub("", name.strip()) or base
            efforts[base] = []
        if match and match["effort"].lower() not in efforts[base]:
            efforts[base].append(match["effort"].lower())
    if not order:
        raise ModelListError(
            "`agy models` printed no '<id><TAB><name>' line; the configured list is shown. "
            "Update agy or tell the maintainers that the output changed"
        )
    return tuple(_Found(base, names[base], sort_efforts(efforts[base])) for base in order)


# ---------------------------------------------------------------------------- the CLI runner


def _list_command(vendor: Vendor, configured: str | None) -> tuple[str, ...]:
    """The command that lists ``vendor``'s models; raises when the CLI cannot be found."""
    if vendor is Vendor.CODEX:
        return (*locate_codex(explicit_path=configured).argv, "debug", "models")
    if vendor is Vendor.AGY:
        return ((configured,) if configured else locate_agy().argv) + ("models",)
    raise ValueError(f"{vendor.value} has no command that lists models")


def cli_runner(
    commands: Mapping[Vendor, str | None], timeout: float = LIST_TIMEOUT_SECONDS
) -> Runner:
    """A :class:`Runner` that starts the real CLIs (``commands``: ``vendors.<v>.command``)."""

    async def run(vendor: Vendor) -> str:
        configured = commands.get(vendor)
        try:
            argv = _list_command(vendor, configured)
        except Exception as exc:
            raise ModelListError(f"{exc}") from exc
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                creationflags=NO_WINDOW,
            )
        except OSError as exc:
            raise ModelListError(
                f"could not start {argv[0]!r}: {exc}. Set vendors.{vendor.value}.command "
                "in config.yaml"
            ) from exc
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except TimeoutError as exc:
            proc.kill()
            await proc.wait()
            raise ModelListError(
                f"`{vendor.value}` did not list its models within {timeout:.0f} seconds"
            ) from exc
        if proc.returncode != 0:
            tail = err.decode("utf-8", "replace").strip().splitlines()[-1:] or ["no message"]
            raise ModelListError(f"`{vendor.value}` exited with code {proc.returncode}: {tail[0]}")
        return out.decode("utf-8", "replace")

    return run


def _packaged_models() -> dict[Vendor, dict[str, ModelEntry]]:
    """The models the package's default ``config.yaml`` names, per vendor (empty when it cannot
    be read: the user's own list then stands alone)."""
    try:
        text = files("orchestra.defaults").joinpath("config.yaml").read_text(encoding="utf-8")
        default = GlobalConfig.model_validate(yaml.safe_load(text))
    except Exception:
        log.exception("the packaged default config.yaml could not be read")
        return {}
    return {vendor: dict(vcfg.models) for vendor, vcfg in default.vendors.items()}


# ---------------------------------------------------------------------------- capabilities


def model_capabilities(option: ModelOption) -> tuple[CapabilityItem, ...]:
    """Layer ``model`` (T-172): what the model itself can do, whatever runs it. Only what the
    vendor says or the CLI lists; everything else is ``unknown``, never a guess."""
    items: list[CapabilityItem] = []
    if option.id.lower().startswith("claude-"):
        items.append(
            CapabilityItem(
                name="vision",
                layer="model",
                value="yes",
                source="vendor_declared",
                note="Anthropic documents image input for its Claude models",
            )
        )
    else:
        items.append(
            CapabilityItem(
                name="vision",
                layer="model",
                value="unknown",
                source="unknown",
                note="neither the CLI's model list nor a probe here says whether it sees images",
            )
        )
    if option.efforts and option.source == "cli":
        items.append(
            CapabilityItem(
                name="reasoning_effort",
                layer="model",
                value="yes",
                source="vendor_declared",
                note=f"the CLI's own model list: {', '.join(option.efforts)}",
            )
        )
    else:
        configured = f" ({', '.join(option.efforts)})" if option.efforts else ""
        items.append(
            CapabilityItem(
                name="reasoning_effort",
                layer="model",
                value="unknown",
                source="unknown",
                note=f"only the configured efforts{configured}; the CLI's list was not read",
            )
        )
    return tuple(items)


def current_capabilities(
    config: GlobalConfig, vendor: Vendor, pool_state: PoolState, paused_until: str | None
) -> tuple[CapabilityItem, ...]:
    """Layer ``current`` (T-172): what is usable for ``vendor`` under the present configuration
    and state. Worked out from values already in memory: it reads no quota and starts nothing.
    A vendor with ``concurrency.<vendor>`` of 0 runs no work."""
    perms = config.delegates.permissions
    limit = int(getattr(config.concurrency, vendor.value))
    dirs = ", ".join(str(d) for d in perms.extra_dirs)

    def item(name: str, value: CapabilityValue, note: str) -> CapabilityItem:
        return CapabilityItem(name=name, layer="current", value=value, source="config", note=note)

    return (
        item(
            "vendor_enabled",
            "yes" if limit > 0 else "no",
            f"concurrency.{vendor.value} is {limit}"
            + ("" if limit > 0 else "; set it above 0 in config.yaml to use this vendor"),
        ),
        item(
            "vendor_paused",
            "yes" if pool_state == "paused" else "no",
            f"paused until {paused_until}" if pool_state == "paused" and paused_until else "",
        ),
        item(
            "calls_orchestra",
            "no",
            "a delegate cannot call ask, ask_models, ask_get or ask_cancel (no recursion)",
        ),
        item(
            "allowed_dirs",
            "yes",
            "the session's working directory (the caller's, or a folder the caller may use)"
            + (f" and extra_dirs: {dirs}" if dirs else "; no extra_dirs are configured"),
        ),
        item(
            "file_write",
            "yes" if perms.level != "off" else "no",
            f"delegates.permissions.level is {perms.level}",
        ),
        item(
            "shell",
            "yes" if perms.level == "extended" else "no",
            f"delegates.permissions.level is {perms.level}; shell needs 'extended'",
        ),
        item(
            "approval",
            "no",
            "no prompt reaches the user: an action outside the grant is refused and reported",
        ),
    )


def usable_now(
    config: GlobalConfig, vendor: Vendor, pool_state: PoolState, paused_until: str | None
) -> tuple[CapabilityValue, str | None]:
    """Whether a request to ``vendor`` can run now, and why not (or a caveat). ``unknown``
    quota does not block: it only says nothing was read."""
    if int(getattr(config.concurrency, vendor.value)) <= 0:
        return "no", f"{vendor.value} is disabled (concurrency.{vendor.value} is 0)"
    if pool_state == "paused":
        until = f" until {paused_until}" if paused_until else ""
        return "no", f"{vendor.value} is paused after hitting its limit{until}"
    if pool_state == "exhausted":
        return "no", "a quota window is used up; see its reset time"
    if pool_state == "unknown":
        return "yes", "quota not read yet"
    if pool_state == "stale":
        return "yes", "quota reading is old"
    return "yes", None


# ---------------------------------------------------------------------------- the directory


class ModelDirectory:
    """The models of every vendor, kept in memory. Without a ``runner`` only ``config.yaml``
    speaks."""

    def __init__(self, config: GlobalConfig, runner: Runner | None = None) -> None:
        self._config = config
        self._runner = runner
        self._defaults = _packaged_models()
        self._read: dict[Vendor, tuple[tuple[_Found, ...] | None, str | None]] = {}
        self._lock = asyncio.Lock()
        self._starting: asyncio.Task[None] | None = None

    def start(self) -> None:
        """Read the lists in the background (once); a kernel does it when it starts."""
        if self._starting is None and self._runner is not None:
            self._starting = asyncio.create_task(self.refresh())

    async def aclose(self) -> None:
        """Stop a reading that is still going."""
        task, self._starting = self._starting, None
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    @property
    def config(self) -> GlobalConfig:
        return self._config

    @property
    def cautious_patterns(self) -> tuple[str, ...]:
        return tuple(self._config.cautious_models)

    def is_cautious(self, *names: str) -> bool:
        return is_cautious(self._config.cautious_models, *names)

    # ------------------------------------------------------------------ reading

    async def refresh(self) -> None:
        """Read every vendor's list again; a failure is kept as that vendor's reason."""
        runner = self._runner
        if runner is None:
            return
        async with self._lock:
            results = await asyncio.gather(
                *(self._read_one(runner, v) for v in (Vendor.CODEX, Vendor.AGY))
            )
            self._read.update(dict(results))

    async def _read_one(
        self, runner: Runner, vendor: Vendor
    ) -> tuple[Vendor, tuple[tuple[_Found, ...] | None, str | None]]:
        try:
            text = await runner(vendor)
            found = parse_codex_models(text) if vendor is Vendor.CODEX else parse_agy_models(text)
        except ModelListError as exc:
            log.warning("model list of %s not read: %s", vendor.value, exc)
            return vendor, (None, str(exc))
        except Exception as exc:
            log.exception("model list of %s not read", vendor.value)
            return vendor, (None, f"reading the {vendor.value} model list failed: {exc}")
        return vendor, (found, None)

    # ------------------------------------------------------------------ views

    def _vendor_config(self, vendor: Vendor) -> VendorConfig:
        """The vendor's block with the packaged defaults' models added: a model the package
        knows stays choosable when the user's older ``config.yaml`` does not name it (T-077).
        The user's own entries win; the router's ladders are not touched, so a model that only
        the package names is never picked automatically."""
        vcfg = self._config.vendors[vendor]
        extra = {
            alias: entry
            for alias, entry in self._defaults.get(vendor, {}).items()
            if alias not in vcfg.models
        }
        return vcfg.model_copy(update={"models": {**vcfg.models, **extra}}) if extra else vcfg

    def _config_option(self, vcfg: VendorConfig, alias: str) -> ModelOption:
        entry = vcfg.models[alias]
        return ModelOption(
            key=alias,
            id=entry.id,
            name=alias,
            efforts=sort_efforts(vcfg.efforts),
            source="config",
            tier=entry.tier,
            cautious=self.is_cautious(alias, entry.id),
        )

    def listing(self, vendor: Vendor) -> VendorListing:
        """The models of ``vendor``: the CLI's when it was read, else the configured ones."""
        vcfg = self._vendor_config(vendor)
        found, error = self._read.get(vendor, (None, None))
        if vendor in (Vendor.CODEX, Vendor.AGY) and found is None and error is None:
            error = (
                "the CLI's model list is not read yet; the configured list is shown"
                if self._runner is not None
                else "this run does not read the CLIs' model lists; the configured list is shown"
            )
        if found is None:
            configured = tuple(self._config_option(vcfg, a) for a in allowed_models(vcfg))
            return VendorListing(vendor=vendor, source="config", error=error, models=configured)
        by_id = {e.id.lower(): alias for alias, e in vcfg.models.items()}
        options: list[ModelOption] = []
        for item in found:
            alias = by_id.get(item.id.lower())
            entry = vcfg.models.get(alias) if alias else None
            options.append(
                ModelOption(
                    key=alias or item.id,
                    id=item.id,
                    name=item.name,
                    efforts=item.efforts,
                    default_effort=item.default_effort,
                    source="cli",
                    tier=entry.tier if entry is not None else None,
                    cautious=self.is_cautious(item.id, item.name, alias or ""),
                )
            )
        return VendorListing(vendor=vendor, source="cli", models=tuple(options))

    def option(self, vendor: Vendor, key: str) -> ModelOption | None:
        """The model a choice names: a listed one, else a model ``config.yaml`` names (so a
        default or an earlier choice keeps working when the CLI no longer lists it)."""
        for option in self.listing(vendor).models:
            if option.key == key:
                return option
        vcfg = self._vendor_config(vendor)
        if key in vcfg.models:
            return self._config_option(vcfg, key)
        # A default may name a model by its id (``chat.codex.model: gpt-6.2-sol``).
        for option in self.listing(vendor).models:
            if option.id == key:
                return option
        return None

    def efforts(self, vendor: Vendor, key: str) -> tuple[str, ...]:
        """The efforts a model supports, falling back to the vendor's configured ones."""
        option = self.option(vendor, key)
        return sort_efforts(
            option.efforts
            if option is not None and option.efforts
            else self._config.vendors[vendor].efforts
        )

    def usable_effort(self, vendor: Vendor, model: str | None, effort: str | None) -> str | None:
        """``effort`` when the listed ``model`` (key or id) supports it, else ``None`` (T-174):
        a saved default effort is used only where it is valid, never as an error."""
        if effort is None or model is None:
            return None
        option = self.option(vendor, model)
        if option is None:
            return None
        return effort if effort in self.efforts(vendor, option.key) else None


__all__ = [
    "EFFORT_ORDER",
    "LIST_TIMEOUT_SECONDS",
    "ModelDirectory",
    "ModelListError",
    "ModelSource",
    "Runner",
    "cli_runner",
    "current_capabilities",
    "is_cautious",
    "model_capabilities",
    "parse_agy_models",
    "parse_codex_models",
    "sort_efforts",
    "usable_now",
]
