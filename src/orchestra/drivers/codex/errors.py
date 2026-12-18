"""Errors raised by the Codex driver. Every message gives the reason and a next step (NFR-20)."""


class CodexDriverError(Exception):
    """Base class for Codex driver failures."""


class CodexNotFoundError(CodexDriverError):
    """The native ``codex.exe`` could not be located."""


class AppServerExitedError(CodexDriverError):
    """The app-server process ended (or its pipe broke) while a request was pending."""


class RequestTimeoutError(CodexDriverError):
    """A JSON-RPC request got no answer within its timeout."""


class RpcError(CodexDriverError):
    """The app-server answered a request with a JSON-RPC error."""

    def __init__(self, method: str, code: int | None, message: str) -> None:
        super().__init__(
            f"codex app-server rejected {method} (code {code}): {message}. "
            "Check the request parameters against the Codex version in use "
            "(`codex --version`), then retry."
        )
        self.method = method
        self.code = code
        self.message = message
