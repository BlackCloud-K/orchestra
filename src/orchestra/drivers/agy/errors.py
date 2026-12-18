"""Errors raised by the agy driver. Every message gives the reason and a next step (NFR-20)."""

from pydantic import JsonValue


class AgyDriverError(Exception):
    """Base class for agy driver failures."""


class AgyNotFoundError(AgyDriverError):
    """The ``agy`` executable could not be located."""


class AgyProcessExitedError(AgyDriverError):
    """The ``agy acp`` process ended (or its pipe broke) while a request was in flight."""


class AgyCommandError(AgyDriverError):
    """A one-shot ``agy`` command (``/usage``) failed, timed out or answered oddly."""


class AgyRequestTimeoutError(AgyDriverError):
    """An ``agy acp`` JSON-RPC request did not receive a response within the timeout."""


class AgyRpcError(AgyDriverError):
    """``agy acp`` returned a JSON-RPC error response."""

    def __init__(self, method: str, code: int, message: str, data: JsonValue = None) -> None:
        self.method = method
        self.code = code
        self.rpc_message = message
        self.data = data
        super().__init__(f"`agy acp` {method} failed (code {code}): {message}")
