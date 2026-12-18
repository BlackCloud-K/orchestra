"""Console-script entry: answers the personal MCP handshake before the heavy imports (T-123).

Claude Code gives up on ``server/discover`` after about three seconds, but importing
``orchestra.cli.main`` (typer, fastapi, the kernel) can take that long. For exactly
``mcp --personal --harness <vendor> [--config-dir D] [--state-dir D] [--entry native]``
this module therefore replies to the handshake with the standard library only
(``orchestra.handshake``), and hands the first other line, with the rest of stdin, to
``serve_personal_stdio``. Every other command line runs the typer app unchanged.

Keep this module free of third-party imports; the heavy ones happen inside functions.
"""

import contextlib
import importlib
import sys
import threading
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_HARNESSES = frozenset({"claude", "codex", "agy"})


@dataclass(frozen=True, slots=True)
class FastArgs:
    harness: str
    config_dir: Path | None
    state_dir: Path | None = None


def parse_fast_args(argv: Sequence[str]) -> FastArgs | None:
    """The arguments of a personal MCP launch, or ``None`` for any other command line.

    Strict on purpose: ``mcp --personal --harness H`` plus optional ``--config-dir D``,
    ``--state-dir D`` and ``--entry native``, each at most once, in any order, with values as
    separate arguments.
    Anything else (``--help``, ``--harness=claude``, other options) belongs to typer.
    """
    if len(argv) < 4 or argv[0] != "mcp":
        return None
    harness: str | None = None
    config_dir: str | None = None
    state_dir: str | None = None
    entry_seen = False
    personal = False
    rest = list(argv[1:])
    while rest:
        flag = rest.pop(0)
        if flag == "--personal" and not personal:
            personal = True
        elif flag in ("--harness", "--config-dir", "--state-dir", "--entry") and rest:
            value = rest.pop(0)
            if flag == "--harness" and harness is None and value in _HARNESSES:
                harness = value
            elif flag == "--config-dir" and config_dir is None and value:
                config_dir = value
            elif flag == "--state-dir" and state_dir is None and value:
                state_dir = value
            elif flag == "--entry" and not entry_seen and value == "native":
                entry_seen = True
            else:
                return None
        else:
            return None
    if not personal or harness is None:
        return None
    return FastArgs(
        harness,
        Path(config_dir) if config_dir is not None else None,
        Path(state_dir) if state_dir is not None else None,
    )


def _preload() -> None:
    """Import the proxy while the host is still talking handshake."""
    with contextlib.suppress(Exception):  # the real import reports its own failure later
        importlib.import_module("orchestra.mcp.personal")


def _chain(first: bytes, rest: BinaryIO) -> Iterator[bytes]:
    yield first
    yield from rest


def serve_fast(args: FastArgs, stdin: BinaryIO, stdout: BinaryIO) -> bool:
    """Answer handshake lines; on the first other line serve everything from there.

    Returns ``True`` when it handed over to the full proxy, ``False`` at EOF.
    """
    import json  # noqa: PLC0415

    from orchestra.handshake import handshake_reply  # noqa: PLC0415

    threading.Thread(target=_preload, name="orchestra-preload", daemon=True).start()
    for raw in stdin:
        line = raw.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        reply = None
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            msg = None
        if isinstance(msg, dict):
            reply = handshake_reply(msg)  # pyright: ignore[reportUnknownArgumentType] - dict
        if reply is None:
            _hand_over(args, _chain(raw, stdin))
            return True
        if reply.response is not None:
            stdout.write((json.dumps(reply.response, ensure_ascii=False) + "\n").encode("utf-8"))
            stdout.flush()
    return False


def _hand_over(args: FastArgs, lines: Iterator[bytes]) -> None:
    from orchestra.mcp.personal import serve_personal_stdio  # noqa: PLC0415
    from orchestra.schemas.common import Vendor  # noqa: PLC0415

    serve_personal_stdio(
        Vendor(args.harness), config_dir=args.config_dir, state_dir=args.state_dir, lines=lines
    )


def main() -> None:
    """The ``orchestra`` console script."""
    fast = parse_fast_args(sys.argv[1:])
    if fast is None:
        from orchestra.cli.main import app  # noqa: PLC0415

        app()
        return
    serve_fast(fast, sys.stdin.buffer, sys.stdout.buffer)


if __name__ == "__main__":
    main()
