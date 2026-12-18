"""Why an event cannot be applied to the current state."""

from enum import StrEnum


class RejectCode(StrEnum):
    """Machine-readable category of a rejection; the command layer copies it into
    ``command.rejected``."""

    INVALID_PAYLOAD = "invalid_payload"
    MISSING_SCOPE = "missing_scope"
    """The envelope lacks the mission or branch the event needs, or names a different one."""
    UNKNOWN_OBJECT = "unknown_object"
    DUPLICATE = "duplicate"
    ILLEGAL_TRANSITION = "illegal_transition"
    CONFLICT = "conflict"
    """Another object already holds what the event asks for (active mission, seat)."""
    NOT_AUTHORIZED = "not_authorized"
    DECISION_SUPERSEDED = "decision_superseded"
    MISSION_NOT_ACTIVE = "mission_not_active"
    NOT_VERIFIABLE = "not_verifiable"
    REQUIREMENTS_REVIEW = "requirements_review"
    OUT_OF_ORDER = "out_of_order"
    STALE_STATE = "stale_state"
    """The caller acted on a status that has changed since it looked (optimistic concurrency)."""


class InvalidEventError(Exception):
    """The event is not valid in the current state. Nothing was changed.

    ``reason`` says what is wrong and ``hint`` what to do next (NFR-20).
    """

    def __init__(self, code: RejectCode, reason: str, hint: str) -> None:
        super().__init__(f"{reason}. {hint}")
        self.code = code
        self.reason = reason
        self.hint = hint
