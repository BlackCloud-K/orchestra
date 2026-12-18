"""State projections and state machines (architecture.md 3.2, 4.6).

``check`` (for commands) and ``reduce`` (for replay) share one implementation, ``apply``.
"""

from orchestra.kernel.reducers.core import apply, check, initial_state, reduce, replay
from orchestra.kernel.reducers.errors import InvalidEventError, RejectCode
from orchestra.kernel.reducers.state import STATE_VERSION, KernelState

__all__ = [
    "STATE_VERSION",
    "InvalidEventError",
    "KernelState",
    "RejectCode",
    "apply",
    "check",
    "initial_state",
    "reduce",
    "replay",
]
