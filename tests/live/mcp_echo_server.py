"""A tiny MCP stdio server for the live contract tests: what does an MCP server learn about the
session that started it? Standard library only.

Usage: python mcp_echo_server.py <log.jsonl>
Every start and every request is appended to the log with the process env (filtered), parent
pid, cwd and the request params (initialize clientInfo, tools/call _meta, ...).
"""

import json
import os
import sys
import time
from pathlib import Path
from typing import cast

INTERESTING = (
    "SESSION",
    "CLAUDE",
    "CODEX",
    "AGY",
    "ANTIGRAVITY",
    "GEMINI",
    "THREAD",
    "CONVERSATION",
    "MCP",
    "TURN",
    "AGENT",
)


def log(path: Path, kind: str, **data: object) -> None:
    env = {k: v for k, v in os.environ.items() if any(s in k.upper() for s in INTERESTING)}
    rec = {
        "t": time.time(),
        "kind": kind,
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "cwd": str(Path.cwd()),
        "env": env,
        **data,
    }
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def reply(rid: object, result: dict[str, object]) -> None:
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": rid, "result": result}) + "\n")
    sys.stdout.flush()


def handle(path: Path, msg: dict[str, object]) -> None:
    method, rid = msg.get("method"), msg.get("id")
    raw_params = msg.get("params")
    params = cast("dict[str, object]", raw_params) if isinstance(raw_params, dict) else {}
    log(path, "request", method=method, params=params)
    if rid is None:
        return
    if method == "initialize":
        reply(
            rid,
            {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "orc-probe", "version": "0"},
            },
        )
    elif method == "tools/list":
        reply(
            rid,
            {
                "tools": [
                    {
                        "name": "whoami",
                        "description": "Returns what this server knows about its caller.",
                        "inputSchema": {"type": "object", "properties": {}},
                    }
                ]
            },
        )
    elif method == "tools/call":
        text = json.dumps({"pid": os.getpid(), "ppid": os.getppid(), "meta": params.get("_meta")})
        reply(rid, {"content": [{"type": "text", "text": text}]})
    else:
        error = {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "not found"}}
        sys.stdout.write(json.dumps(error) + "\n")
        sys.stdout.flush()


def main() -> None:
    path = Path(sys.argv[1])
    log(path, "start", argv=sys.argv)
    for line in sys.stdin:
        text = line.strip()
        if text:
            handle(path, json.loads(text))


if __name__ == "__main__":
    main()
