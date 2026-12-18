"""JavaScript bridge exposed to the console webpage via ``window.pywebview.api`` (WP4.1, WP4.9)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

NotifySender = Callable[[str, str], None]
AccentHandler = Callable[[str], None]
PageUrl = Callable[[], str | None]

# Windows ``Shell_NotifyIconW`` limits: 256 chars for the body, 64 for the title (incl. NUL).
MAX_NOTIFY_BODY = 255
MAX_NOTIFY_TITLE = 63

# The console's accent colors (T-081); the first is the default.
ACCENT_NAMES = ("ultramarine", "indigo", "navy", "violet", "ink")
DEFAULT_ACCENT = ACCENT_NAMES[0]


def normalize_accent(value: object) -> str:
    """``value`` if it is one of the five accent names, else the default (ultramarine)."""
    return value if isinstance(value, str) and value in ACCENT_NAMES else DEFAULT_ACCENT


def clip_text(text: str, limit: int) -> str:
    """Return ``text`` cut to at most ``limit`` characters, ending in an ellipsis if cut."""
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "\u2026"


class ConsoleBridge:
    """Object passed as ``js_api`` to ``pywebview.create_window``.

    Only public methods are exposed to JavaScript; internal state is kept private so
    pywebview does not serialize or expose non-JSON helpers.
    """

    def __init__(
        self,
        *,
        token: str,
        port: int,
        notifier: NotifySender | None = None,
        page_url: PageUrl | None = None,
        accent_handler: AccentHandler | None = None,
    ) -> None:
        self._token = token
        self._port = port
        self._notifier = notifier
        self._page_url = page_url
        self._accent_handler = accent_handler

    def get_token(self) -> str:
        """Return the kernel bearer token, only to a page served by the kernel itself.

        The window could be navigated elsewhere (a link, a redirect); a page from another origin
        gets an empty string, never the token. Without a page URL source nothing is returned.
        """
        if self._page_url is None:
            return ""
        try:
            url = self._page_url()
        except Exception:
            logger.exception("Could not read the current page URL; the token is withheld")
            return ""
        if url is not None and _is_kernel_page(url, self._port):
            return self._token
        logger.warning("Token request from a page outside the kernel origin was refused")
        return ""

    def get_port(self) -> int:
        """Return the kernel HTTP port."""
        return self._port

    def notify(self, title: str, body: str) -> None:
        """Show a Windows notification; log and swallow errors so JS never fails."""
        if self._notifier is None:
            logger.warning("Notification skipped (no notifier attached): %s", title)
            return
        try:
            self._notifier(clip_text(title, MAX_NOTIFY_TITLE), clip_text(body, MAX_NOTIFY_BODY))
        except Exception:
            logger.warning("Failed to send Windows notification: %s", title, exc_info=True)

    def set_accent(self, name: object) -> None:
        """Switch the tray, window and taskbar icons to accent ``name``.

        Names outside the five accents are ignored and logged; errors are logged, never raised.
        """
        if not isinstance(name, str) or name not in ACCENT_NAMES:  # the page can send anything
            logger.warning("Ignored an unknown accent name from the page: %r", name)
            return
        if self._accent_handler is None:
            logger.debug("Accent %s not applied (no handler attached)", name)
            return
        try:
            self._accent_handler(name)
        except Exception:
            logger.warning("Failed to apply accent %s", name, exc_info=True)


def _is_kernel_page(url: str, port: int) -> bool:
    """Whether ``url`` is on the kernel's own origin (http, 127.0.0.1, the kernel port)."""
    try:
        parts = urlsplit(url)
        host, url_port = parts.hostname, parts.port
    except ValueError:
        return False
    return parts.scheme == "http" and host == "127.0.0.1" and url_port == port


def attach_page_url(bridge: ConsoleBridge, page_url: PageUrl | None) -> None:
    """Attach the source of the current page URL; ``get_token`` needs it to answer."""
    bridge._page_url = page_url  # pyright: ignore[reportPrivateUsage]  # module-internal helper


def attach_notifier(bridge: ConsoleBridge, notifier: NotifySender | None) -> None:
    """Attach or replace the notification sender on ``bridge`` without exposing a JS method."""
    bridge._notifier = notifier  # pyright: ignore[reportPrivateUsage]  # module-internal helper


def attach_accent_handler(bridge: ConsoleBridge, handler: AccentHandler | None) -> None:
    """Attach or replace the icon updater ``set_accent`` calls, without exposing a JS method."""
    bridge._accent_handler = handler  # pyright: ignore[reportPrivateUsage]  # module-internal helper
