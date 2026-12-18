"""Stand-in for ``codex app-server`` used by the Codex driver tests (never the real CLI).

Usage: ``python codex_fake_server.py <scenario.json> app-server``

The scenario is a JSON object ``{"log": path, "pids": path, "rules": [...]}``. Every request is
matched against the rules in order (first match wins); a rule has ``method`` and optionally
``where`` (top-level params that must be equal), ``instance`` (which process start, 0-based, the
rule applies to) and ``times`` (how often it may fire). Its actions are: ``before`` /
``after`` (notifications written before / after the response), ``result`` or ``error`` (the
response), ``stderr`` (text for stderr), ``hang`` (never answer), ``spawn`` (a path: first start
a process of its own that runs until killed and write its pid there) and ``exit`` (end the
process).
``initialize`` is answered by default; unknown methods get a JSON-RPC error.
Every message received is appended to the ``log`` file with the process instance number; with
``env_log`` each process also appends the ``ORCHESTRA_*`` / ``SENTINEL_*`` variables it saw.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

Json = dict[str, Any]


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


def send(message: Json) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def matches(rule: Json, instance: int, message: Json, used: dict[int, int], index: int) -> bool:
    if rule["method"] != message.get("method"):
        return False
    if rule.get("instance") not in (None, instance):
        return False
    times = rule.get("times")
    if times is not None and used.get(index, 0) >= times:
        return False
    params: Json = message.get("params") or {}
    where: Json = rule.get("where") or {}
    return all(params.get(key) == value for key, value in where.items())


def handle(rule: Json, message: Json) -> bool:
    """Run a rule; return False when the process must exit."""
    if rule.get("spawn"):
        spawn_grandchild(Path(str(rule["spawn"])))
    for note in rule.get("before", []):
        send(note)
    if rule.get("stderr"):
        sys.stderr.write(str(rule["stderr"]) + "\n")
        sys.stderr.flush()
    if not rule.get("hang") and "id" in message:
        if "error" in rule:
            send({"id": message["id"], "error": rule["error"]})
        else:
            send({"id": message["id"], "result": rule.get("result", {})})
    for note in rule.get("after", []):
        send(note)
    return not rule.get("exit")


def main() -> None:
    scenario: Json = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    pids = Path(scenario["pids"])
    previous = pids.read_text(encoding="utf-8").splitlines() if pids.exists() else []
    instance = len(previous)
    with pids.open("a", encoding="utf-8") as handle_file:
        handle_file.write(f"{os.getpid()}\n")
    env_log = scenario.get("env_log")
    if env_log:
        prefixes = ("ORCHESTRA_", "SENTINEL_")
        seen = {k: v for k, v in os.environ.items() if k.upper().startswith(prefixes)}
        with Path(env_log).open("a", encoding="utf-8") as env_file:
            env_file.write(json.dumps({"instance": instance, "env": seen}) + "\n")
    rules: list[Json] = scenario["rules"]
    used: dict[int, int] = {}
    log = Path(scenario["log"])
    for raw in sys.stdin.buffer:
        message: Json = json.loads(raw.decode("utf-8"))
        with log.open("a", encoding="utf-8") as log_file:
            log_file.write(json.dumps({"instance": instance, "msg": message}) + "\n")
        if "method" not in message:
            continue
        for index, rule in enumerate(rules):
            if matches(rule, instance, message, used, index):
                used[index] = used.get(index, 0) + 1
                if not handle(rule, message):
                    return
                break
        else:
            if message["method"] == "initialize":
                send({"id": message["id"], "result": {"userAgent": "fake/0", "platformOs": "x"}})
            elif "id" in message:
                err = {"code": -32601, "message": f"no scripted rule for {message['method']}"}
                send({"id": message["id"], "error": err})


if __name__ == "__main__":
    main()
