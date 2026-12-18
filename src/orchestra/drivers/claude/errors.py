"""Errors raised by the Claude driver. Every message gives the reason and a next step (NFR-20)."""


class ClaudeDriverError(Exception):
    """Base class for Claude driver failures."""


class ClaudeNotFoundError(ClaudeDriverError):
    """The ``claude`` executable could not be located."""


class ClaudeProcessExitedError(ClaudeDriverError):
    """The ``claude`` process ended (or its pipe broke) while a request was pending."""


class ClaudeRequestTimeoutError(ClaudeDriverError):
    """A control request got no answer within its timeout."""
