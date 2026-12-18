"""Cautious models and explicit model pins (T-076, replacing the old "never Astra" rule).

The kernel bans no model. A *cautious* model (``cautious_models`` in ``config.yaml``) is costly:

* automatic routing never picks one (:func:`auto_ladder` drops its rungs), so neither the night
  run nor an automatic retry can reach it;
* a work order that pins one with ``routing.pin_model`` is refused unless it carries
  ``routing.confirm_cautious`` and the user's words in ``routing.cautious_reason``; with them it
  is dispatched, and the words stay in the ``task.submitted`` event.

Pure: configuration in, a verdict out.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.model_directory import ModelDirectory, is_cautious
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import LadderRung
from orchestra.schemas.models import ModelOption, VendorListing
from orchestra.schemas.spec import RoutingHint


@dataclass(frozen=True, slots=True)
class PinnedModel:
    """The model a work order asks for by name."""

    vendor: Vendor
    id: str
    """What the CLI is started with: the configured id, else the name as given."""
    alias: str | None
    tier: int | None
    """``None``: ``config.yaml`` does not know the model, so its tier is unknown."""
    cautious: bool


def auto_ladder(ladder: Sequence[str], configs: LoadedConfigs, vendor: Vendor) -> tuple[str, ...]:
    """``ladder`` without the rungs of cautious models: what automatic routing may use."""
    vcfg = configs.global_config.vendors[vendor]
    patterns = configs.global_config.cautious_models
    kept: list[str] = []
    for rung in ladder:
        alias = LadderRung.parse(rung).model
        entry = vcfg.models.get(alias)
        if not is_cautious(patterns, alias, entry.id if entry is not None else ""):
            kept.append(rung)
    return tuple(kept)


def refusal_text(model: str) -> str:
    """What the commander is told when it pins a cautious model without the confirmation."""
    return (
        f"{model} is a cautious model: costly, to be used only when the user asks for it by "
        "name. If the user did ask, submit the order again with routing.confirm_cautious=true "
        "and routing.cautious_reason set to the user's own words; the kernel then dispatches "
        "it without asking again. Otherwise drop routing.pin_model and let the router choose"
    )


def resolve_pin(routing: RoutingHint, configs: LoadedConfigs) -> PinnedModel | str:
    """The model ``routing.pin_model`` names, or the reason it cannot be dispatched."""
    name = routing.pin_model
    if name is None:
        raise ValueError("resolve_pin needs routing.pin_model")
    wanted_vendor = routing.pin_vendor
    text = name
    head, sep, tail = name.partition("/")
    if sep and head in {v.value for v in Vendor}:
        wanted_vendor, text = Vendor(head), tail
    found: list[tuple[Vendor, str, int]] = []
    for vendor, vcfg in configs.global_config.vendors.items():
        if wanted_vendor is not None and vendor is not wanted_vendor:
            continue
        for alias, entry in vcfg.models.items():
            if text == alias or text.lower() == entry.id.lower():
                found.append((vendor, alias, entry.tier))
    patterns = configs.global_config.cautious_models
    if len(found) > 1:
        return (
            f"routing.pin_model {name!r} names a model of more than one vendor; "
            "set routing.pin_vendor as well"
        )
    if found:
        vendor, alias, tier = found[0]
        model_id = configs.global_config.vendors[vendor].models[alias].id
        pinned = PinnedModel(
            vendor, model_id, alias, tier, is_cautious(patterns, text, alias, model_id)
        )
    elif wanted_vendor is not None:
        pinned = PinnedModel(wanted_vendor, text, None, None, is_cautious(patterns, text))
    else:
        return (
            f"routing.pin_model {name!r} is not in config.yaml, so the kernel cannot tell which "
            "CLI runs it. Set routing.pin_vendor (claude, codex or agy) with it, or use a "
            "configured alias"
        )
    if pinned.cautious and not routing.confirm_cautious:
        return refusal_text(name)
    return pinned


def _matches(option: ModelOption, text: str) -> bool:
    low = text.lower()
    return low in (option.id.lower(), option.name.lower(), option.key.lower())


def _available(listing: VendorListing) -> str:
    return ", ".join(f"{m.id} (cautious)" if m.cautious else m.id for m in listing.models)


def _effort_refusal(model: str, effort: str, supported: Sequence[str]) -> str:
    return (
        f"routing.effort {effort!r} is not an effort of {model}. "
        f"Supported: {', '.join(supported)}. Use one of them, or drop routing.effort for "
        "the model's default"
    )


def _pick_effort(wanted: str, supported: Sequence[str]) -> str | None:
    return next((e for e in supported if e.lower() == wanted.strip().lower()), None)


def _effort_only(routing: RoutingHint, configs: LoadedConfigs) -> RoutingHint | str:
    """``routing.effort`` of an order that pins no model: one the vendor (or any) offers."""
    vendors = [routing.pin_vendor] if routing.pin_vendor is not None else list(Vendor)
    supported = tuple(
        dict.fromkeys(e for v in vendors for e in configs.global_config.vendors[v].efforts)
    )
    if routing.effort is not None and _pick_effort(routing.effort, supported) is None:
        return _effort_refusal("the chosen vendor", routing.effort, supported)
    return routing


def _not_found(
    routing: RoutingHint,
    text: str,
    vendor: Vendor | None,
    directory: ModelDirectory,
    *,
    cautious: bool,
) -> RoutingHint | str:
    """A pinned name no list holds: refused when the vendor's list came from the CLI (and says
    what is available), else passed on unchecked, to be dispatched with a note."""
    name = routing.pin_model or text
    if vendor is None:
        return (
            f"routing.pin_model {name!r} is in no model list, so the kernel cannot tell "
            "which CLI runs it. Set routing.pin_vendor (claude, codex or agy) with the "
            "model's exact id, or use a configured alias"
        )
    listing = directory.listing(vendor)
    if listing.source == "cli":
        return f"{text!r} is not in {vendor.value}'s model list. Available: {_available(listing)}"
    if cautious and not routing.confirm_cautious:
        return refusal_text(name)
    supported = directory.efforts(vendor, text)
    if routing.effort is not None and _pick_effort(routing.effort, supported) is None:
        return _effort_refusal(text, routing.effort, supported)
    return routing.model_copy(update={"pin_model": text, "pin_vendor": vendor})


def resolve_submission(
    routing: RoutingHint, configs: LoadedConfigs, directory: ModelDirectory
) -> RoutingHint | str:
    """The routing a new work order is stored with, or why it is refused (T-077).

    ``routing.pin_model`` is looked up in the model directory (the CLI's list first, then
    ``config.yaml``; id, display name or alias, ignoring case). A model that is found is stored
    by its id with its vendor, so a display name becomes the id the CLI takes. A name that is
    not found is refused with the vendor's models when that list was read from the CLI, and is
    passed on unchecked when it was not. ``routing.effort`` must be one the model supports; a
    pinned model without one gets the model's default effort."""
    name = routing.pin_model
    if name is None:
        return _effort_only(routing, configs)
    wanted_vendor = routing.pin_vendor
    text = name
    head, sep, tail = name.partition("/")
    if sep and head in {v.value for v in Vendor}:
        wanted_vendor, text = Vendor(head), tail
    found: list[tuple[Vendor, ModelOption]] = []
    for vendor in Vendor:
        if wanted_vendor is not None and vendor is not wanted_vendor:
            continue
        option = next((m for m in directory.listing(vendor).models if _matches(m, text)), None)
        option = option or directory.option(vendor, text)
        if option is not None:
            found.append((vendor, option))
    if len(found) > 1:
        return (
            f"routing.pin_model {name!r} names a model of more than one vendor; "
            "set routing.pin_vendor as well"
        )
    cautious = is_cautious(configs.global_config.cautious_models, text)
    if not found:
        return _not_found(routing, text, wanted_vendor, directory, cautious=cautious)
    vendor, option = found[0]
    if (option.cautious or cautious) and not routing.confirm_cautious:
        return refusal_text(name)
    supported = directory.efforts(vendor, option.key)
    wanted = routing.effort or option.default_effort or "medium"
    effort = _pick_effort(wanted, supported)
    if effort is None and routing.effort is not None:
        return _effort_refusal(option.id, routing.effort, supported)
    update: dict[str, object] = {
        "pin_model": option.id,
        "pin_vendor": vendor,
        "effort": effort or supported[0],
    }
    return routing.model_copy(update=update)


def refusal_for_submission(routing: RoutingHint, configs: LoadedConfigs) -> str | None:
    """Why a new work order may not be accepted for its model pin, else ``None``."""
    if routing.pin_model is None:
        return None
    verdict = resolve_pin(routing, configs)
    return verdict if isinstance(verdict, str) else None
