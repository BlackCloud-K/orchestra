"""Orchestra: a local kernel that lets Claude Code, Codex and Antigravity work as one team."""

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    __version__: str

__all__ = ["__version__"]


def __getattr__(name: str) -> str:
    # Looked up on first use: importlib.metadata costs ~180 ms, which every notify hook run
    # (``python -m orchestra.hooknotify``, COOP-26) would otherwise pay without needing it.
    if name != "__version__":
        raise AttributeError(f"module 'orchestra' has no attribute {name!r}")
    from importlib.metadata import PackageNotFoundError, version  # noqa: PLC0415 - lazy on purpose

    try:
        found = version("orchestra-agents")
    except PackageNotFoundError:  # pragma: no cover - running from a source tree without install
        found = "0.0.0+unknown"
    globals()["__version__"] = found
    return found
