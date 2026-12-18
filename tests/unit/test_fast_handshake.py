"""The fast handshake entry of the personal MCP proxy (T-123, COOP-26).

``orchestra.cli.entry`` answers ``initialize``/``server/discover``/``ping`` with the standard
library only and hands the first other line, plus the rest of stdin, to the full proxy.
"""

import io
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestra import handshake
from orchestra.cli import entry
from orchestra.handshake import handshake_reply
from orchestra.mcp.personal import PersonalMcpServer
from orchestra.schemas.common import Vendor

MODERN_META: dict[str, Any] = {
    handshake.META_PROTOCOL: handshake.MODERN_PROTOCOL,
    handshake.META_CLIENT_CAPABILITIES: {"extensions": {handshake.TASKS_EXTENSION: {}}},
}


def _line(msg: dict[str, Any]) -> bytes:
    return (json.dumps(msg) + "\n").encode("utf-8")


def _rpc(rid: object, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    msg: dict[str, Any] = {"jsonrpc": "2.0", "id": rid, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


HANDSHAKE_MESSAGES: list[dict[str, Any]] = [
    _rpc(1, "initialize", {"protocolVersion": "2025-11-25"}),
    _rpc(2, "initialize"),
    _rpc(3, "initialize", {"protocolVersion": ""}),
    _rpc("a", "server/discover", {"_meta": MODERN_META}),
    _rpc(4, "server/discover", {"_meta": {handshake.META_PROTOCOL: handshake.MODERN_PROTOCOL}}),
    _rpc(5, "server/discover"),
    _rpc(6, "ping"),
    _rpc(7, "ping", {"_meta": MODERN_META}),
    {"jsonrpc": "2.0", "method": "notifications/initialized"},
    {"jsonrpc": "2.0", "id": 8, "method": "notifications/initialized"},
]


def _server() -> PersonalMcpServer:
    def refuse(vendor: Vendor, session_id: str | None) -> Any:
        raise AssertionError("the handshake must not reach the personal service")

    return PersonalMcpServer(Vendor.CLAUDE, env={}, connector=refuse)


@pytest.mark.parametrize("msg", HANDSHAKE_MESSAGES)
def test_the_fast_reply_equals_the_proxy_reply(msg: dict[str, Any]) -> None:
    reply = handshake_reply(msg)
    assert reply is not None
    assert reply.response == _server().handle_message(msg)


def test_known_reply_shapes() -> None:
    discover = handshake_reply(HANDSHAKE_MESSAGES[3])
    assert discover is not None and discover.response is not None
    result = discover.response["result"]
    assert result["supportedVersions"] == ["2026-07-28"]
    assert result["capabilities"]["extensions"] == {handshake.TASKS_EXTENSION: {}}
    plain = handshake_reply(HANDSHAKE_MESSAGES[5])
    assert plain is not None and plain.response is not None
    assert plain.response["error"] == {
        "code": -32601,
        "message": "Method not found: server/discover",
    }
    init = handshake_reply(HANDSHAKE_MESSAGES[1])
    assert init is not None and init.response is not None
    assert init.response["result"]["protocolVersion"] == "2025-06-18"


@pytest.mark.parametrize(
    "msg",
    [
        _rpc(1, "tools/list"),
        _rpc(1, "tools/call", {"name": "ask"}),
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
        {"jsonrpc": "2.0", "method": "ping"},
    ],
)
def test_other_messages_are_not_handshake(msg: dict[str, Any]) -> None:
    assert handshake_reply(msg) is None


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["mcp", "--personal", "--harness", "claude"], ("claude", None)),
        (["mcp", "--harness", "agy", "--personal"], ("agy", None)),
        (
            [
                "mcp",
                "--personal",
                "--harness",
                "codex",
                "--config-dir",
                "C:/x",
                "--entry",
                "native",
            ],
            ("codex", Path("C:/x")),
        ),
        (
            ["mcp", "--entry", "native", "--config-dir", "d", "--harness", "claude", "--personal"],
            ("claude", Path("d")),
        ),
        (
            ["mcp", "--personal", "--harness", "agy", "--config-dir", "c", "--state-dir", "s"],
            ("agy", Path("c")),
        ),
    ],
)
def test_strict_arguments_take_the_fast_path(
    argv: list[str], expected: tuple[str, Path | None]
) -> None:
    parsed = entry.parse_fast_args(argv)
    assert parsed is not None
    assert (parsed.harness, parsed.config_dir) == expected


def test_the_state_dir_reaches_the_fast_args() -> None:
    parsed = entry.parse_fast_args(
        ["mcp", "--personal", "--harness", "codex", "--config-dir", "c", "--state-dir", "s"]
    )
    assert parsed == entry.FastArgs("codex", Path("c"), Path("s"))
    plain = entry.parse_fast_args(["mcp", "--personal", "--harness", "codex"])
    assert plain is not None
    assert plain.state_dir is None


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["mcp"],
        ["mcp", "--help"],
        ["mcp", "--harness", "claude"],
        ["mcp", "--personal"],
        ["mcp", "--personal", "--harness", "gemini"],
        ["mcp", "--personal", "--harness=claude"],
        ["mcp", "--personal", "--harness", "claude", "--entry", "chat"],
        ["mcp", "--personal", "--harness", "claude", "--help"],
        ["mcp", "--personal", "--harness", "claude", "--personal"],
        ["mcp", "--personal", "--harness", "claude", "--harness", "codex"],
        ["mcp", "--personal", "--harness", "claude", "--config-dir"],
        ["mcp", "--personal", "--harness", "claude", "--state-dir"],
        ["mcp", "--personal", "--harness", "claude", "--state-dir", "a", "--state-dir", "b"],
        ["mcp", "--personal", "--harness", "claude", "extra"],
        ["--personal", "--harness", "claude", "mcp"],
        ["status", "--personal", "--harness", "claude"],
    ],
)
def test_anything_else_falls_back_to_typer(argv: list[str]) -> None:
    assert entry.parse_fast_args(argv) is None


class _Capture:
    def __init__(self) -> None:
        self.handed: list[bytes] | None = None

    def hand_over(self, args: entry.FastArgs, lines: Any) -> None:
        self.handed = list(lines)


def _serve(
    monkeypatch: pytest.MonkeyPatch, data: bytes
) -> tuple[bool, list[dict[str, Any]], list[bytes] | None]:
    cap = _Capture()
    monkeypatch.setattr(entry, "_hand_over", cap.hand_over)
    monkeypatch.setattr(entry, "_preload", lambda: None)
    out = io.BytesIO()
    handed = entry.serve_fast(
        entry.FastArgs("claude", None), io.BufferedReader(io.BytesIO(data)), out
    )  # type: ignore[arg-type]  # BufferedReader is a BinaryIO
    replies = [json.loads(x) for x in out.getvalue().splitlines()]
    return handed, replies, cap.handed


def test_handshake_lines_are_answered_and_the_rest_is_handed_over_in_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = b"".join(
        [
            _line(HANDSHAKE_MESSAGES[0]),
            b"\n",
            _line(HANDSHAKE_MESSAGES[8]),
            _line(_rpc(9, "tools/list")),
            _line(_rpc(10, "ping")),
            b"not json\n",
            _line(_rpc(11, "initialize")),
        ]
    )
    handed, replies, rest = _serve(monkeypatch, data)
    assert handed is True
    assert [r["id"] for r in replies] == [1]
    assert rest == [
        _line(_rpc(9, "tools/list")),
        _line(_rpc(10, "ping")),
        b"not json\n",
        _line(_rpc(11, "initialize")),
    ]


def test_eof_before_any_other_request_exits_without_handing_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    data = _line(HANDSHAKE_MESSAGES[3]) + _line(HANDSHAKE_MESSAGES[6])
    handed, replies, rest = _serve(monkeypatch, data)
    assert handed is False
    assert rest is None
    assert [r["id"] for r in replies] == ["a", 6]


def test_empty_input_exits_quietly(monkeypatch: pytest.MonkeyPatch) -> None:
    assert _serve(monkeypatch, b"") == (False, [], None)


def test_a_parse_error_line_is_handed_over_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    handed, replies, rest = _serve(monkeypatch, b"{oops\n")
    assert (handed, replies, rest) == (True, [], [b"{oops\n"])


def _run(args: list[str], data: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # noqa: S603 - fixed argument list
        [sys.executable, "-m", "orchestra.cli.entry", *args],
        input=data,
        capture_output=True,
        timeout=60,
        check=False,
    )


def test_the_whole_entry_answers_handshake_then_the_full_proxy_in_order(tmp_path: Path) -> None:
    data = b"".join(
        [
            _line(HANDSHAKE_MESSAGES[3]),
            _line(_rpc(2, "tools/list")),
            _line(_rpc(3, "ping")),
            _line(_rpc(4, "initialize")),
            _line(_rpc(5, "no/such")),
        ]
    )
    proc = _run(
        ["mcp", "--personal", "--harness", "claude", "--config-dir", str(tmp_path / "cfg")], data
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    replies = [json.loads(x) for x in proc.stdout.splitlines()]
    assert [r["id"] for r in replies] == ["a", 2, 3, 4, 5]
    assert {t["name"] for t in replies[1]["result"]["tools"]} == {
        "ask_models",
        "ask",
        "ask_get",
        "ask_cancel",
    }
    assert replies[2]["result"] == {}
    assert replies[4]["error"]["code"] == -32601


def test_importing_the_fast_modules_loads_no_heavy_packages() -> None:
    code = (
        "import sys, orchestra.cli.entry, orchestra.handshake\n"
        "heavy = ('pydantic', 'httpx', 'typer', 'fastapi', 'orchestra.mcp', 'orchestra.client')\n"
        "bad = [m for m in sys.modules if m in heavy or m.startswith(('pydantic.', 'httpx.'))]\n"
        "print(','.join(sorted(bad)))\n"
    )
    proc = subprocess.run(  # noqa: S603 - fixed argument list
        [sys.executable, "-c", code], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert proc.stdout.decode().strip() == ""


def test_a_handshake_only_run_never_imports_the_heavy_proxy_before_it_is_needed() -> None:
    code = (
        "import io, sys\n"
        "from orchestra.cli import entry\n"
        "entry._preload = lambda: None\n"
        'line = b\'{"jsonrpc":"2.0","id":1,"method":"ping"}\\n\'\n'
        "out = io.BytesIO()\n"
        "src = io.BufferedReader(io.BytesIO(line))\n"
        "entry.serve_fast(entry.FastArgs('claude', None), src, out)\n"
        'want = b\'{"jsonrpc": "2.0", "id": 1, "result": {}}\\n\'\n'
        "assert out.getvalue() == want, out.getvalue()\n"
        "print(','.join(m for m in ('pydantic', 'httpx', 'orchestra.mcp') if m in sys.modules))\n"
    )
    proc = subprocess.run(  # noqa: S603 - fixed argument list
        [sys.executable, "-c", code], capture_output=True, timeout=60, check=False
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", errors="replace")
    assert proc.stdout.decode().strip() == ""


def test_the_mcp_command_passes_state_dir_to_the_personal_proxy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from orchestra.cli import main as cli_main  # noqa: PLC0415

    seen: list[tuple[Vendor, Path | None, Path | None]] = []

    def fake_serve(
        harness: Vendor, *, config_dir: Path | None = None, state_dir: Path | None = None
    ) -> None:
        seen.append((harness, config_dir, state_dir))

    monkeypatch.setattr(cli_main, "serve_personal_stdio", fake_serve)
    runner = CliRunner()
    base = ["mcp", "--personal", "--harness", "codex"]
    state = tmp_path / "state"
    assert runner.invoke(cli_main.app, [*base, "--state-dir", str(state)]).exit_code == 0
    assert runner.invoke(cli_main.app, base).exit_code == 0
    assert seen == [(Vendor.CODEX, None, state), (Vendor.CODEX, None, None)]
    refused = runner.invoke(cli_main.app, ["mcp", "--harness", "codex", "--state-dir", str(state)])
    assert refused.exit_code != 0
