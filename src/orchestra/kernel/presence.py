"""Whether the user is there to answer (T-079). Pure: the state in, a verdict out.

The user is away while an unattended run is active, or after they said so (``presence.set``)
until they write in the chat or say they are back. A question about a tool is not put to an
absent user and not waited for."""

from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.payloads import UnattendedStatus

UNATTENDED = "无人值守"
AWAY_SWITCH = "我先离开"


def away_reason(state: KernelState) -> str | None:
    """Why the user counts as away, or ``None`` when they are here."""
    run = state.unattended
    if run is not None and run.status is UnattendedStatus.ACTIVE:
        return UNATTENDED
    return AWAY_SWITCH if state.away else None


def user_present(state: KernelState) -> bool:
    return away_reason(state) is None


def presence_line(state: KernelState) -> str:
    """The line at the head of every package a brain is sent, for example
    ``[用户: 不在 (无人值守)]``."""
    reason = away_reason(state)
    return "[用户: 在场]" if reason is None else f"[用户: 不在 ({reason})]"
