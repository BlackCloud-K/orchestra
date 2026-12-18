"""What a driver reports about a personal delegate's session beyond the driver events (T-093).

A delegate runs with the user's own permissions and refuses whatever needs a further grant
(COOP-16/17). The refusals, the model the vendor says it ran (COOP-23) and the process that
runs the session (for the check at restart) are not driver events: each driver in delegate
mode keeps them per session and gives them through :class:`DelegateObserver`.
"""

from typing import Protocol, runtime_checkable

from orchestra.drivers.base import Session
from orchestra.schemas.common import FrozenModel
from orchestra.schemas.personal import DeniedAction


class DelegateObservation(FrozenModel):
    """``denied``: the actions refused so far, in order; ``model``: what the vendor reported it
    ran (``None``: unknown, never a guess); ``model_not_found``: the vendor refused the model;
    ``pid``: the process running the session, while it runs; ``process_ended`` (T-094): that
    process ended, or its stream broke, while a turn ran and nobody asked it to (the driver
    saw it go; it is never inferred from an error's text)."""

    denied: tuple[DeniedAction, ...] = ()
    model: str | None = None
    model_not_found: bool = False
    pid: int | None = None
    process_ended: bool = False
    turn_active: bool = False


@runtime_checkable
class DelegateObserver(Protocol):
    """A driver that can say what it observed of a delegate session."""

    async def observe(self, s: Session, *, final: bool) -> DelegateObservation:
        """What is known now. ``final``: the turn is over; a driver that learns the model only
        afterwards (Codex ``thread/read``) asks for it then."""
        ...


DENIED_REASON = "needs a permission the delegate does not have; it was refused"
"""The reason given with every refused action: no prompt reaches the user (COOP-16)."""


def short_action(text: str, limit: int = 200) -> str:
    """``text`` on one line, cut to ``limit`` characters, for a denied action's description."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


class DelegateModelError(Exception):
    """The vendor refused a delegate's model when the session was set up (COOP-23)."""

    def __init__(self, model: str, detail: str) -> None:
        self.model = model
        self.detail = detail
        super().__init__(
            f"the vendor refused the model {model!r} ({short_action(detail)}); choose a model "
            "from ask_models or omit model to use the vendor's default"
        )
