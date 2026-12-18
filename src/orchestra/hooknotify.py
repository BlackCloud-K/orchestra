"""``python -m orchestra.hooknotify --harness <codex|agy|claude> --event <event>`` (T-121).

A notify hook of a native harness (COOP-26, architecture 6.2.3). It reads the hook's input on
stdin, takes the session id from it, claims from the personal service the finished results of
that MCP session not handed over yet, and prints them in the harness's own format:

* Codex and Claude ``UserPromptSubmit`` and ``PostToolUse``: a short notice as
  ``hookSpecificOutput.additionalContext``; ``Stop``: the results as ``decision: "block"``,
  which makes the harness go on for one more turn.
* agy ``PreInvocation``: a short notice as an injected system message; ``Stop``: the results
  as ``decision: "continue"``.

``Stop`` goes on only when results were claimed just now, so a result goes on at most once and
requests still running never keep a turn open. Every other case ends silently (exit code 0,
nothing printed): a delegate (``ORCHESTRA_DELEGATED``), no personal service, no session id, an
input that is not JSON, an event this harness has no notice for, or more than
:data:`BUDGET_SECONDS` spent. A missed notice loses nothing: ``ask_get`` reads every result.

Every tool call runs ``PostToolUse``, so this module uses the standard library only (no
pydantic, httpx, typer or ``orchestra.client``): Python starts in about 0.2 s, the CLI in about
2 s. It finds the service as :func:`orchestra.client.connect_personal` does: ``kernel.json`` and
``token`` in the personal state directory (``<config dir>/personal``).
"""

import ctypes
import http.client
import json
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import BinaryIO, cast

BUDGET_SECONDS = 1.5
"""The most a hook may take, start to end; past it, it ends silently."""

DELEGATED_ENV = "ORCHESTRA_DELEGATED"
"""Set in every delegate (:data:`orchestra.drivers.delegate_env.DELEGATED_ENV`)."""

CLAIM_PATH = "/api/v1/asks:claim"
STOP = "Stop"
WORKING_EVENTS: Mapping[str, frozenset[str]] = {
    "codex": frozenset({"UserPromptSubmit", "PostToolUse"}),
    "claude": frozenset({"UserPromptSubmit", "PostToolUse"}),
    "agy": frozenset({"PreInvocation"}),
}
"""The events of each harness that get a short notice while the session works."""
SESSION_FIELDS: Mapping[str, str] = {
    "codex": "session_id",
    "claude": "session_id",
    "agy": "conversationId",
}
"""Where each harness's hook input names its session (the id its MCP proxy sees too)."""

type Claim = Callable[[str, str, str, float], str | None]
"""``(harness, session, phase, timeout) -> notice``: ``None`` or empty when nothing is new."""


# ---------------------------------------------------------------------------- the rules


def is_delegated(env: Mapping[str, str]) -> bool:
    """The rule of :func:`orchestra.cli.guard.is_delegated`, kept here without its imports."""
    return env.get(DELEGATED_ENV, "").strip().lower() not in {"", "0", "false", "no"}


def phase_of(harness: str, event: str) -> str | None:
    """``working``, ``turn_end``, or ``None`` for an event this harness gets no notice in."""
    if harness not in SESSION_FIELDS:
        return None
    if event == STOP:
        return "turn_end"
    return "working" if event in WORKING_EVENTS[harness] else None


def session_of(harness: str, payload: Mapping[str, object]) -> str | None:
    value = payload.get(SESSION_FIELDS[harness])
    return value.strip() if isinstance(value, str) and value.strip() else None


def render(harness: str, event: str, text: str) -> dict[str, object]:
    """The hook output that hands ``text`` to the model in ``harness``'s own format."""
    if harness == "agy":
        if event == STOP:
            return {"decision": "continue", "reason": text}
        return {"injectSteps": [{"systemMessage": {"systemMessage": text}}]}
    if event == STOP:
        return {"decision": "block", "reason": text}
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


# ---------------------------------------------------------------------------- the service


def default_config_dir(env: Mapping[str, str], *, windows: bool) -> Path:
    """The rule of :func:`orchestra.kernel.config.default_config_dir`, without its imports."""
    if windows:
        base = env.get("LOCALAPPDATA")
        root = Path(base) if base else Path.home() / "AppData" / "Local"
        return root / "Orchestra"
    xdg = env.get("XDG_CONFIG_HOME")
    root = Path(xdg) if xdg else Path.home() / ".config"
    return root / "orchestra"


def personal_state_dir(env: Mapping[str, str], *, windows: bool = sys.platform == "win32") -> Path:
    """``<config dir>/personal``, as :func:`orchestra.kernel.config.personal_state_dir`."""
    return default_config_dir(env, windows=windows) / "personal"


def pid_alive(pid: int) -> bool:
    """Whether process ``pid`` runs (as :func:`orchestra.desktop.instance.is_pid_alive`). A
    registration of a process that ended is skipped at once: on Windows, a connection to a
    closed local port can take seconds to be refused."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, 0, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return bool(ok) and code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _object(text: str) -> dict[str, object] | None:
    """``text`` parsed as a JSON object; ``None`` for anything else."""
    value: object = json.loads(text)
    return cast("dict[str, object]", value) if isinstance(value, dict) else None


def find_service(
    state_dir: Path, *, alive: Callable[[int], bool] = pid_alive
) -> tuple[int, str] | None:
    """The port and token of the personal service registered in ``state_dir``; ``None`` when
    there is no readable registration of a live process or no token."""
    try:
        info = _object((state_dir / "kernel.json").read_text(encoding="utf-8"))
        token = (state_dir / "token").read_text(encoding="utf-8").strip()
    except (OSError, ValueError):
        return None
    port = info.get("port") if info is not None else None
    pid = info.get("pid") if info is not None else None
    if not isinstance(port, int) or not isinstance(pid, int) or not 0 < port < 65536:
        return None
    if not token or not alive(pid):
        return None
    return port, token


def http_claim(port: int, token: str) -> Claim:
    """A :data:`Claim` that asks the service on ``port`` as the MCP session of the hook."""

    def claim(harness: str, session: str, phase: str, timeout: float) -> str | None:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
        try:
            conn.request(
                "POST",
                CLAIM_PATH,
                body=json.dumps({"phase": phase}).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                    "X-Orchestra-Entry": "mcp",
                    "X-Orchestra-Vendor": harness,
                    "X-Orchestra-Session": session,
                },
            )
            resp = conn.getresponse()
            body = resp.read()
        finally:
            conn.close()
        if resp.status != 200:
            return None
        answer = _object(body.decode("utf-8"))
        text = answer.get("text") if answer is not None else None
        return text if isinstance(text, str) else None

    return claim


# ---------------------------------------------------------------------------- the hook


def _options(argv: Sequence[str]) -> tuple[str, str] | None:
    """``--harness`` and ``--event``; ``None`` for anything else (never argparse's exit 2,
    which some harnesses read as "block")."""
    found: dict[str, str] = {}
    words = list(argv)
    while words:
        flag = words.pop(0)
        if flag not in ("--harness", "--event") or not words or flag in found:
            return None
        found[flag] = words.pop(0)
    if set(found) != {"--harness", "--event"}:
        return None
    return found["--harness"], found["--event"]


def run(  # noqa: PLR0911 - one silent end per reason
    argv: Sequence[str],
    stdin: bytes,
    env: Mapping[str, str],
    *,
    state_dir: Path | None = None,
    claim: Claim | None = None,
    clock: Callable[[], float] = time.monotonic,
    budget: float = BUDGET_SECONDS,
) -> str | None:
    """The line to print for one hook call, or ``None`` to end silently. ``claim`` stands in
    for the service (tests); by default the one registered in ``state_dir`` is asked."""
    started = clock()
    options = _options(argv)
    if options is None or is_delegated(env):
        return None
    harness, event = options
    phase = phase_of(harness, event)
    if phase is None:
        return None
    try:
        hook_input = _object(stdin.decode("utf-8"))
    except ValueError:
        return None
    if hook_input is None:
        return None
    session = session_of(harness, hook_input)
    if session is None:
        return None
    if harness == "agy" and phase == "turn_end" and hook_input.get("continuationActive") is True:
        # agy asks hooks not to continue a continuation again (its loop guard); the results
        # stay unclaimed until the next notice.
        return None
    if claim is None:
        found = find_service(state_dir if state_dir is not None else personal_state_dir(env))
        if found is None:
            return None
        claim = http_claim(*found)
    remaining = budget - (clock() - started)
    if remaining <= 0:
        return None
    try:
        text = claim(harness, session, phase, remaining)
    except (OSError, ValueError, http.client.HTTPException):
        return None
    if not text or clock() - started > budget:
        return None
    return json.dumps(render(harness, event, text))


def main(
    argv: Sequence[str] | None = None,
    stdin: BinaryIO | None = None,
    stdout: BinaryIO | None = None,
) -> int:
    """Run the hook on this process's arguments, input and output; always exit code 0."""
    try:
        data = (stdin or sys.stdin.buffer).read()
        line = run(sys.argv[1:] if argv is None else argv, data, os.environ)
    except Exception:  # noqa: BLE001 - a hook never fails its harness
        return 0
    if line is not None:
        out = stdout or sys.stdout.buffer
        out.write(line.encode("utf-8") + b"\n")
        out.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
