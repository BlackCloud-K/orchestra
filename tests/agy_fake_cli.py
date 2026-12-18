"""Stand-in for ``agy`` used by the agy ACP driver tests (never the real CLI).

Usage: ``python agy_fake_cli.py <scenario.json> [agy flags...]``

* ``-p /usage ...``: prints ``usage.stdout`` (after ``usage.sleep`` seconds) and exits with
  ``usage.exit``.
* ``acp ...``: speaks ACP JSON-RPC 2.0 over stdio. A prompt rule with ``spawn`` (a path) first
  starts a process of its own that runs until killed and writes its pid there.
"""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

Json = dict[str, Any]


def substitute(value: Any, session_id: str) -> Any:
    if isinstance(value, str):
        return value.replace("$SID", session_id)
    if isinstance(value, list):
        items = cast("list[Any]", value)
        return [substitute(v, session_id) for v in items]
    if isinstance(value, dict):
        mapping = cast("Json", value)
        out: Json = {k: substitute(v, session_id) for k, v in mapping.items() if k != "_pad"}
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


def write_line(text: str) -> None:
    sys.stdout.buffer.write(text.encode("utf-8") + b"\n")
    sys.stdout.buffer.flush()


def write_json(obj: Json, session_id: str) -> None:
    write_line(json.dumps(substitute(obj, session_id), ensure_ascii=False))


def matches(rule: Json, instance: int, message: Json, used: dict[int, int], index: int) -> bool:
    if rule.get("instance") not in (None, instance):
        return False
    times = rule.get("times")
    if times is not None and used.get(index, 0) >= times:
        return False
    method = rule.get("method")
    if method is not None and message.get("method") != method:
        return False
    contains = rule.get("contains")
    return not contains or contains in json.dumps(message, ensure_ascii=False)


def _run_usage(scenario: Json) -> None:
    config: Json = scenario.get("usage", {})
    time.sleep(float(config.get("sleep", 0)))
    if config.get("stderr"):
        sys.stderr.write(str(config["stderr"]) + "\n")
    sys.stdout.write(str(config.get("stdout", "")))
    sys.stdout.flush()
    sys.exit(int(config.get("exit", 0)))


def _handle_rpc(
    method: str,
    rid: Any,
    message: Json,
    *,
    instance: int,
    session_id: str,
    rpc_rules: list[Json],
    used_rpc: dict[int, int],
) -> None:
    for idx, rule in enumerate(rpc_rules):
        if not matches(rule, instance, message, used_rpc, idx):
            continue
        used_rpc[idx] = used_rpc.get(idx, 0) + 1
        if rule.get("sleep"):
            time.sleep(float(rule["sleep"]))
        if rule.get("stderr"):
            sys.stderr.write(str(rule["stderr"]) + "\n")
            sys.stderr.flush()
        if "exit" in rule:
            sys.exit(int(rule["exit"]))
        if "error" in rule:
            write_json({"jsonrpc": "2.0", "id": rid, "error": rule["error"]}, session_id)
        else:
            write_json({"jsonrpc": "2.0", "id": rid, "result": rule.get("result", {})}, session_id)
        return
    defaults: dict[str, Json] = {
        "initialize": {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}},
        "session/new": {"sessionId": session_id},
        "session/load": {},
        "session/set_model": {},
    }
    write_json({"jsonrpc": "2.0", "id": rid, "result": defaults[method]}, session_id)


def _emit_updates(
    updates: list[Json], session_id: str, srv_id: int, record: Callable[[Json], None]
) -> int:
    for item in updates:
        if "$sleep" in item:
            time.sleep(float(item["$sleep"]))
        elif "$raw" in item:
            write_line(str(item["$raw"]))
        elif "$permission_request" in item:
            srv_id += 1
            write_json(
                {
                    "jsonrpc": "2.0",
                    "id": srv_id,
                    "method": "session/request_permission",
                    "params": item["$permission_request"],
                },
                session_id,
            )
            perm_raw = sys.stdin.buffer.readline()
            if perm_raw:
                record({"msg": json.loads(perm_raw.decode("utf-8"))})
        else:
            write_json({"jsonrpc": "2.0", "method": "session/update", "params": item}, session_id)
    return srv_id


def _handle_prompt(
    rid: Any,
    message: Json,
    *,
    instance: int,
    session_id: str,
    prompt_rules: list[Json],
    used_prompt: dict[int, int],
    srv_id: int,
    record: Callable[[Json], None],
) -> int:
    for idx, rule in enumerate(prompt_rules):
        if not matches(rule, instance, message, used_prompt, idx):
            continue
        used_prompt[idx] = used_prompt.get(idx, 0) + 1
        if rule.get("spawn"):
            spawn_grandchild(Path(str(rule["spawn"])))
        if rule.get("stderr"):
            sys.stderr.write(str(rule["stderr"]) + "\n")
            sys.stderr.flush()
        srv_id = _emit_updates(rule.get("updates", []), session_id, srv_id, record)
        if rule.get("hang"):  # ignores session/cancel: the turn never ends by itself
            time.sleep(3600)
        if rule.get("wait_cancel"):
            for cancel_raw in sys.stdin.buffer:
                cancel_msg: Json = json.loads(cancel_raw.decode("utf-8"))
                record({"msg": cancel_msg})
                if cancel_msg.get("method") == "session/cancel":
                    break
            res = rule.get("cancel_result", {"stopReason": "cancelled", "usage": {}})
            write_json({"jsonrpc": "2.0", "id": rid, "result": res}, session_id)
            return srv_id
        if "exit" in rule:
            sys.exit(int(rule["exit"]))
        if "error" in rule:
            write_json({"jsonrpc": "2.0", "id": rid, "error": rule["error"]}, session_id)
        else:
            res = rule.get("result", {"stopReason": "end_turn", "usage": {}})
            write_json({"jsonrpc": "2.0", "id": rid, "result": res}, session_id)
        return srv_id
    write_json(
        {"jsonrpc": "2.0", "id": rid, "result": {"stopReason": "end_turn", "usage": {}}},
        session_id,
    )
    return srv_id


def sentinel_env() -> Json:
    """The ``ORCHESTRA_*`` and ``SENTINEL_*`` variables this process was started with."""
    prefixes = ("ORCHESTRA_", "SENTINEL_")
    return {k: v for k, v in os.environ.items() if k.upper().startswith(prefixes)}


def main() -> None:
    scenario: Json = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    argv = sys.argv[2:]
    directory = Path(scenario["dir"])
    instance = len(list(directory.glob("pid-*.txt")))
    (directory / f"pid-{os.getpid()}.txt").write_text(str(time.time()), encoding="utf-8")
    log = directory / f"log-{os.getpid()}.jsonl"

    def record(entry: Json) -> None:
        row = {"t": time.time(), "instance": instance, **entry}
        with log.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(row) + "\n")

    record({"argv": argv, "cwd": str(Path.cwd()), "env": sentinel_env()})
    if "-p" in argv:
        _run_usage(scenario)

    session_id = str(scenario.get("session_id", "00000000-0000-4000-8000-0000000000c1"))
    rpc_rules: list[Json] = scenario.get("rpc_rules", [])
    prompt_rules: list[Json] = scenario.get("prompt_rules", [])
    used_rpc: dict[int, int] = {}
    used_prompt: dict[int, int] = {}
    srv_id = 1000

    for raw in sys.stdin.buffer:
        message: Json = json.loads(raw.decode("utf-8"))
        record({"msg": message})
        method = message.get("method")
        rid = message.get("id")
        if method in ("initialize", "session/new", "session/load", "session/set_model"):
            _handle_rpc(
                str(method),
                rid,
                message,
                instance=instance,
                session_id=session_id,
                rpc_rules=rpc_rules,
                used_rpc=used_rpc,
            )
        elif method == "session/prompt":
            srv_id = _handle_prompt(
                rid,
                message,
                instance=instance,
                session_id=session_id,
                prompt_rules=prompt_rules,
                used_prompt=used_prompt,
                srv_id=srv_id,
                record=record,
            )


if __name__ == "__main__":
    main()
