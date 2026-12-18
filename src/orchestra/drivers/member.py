"""Member mode of the drivers (architecture 13.5, T-127): types and rules only.

A console member is a direct native session the user talks to. W4a-c implement the three vendor
adapters against this module; the session host (W3) reads only what is here, so the adapters
can be built and tested in parallel. Owned by W0.

What confirms a turn. ``console.turn_started`` (the cursor moves) is written on the first event
that proves the vendor took the input, never on a local one. Today's drivers emit
``TurnStarted`` at different moments:

==========  =========================================================  ======================
vendor      ``TurnStarted`` comes from                                 confirms the turn
==========  =========================================================  ======================
Claude      the driver itself, before stdin is written                 no
Codex       the app-server's ``turn/started`` notification             yes
agy         the driver itself, before ``session/prompt`` is answered   no
==========  =========================================================  ======================

Three outcomes (:class:`Delivery`, decided by :func:`delivery_of` on each event of the turn
until one is not ``None``); only positive evidence moves the cursor:

============  ==============================================  ==================================
outcome       evidence                                        the session host writes
============  ==============================================  ==================================
accepted      a confirming ``TurnStarted`` (table above), the  ``turn_started`` (cursor moves)
              first ``Progress``, ``ToolStep``,
              ``TurnCompleted``
refused       ``send`` raised; an ``ErrorEvent`` with          ``turn_ended`` failed:
              ``resume_failed`` or ``input_rejected``          ``resume_failed`` / ``send_failed``
                                                              (cursor unchanged, not marked)
unknown       any other ``ErrorEvent`` of the turn (a rate     ``turn_ended`` with
              limit included) before acceptance; the stream   ``rate_limited`` or
              ended, the process died or the service stopped  ``delivery_unknown`` (cursor
              before any evidence                             unchanged, marked possibly seen,
                                                              never re-sent by itself)
============  ==============================================  ==================================

After ``accepted`` every later event belongs to the started turn (an error then ends it as
``failed``/``rate_limited`` with the partial answer). W4a-c map their vendor's signals onto
these: an adapter sets ``ExecutionError.input_rejected`` only when the vendor itself said the
input was not taken; when in doubt it leaves the event ``unknown``.

How a turn ends. Every adapter ends a turn with ``TurnCompleted``, an ``ErrorEvent`` naming
it, or the end of the session's event stream. Codex writes nothing for an ``interrupted`` turn
today, so W4b must close that gap; until it does, the host waits ``stop_confirm_seconds`` and
records ``unconfirmed``, after which the session is recycled before another turn.
"""

from collections.abc import Awaitable, Callable
from enum import StrEnum
from typing import Literal

from orchestra.drivers.base import DriverEvent, ErrorEvent, ExecutionError, TurnStarted
from orchestra.schemas.common import FrozenModel, Vendor
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalOption,
    ApprovalPrompt,
    Capability,
)

__all__ = [
    "MEMBER_PROFILES",
    "ApprovalBinding",
    "ApprovalOption",
    "ApprovalPrompt",
    "Delivery",
    "MemberApproval",
    "MemberProfile",
    "ask_or_refuse",
    "confirms_turn",
    "delivery_of",
    "refusal_of",
]

MemberApproval = Callable[[ApprovalPrompt], Awaitable[str]]
"""The callback an adapter gets for one member session: prompt -> option id. The session host
builds it per session and binds each call to the member's running turn (ApprovalBinding); with
no running turn it returns the refusal without asking. An exception, a cancellation or a
timeout inside the adapter's call counts as the refusal (:func:`refusal_of`)."""


class MemberProfile(FrozenModel):
    """What the session host may rely on for one vendor in member mode. ``Capability`` values
    that are not ``available`` must not be offered on the page as working (PCH-15)."""

    vendor: Vendor
    turn_started_confirms: bool
    """Whether the driver's ``TurnStarted`` is the vendor's own confirmation."""
    steer: Literal["confirmed", "receipt", "written", "never"]
    """``confirmed``: ``True`` from ``steer`` means the vendor accepted it; ``receipt``: the same,
    but only because the CLI acknowledged it (Claude ``command_lifecycle``); written without
    one, the driver raises and the result is ``unknown``; ``written``: it only
    means the input was written (Claude stdin), recorded as ``unknown``; ``never``: always
    ``False``, the message is queued (agy)."""
    stop: Literal["interrupt", "cancel"]
    approvals: Capability
    delegate: Capability
    """Gate P-A/P-B: the MCP proxy sees the same session id and the member's directory."""
    direct: Capability
    """Gate P-C: login, user settings and a single MCP server in member mode."""


MEMBER_PROFILES: dict[Vendor, MemberProfile] = {
    Vendor.CLAUDE: MemberProfile(
        vendor=Vendor.CLAUDE,
        turn_started_confirms=False,
        steer="receipt",
        stop="interrupt",
        approvals=Capability.UNVERIFIED,
        delegate=Capability.UNVERIFIED,
        direct=Capability.UNVERIFIED,
    ),
    Vendor.CODEX: MemberProfile(
        vendor=Vendor.CODEX,
        turn_started_confirms=True,
        steer="confirmed",
        stop="interrupt",
        approvals=Capability.UNVERIFIED,
        delegate=Capability.UNVERIFIED,
        direct=Capability.UNVERIFIED,
    ),
    Vendor.AGY: MemberProfile(
        vendor=Vendor.AGY,
        turn_started_confirms=False,
        steer="never",
        stop="cancel",
        approvals=Capability.UNVERIFIED,
        delegate=Capability.UNVERIFIED,
        direct=Capability.UNVERIFIED,
    ),
}
"""All unverified until the gates of architecture 13.9 are run; W4 and S4 update them."""


class Delivery(StrEnum):
    """What one sent turn came to, as far as the vendor showed it (module docstring)."""

    ACCEPTED = "accepted"
    REFUSED = "refused"
    UNKNOWN = "unknown"


def delivery_of(vendor: Vendor, event: DriverEvent) -> Delivery | None:
    """The delivery outcome ``event`` (of the turn just sent, not yet accepted) proves, or
    ``None`` when it proves nothing (keep waiting)."""
    match event:
        case TurnStarted():
            return Delivery.ACCEPTED if MEMBER_PROFILES[vendor].turn_started_confirms else None
        case ErrorEvent(turn=None):
            return None
        case ErrorEvent(
            error=ExecutionError(resume_failed=True) | ExecutionError(input_rejected=True)
        ):
            return Delivery.REFUSED
        case ErrorEvent():
            return Delivery.UNKNOWN
        case _ if event.kind in ("progress", "tool_step", "turn.completed"):
            return Delivery.ACCEPTED
        case _:
            return None


def confirms_turn(vendor: Vendor, event: DriverEvent) -> bool:
    """Whether ``event`` (of the turn just sent) proves the vendor took the input."""
    return delivery_of(vendor, event) is Delivery.ACCEPTED


def refusal_of(prompt: ApprovalPrompt) -> str:
    """The option every failure path answers with."""
    return prompt.refusal


async def ask_or_refuse(callback: MemberApproval, prompt: ApprovalPrompt) -> str:
    """Call ``callback``; any exception, or an answer that is not an option, is the refusal.
    Adapters call this rather than the callback itself. Cancellation propagates (the turn is
    going away) after which the adapter refuses on its side."""
    try:
        answer = await callback(prompt)
    except Exception:  # noqa: BLE001 - every failure is a refusal (PCH-10)
        return prompt.refusal
    if answer not in {option.id for option in prompt.options}:
        return prompt.refusal
    return answer
