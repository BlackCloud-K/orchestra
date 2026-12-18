"""The models a vendor offers, as the kernel reads them (T-076).

A list comes from the vendor's CLI when the CLI can print one (Codex, agy) and from
``config.yaml`` otherwise (Claude Code has no such command) or when reading the CLI failed; the
reason of a failure travels with the list. The lists are kept in memory only: they are not state,
so no event carries them.
"""

from typing import Literal

from orchestra.schemas.common import FrozenModel, Vendor

ModelSource = Literal["cli", "config"]
"""Where a list or a model came from."""


class ModelOption(FrozenModel):
    """One model a user may choose."""

    key: str
    """What a choice names: the configured alias when ``config.yaml`` knows the model, else the
    CLI's own id."""
    id: str
    """What the CLI is started with."""
    name: str
    """A name for people (the CLI's display name, else the key)."""
    efforts: tuple[str, ...] = ()
    """The thinking efforts this model supports; empty: the vendor's configured efforts."""
    default_effort: str | None = None
    """The effort the CLI starts this model with when none is asked for (T-077)."""
    source: ModelSource = "config"
    tier: int | None = None
    """The tier ``config.yaml`` gives it; ``None``: unknown (such a model is never picked by the
    router, only by an explicit pin)."""
    cautious: bool = False
    """It matches ``cautious_models`` of ``config.yaml``: costly, so never picked by itself."""


class VendorListing(FrozenModel):
    """The models of one vendor and where they came from."""

    vendor: Vendor
    source: ModelSource = "config"
    error: str | None = None
    """Why the CLI's list was not used (CLI missing, output not understood, timeout), if it was
    meant to be."""
    models: tuple[ModelOption, ...] = ()
