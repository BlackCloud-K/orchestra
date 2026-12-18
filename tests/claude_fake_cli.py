"""Stand-in for ``claude`` stream-json used by the Claude driver tests (never the real CLI).

Usage: ``python claude_fake_cli.py <scenario.json> [claude flags...]``

The scenario is a JSON object ``{"dir": path, "rules": [...]}``. Every line read from
stdin is matched against the rules in order (first match wins). A rule has ``on`` (``"user"`` or
``"control"``), optionally ``subtype`` (control requests), ``contains`` (text a user message must
contain), ``instance`` (which process start, 0-based, it applies to) and ``times`` (how often it may
fire). Its actions: ``emit`` (a list written to stdout in order: JSON objects, ``{"$sleep": s}``,
``{"$raw": "text"}``, ``{"$wait_file": path}`` which blocks until that file exists), ``stderr``
(text for stderr), ``write`` (``{relative path: text}`` files created under the working directory
before ``emit``, how a stand-in worker delivers; ``$TASK`` becomes the working directory's name,
which is the task id), ``spawn`` (a path: start a process of its own that runs until killed and
write its pid there, before ``emit``) and ``exit`` (end the process with that code).
A rule with ``once`` (a marker name) fires only if ``dir/<marker>`` is missing and creates it, so
"the first turn hits the limit, a later process does not" works across processes.
Inside emitted objects the string ``$SESSION`` becomes the session id from the command line,
``$REQ`` becomes the request id of the control request, and a ``"_pad": n`` key is replaced by a
filler string of ``n`` characters (to exceed the 64 KiB readline limit).
Each process writes ``pid-<pid>.txt`` and appends every command line and message it receives to
``log-<pid>.jsonl`` in ``dir`` (one writer per file: Windows has no atomic append).
"""

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, cast

Json = dict[str, Any]


def substitute(value: Any, session: str, request: str) -> Any:
    if isinstance(value, str):
        return value.replace("$SESSION", session).replace("$REQ", request)
    if isinstance(value, list):
        items = cast("list[Any]", value)
        return [substitute(v, session, request) for v in items]
    if isinstance(value, dict):
        mapping = cast("Json", value)
        out: Json = {k: substitute(v, session, request) for k, v in mapping.items() if k != "_pad"}
        if "_pad" in mapping:
            out["pad"] = "x" * int(mapping["_pad"])
        return out
    return value


def spawn_grandchild(record_to: Path) -> None:
    """Start a process of the stand-in's own (as a tool command would) that runs until it is
    killed, and write its pid to ``record_to`` (T-094: does it end with the session?)."""
    grand = subprocess.Popen(
        [sys.executable, "-c", "import time\nwhile True:\n    time.sleep(1)\n"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    record_to.write_text(str(grand.pid), encoding="utf-8")


def write(text: str) -> None:
    sys.stdout.buffer.write(text.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def wait_for_file(path: Path, limit: float = 120.0) -> None:
    deadline = time.monotonic() + limit
    while not path.exists() and time.monotonic() < deadline:
        time.sleep(0.05)


def emit(items: list[Json], session: str, request: str) -> None:
    for item in items:
        if "$sleep" in item:
            time.sleep(float(item["$sleep"]))
        elif "$raw" in item:
            write(str(item["$raw"]))
        elif "$wait_file" in item:
            wait_for_file(Path(str(item["$wait_file"])))
        else:
            write(json.dumps(substitute(item, session, request), ensure_ascii=False))


def matches(rule: Json, instance: int, message: Json, used: dict[int, int], index: int) -> bool:
    wanted = "user" if rule["on"] == "user" else "control_request"
    if message.get("type") != wanted or rule.get("instance") not in (None, instance):
        return False
    times = rule.get("times")
    if times is not None and used.get(index, 0) >= times:
        return False
    if wanted == "control_request" and rule.get("subtype") != message["request"]["subtype"]:
        return False
    contains = rule.get("contains")
    return not contains or contains in json.dumps(message, ensure_ascii=False)


def marked(rule: Json, directory: Path) -> bool:
    """Whether a ``once`` rule has fired already (in this or an earlier process)."""
    once = rule.get("once")
    return bool(once) and (directory / str(once)).exists()


def session_from_argv(argv: list[str]) -> str:
    for flag in ("--session-id", "--resume"):
        if flag in argv:
            return argv[argv.index(flag) + 1]
    return "no-session"


def sentinel_env() -> Json:
    """The ``ORCHESTRA_*`` and ``SENTINEL_*`` variables this process was started with."""
    prefixes = ("ORCHESTRA_", "SENTINEL_")
    return {k: v for k, v in os.environ.items() if k.upper().startswith(prefixes)}


def main() -> None:
    scenario: Json = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    argv = sys.argv[2:]
    session = session_from_argv(argv)
    directory = Path(scenario["dir"])
    instance = len(list(directory.glob("pid-*.txt")))
    (directory / f"pid-{os.getpid()}.txt").write_text(str(time.time()), encoding="utf-8")
    log = directory / f"log-{os.getpid()}.jsonl"

    def record(entry: Json) -> None:
        row = {"t": time.time(), "instance": instance, **entry}
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")

    record({"argv": argv, "cwd": str(Path.cwd()), "env": sentinel_env()})
    rules: list[Json] = scenario["rules"]
    used: dict[int, int] = {}
    for raw in sys.stdin.buffer:
        message: Json = json.loads(raw.decode("utf-8"))
        record({"msg": message})
        request = str(message.get("request_id", ""))
        for index, rule in enumerate(rules):
            if matches(rule, instance, message, used, index) and not marked(rule, directory):
                used[index] = used.get(index, 0) + 1
                if rule.get("once"):
                    (directory / str(rule["once"])).write_text("1", encoding="utf-8")
                for name, text in rule.get("write", {}).items():
                    target = Path.cwd() / name
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(
                        text.replace("$TASK", Path.cwd().name), encoding="utf-8", newline="\n"
                    )
                if rule.get("stderr"):
                    sys.stderr.write(str(rule["stderr"]) + "\n")
                    sys.stderr.flush()
                if rule.get("spawn"):
                    spawn_grandchild(Path(str(rule["spawn"])))
                emit(rule.get("emit", []), session, request)
                if "exit" in rule:
                    sys.exit(int(rule["exit"]))
                break


if __name__ == "__main__":
    main()
