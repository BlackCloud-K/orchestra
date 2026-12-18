"""The chat brains' settings and state as the console sees them (architecture.md 3.11, CON-06).

``GET /api/v1/brains`` answers with :class:`BrainsView`; ``POST /api/v1/brains/{member}`` takes a
:class:`BrainChoice` and answers with :class:`BrainChanged`.
"""

from enum import StrEnum
from typing import Literal

from pydantic import Field

from orchestra.schemas.common import FrozenModel, NonEmptyStr, Vendor
from orchestra.schemas.models import ModelOption, ModelSource
from orchestra.schemas.payloads import ChatMember, ThreadId


class BrainStatus(StrEnum):
    """What the kernel's host of a brain is doing right now."""

    IDLE = "idle"
    ANSWERING = "answering"
    STARTING = "starting"
    """Opening or resuming the harness session."""
    ERROR = "error"
    """The last attempt failed; the chat has a system message about it."""


class BrainChoice(FrozenModel):
    """``POST /api/v1/brains/{member}``: the model alias and thinking effort to use."""

    model: NonEmptyStr
    effort: NonEmptyStr


class BrainRequest(BrainChoice):
    """The body of ``POST /api/v1/brains/{member}``: a :class:`BrainChoice`, for one
    conversation when ``thread`` is given, else the default for all of them (T-075)."""

    thread: ThreadId | None = None


class BrainView(FrozenModel):
    """One brain: its current choice, what may be chosen, and what it is doing."""

    member: ChatMember
    vendor: Vendor
    model: str
    effort: str
    """What applies in ``BrainsView.thread`` (T-075): that conversation's own choice, else the
    default."""
    overridden: bool = False
    """``True``: ``model`` and ``effort`` are the conversation's own choice, not the default."""
    default_model: str | None = None
    default_effort: str | None = None
    """The default the conversation falls back to (the user's choice or the configuration's)."""
    models: tuple[str, ...]
    """The models the user may choose (alias, or the CLI's id for a model ``config.yaml`` does
    not name)."""
    model_options: tuple[ModelOption, ...] = ()
    """The same models with their names, efforts and the cautious mark (T-076)."""
    models_source: ModelSource = "config"
    """Where the list came from: the vendor's CLI, or ``config.yaml``."""
    models_error: str | None = None
    """Why the CLI's list was not used, when it was meant to be."""
    efforts: tuple[str, ...]
    status: BrainStatus
    thread: ThreadId | None = None
    """The conversation the brain is generating in right now (T-044), else ``None``."""
    session_id: str | None = None
    running: BrainChoice | None = None
    """The model and effort of the running session when it differs from the choice: the change
    takes effect at the next turn."""
    error: str | None = None
    waiting: bool = False
    """The turn in progress is held until the user answers a question about a tool (T-079)."""
    cache_warning: bool = False
    """Changing the model restarts the process and may lose its prompt cache (the page asks
    before it does)."""


class BrainsView(FrozenModel):
    brains: tuple[BrainView, ...] = Field(default=())
    thread: ThreadId | None = None
    """The conversation the choices are for; ``None``: the default for all of them (T-075)."""
    sequential_order: tuple[ChatMember, ...] = ()
    """The order brains answer in a sequential round unless the user names one (T-075)."""


class BrainChanged(FrozenModel):
    """Response of a model change."""

    brain: BrainView
    changed: bool
    """``False``: the choice was the current one and nothing was written."""
    seq: int | None = None
    cache_warning: bool = False
    """The brain's process restarts to take the change, which may lose its prompt cache."""
    applies: Literal["next_turn", "unchanged"] = "next_turn"
