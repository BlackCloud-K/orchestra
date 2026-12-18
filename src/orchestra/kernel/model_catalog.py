"""Which models each vendor may run and what a tier names (T-069). Pure: configuration in,
a view out, so the commander can answer "which model does codex use" from facts."""

from orchestra.kernel.cautious import auto_ladder
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.scheduler import BRAIN_MODEL, brain_guard_cap
from orchestra.schemas.api import CatalogModel, ModelCatalog, TierRoute, VendorModels
from orchestra.schemas.config import LadderRung, StartRung
from orchestra.schemas.spec import Tier


def _positions(size: int) -> dict[Tier, int]:
    """The rung each tier names on a ladder of ``size`` rungs: the same rule the router uses."""
    return {Tier.LOW: 0, Tier.MID: (size - 1) // 2, Tier.HIGH: size - 1}


def model_catalog(configs: LoadedConfigs, directory: ModelDirectory | None = None) -> ModelCatalog:
    """The models of every vendor (read from the CLIs where they can say, else from the
    configuration) with the rung each tier names on the ladder automatic routing walks."""
    directory = directory or ModelDirectory(configs.global_config)
    routing = configs.routing
    found: list[VendorModels] = []
    for vendor, vcfg in configs.global_config.vendors.items():
        listing = directory.listing(vendor)
        models = tuple(
            CatalogModel(
                alias=m.key,
                id=m.id,
                tier=m.tier,
                name=m.name,
                efforts=m.efforts,
                source=m.source,
                cautious=m.cautious,
            )
            for m in listing.models
        )
        ladder = auto_ladder(routing.ladders.get(vendor, ()), configs, vendor)
        tiers: list[TierRoute] = []
        if ladder:
            for tier, index in _positions(len(ladder)).items():
                rung = LadderRung.parse(ladder[index])
                entry = vcfg.models.get(rung.model)
                tiers.append(
                    TierRoute(
                        tier=tier.value,
                        rung=ladder[index],
                        model=entry.id if entry is not None else rung.model,
                    )
                )
        cap = brain_guard_cap(ladder, vendor, "execute")
        note = (
            f"executors stop at {ladder[cap]} (below {BRAIN_MODEL}) unless min_tier lifts them"
            if cap is not None
            else ""
        )
        found.append(
            VendorModels(
                vendor=vendor,
                models=models,
                ladder=tuple(ladder),
                tiers=tuple(tiers),
                note=note,
                source=listing.source,
                error=listing.error,
            )
        )
    starts = routing.start_rung
    roles = {
        "execute": _role(routing.roles.execute.primary, routing.roles.execute.fallback),
        "research": _role(routing.roles.research.primary, routing.roles.research.fallback),
        "plan": _role(routing.roles.plan.primary, routing.roles.plan.fallback),
        "review": "one of " + ", ".join(routing.roles.review.candidates),
    }
    return ModelCatalog(
        vendors=tuple(found),
        start_rungs={
            "foundation": _start(starts.foundation),
            "explore": _start(starts.explore),
            "experiment": _start(starts.experiment),
            "default": _start(starts.default),
        },
        roles=roles,
        cautious=directory.cautious_patterns,
    )


def _start(rung: StartRung) -> str:
    return rung.value


def _role(primary: str, fallback: tuple[str, ...]) -> str:
    return primary + (f" (fallback {', '.join(fallback)})" if fallback else "")
