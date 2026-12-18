"""``orchestra doctor --personal``: stage by stage, no inference, no other servers' values."""

import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli.main import app
from orchestra.cli.personal_doctor import (
    DoctorDeps,
    check_handshake_output,
    install_source,
    stdio_handshake,
)
from orchestra.cli.service import ServiceDeps
from orchestra.cli.setup import SetupDeps, personal_entry_args
from orchestra.client import KernelClient, PersonalConnection, PersonalServiceNotRunningError
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import HandshakeState, PersonalDiagnosis, ServiceInfo

COMMAND = "orchestra-test"
SENTINEL = "SENTINEL-DOCTOR-5e2"
NOW = datetime(2026, 12, 1, tzinfo=UTC)
TOKEN = "d" * 32


class FakeAutostart:
    location = "FAKE\\Run"

    def read(self, name: str) -> str | None:
        return None

    def write(self, name: str, value: str) -> None:
        raise AssertionError("doctor must not write")

    def delete(self, name: str) -> None:
        raise AssertionError("doctor must not delete")


class World:
    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home"
        self.claude = tmp_path / "claude"
        self.codex = tmp_path / "codex"
        self.cfg = tmp_path / "cfg"
        self.capabilities: tuple[str, ...] | None = None
        self.handshakes: list[list[str]] = []
        self.cli_calls: list[Sequence[str]] = []

    def file(self, vendor: Vendor) -> Path:
        return {
            Vendor.CLAUDE: self.claude / ".claude.json",
            Vendor.CODEX: self.codex / "config.toml",
            Vendor.AGY: self.home / ".gemini" / "config" / "mcp_config.json",
        }[vendor]

    def register(self, vendor: Vendor, entry: dict[str, Any] | None) -> None:
        other = {"command": "npx", "args": [SENTINEL], "env": {"KEY": SENTINEL}}
        path = self.file(vendor)
        path.parent.mkdir(parents=True, exist_ok=True)
        servers: dict[str, Any] = {"other": other}
        if entry is not None:
            servers["orchestra"] = entry
        if vendor is Vendor.CODEX:
            lines = [
                '[mcp_servers.other]\ncommand = "npx"',
                f'args = ["{SENTINEL}"]',
                f'env = {{ KEY = "{SENTINEL}" }}',
            ]
            if entry is not None:
                args = ", ".join(json.dumps(a) for a in entry["args"])
                lines.append(f'[mcp_servers.orchestra]\ncommand = "{entry["command"]}"')
                lines.append(f"args = [{args}]")
            path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        else:
            path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")

    def connect(self, state: Path) -> PersonalConnection:
        if self.capabilities is None:
            raise PersonalServiceNotRunningError("没有运行", stale=True)
        http = httpx.Client(
            base_url="http://127.0.0.1:9",
            transport=httpx.MockTransport(lambda r: httpx.Response(500)),
        )
        return PersonalConnection(
            client=KernelClient(http, token=TOKEN, owns_client=True),
            registration=KernelInfo(port=9, pid=5, project=str(state), started_at=NOW),
            info=ServiceInfo(
                pid=5, state_dir=str(state), version="t", capabilities=self.capabilities
            ),
        )

    def handshake(self, argv: Sequence[str]) -> tuple[HandshakeState, str | None]:
        self.handshakes.append(list(argv))
        return "ok", None

    def run_cli(self, argv: Sequence[str], env: Any) -> Any:
        self.cli_calls.append(argv)
        raise AssertionError("doctor must not run a vendor CLI")

    def deps(self) -> DoctorDeps:
        return DoctorDeps(
            setup=SetupDeps(
                which=lambda name: f"/fake/{name}" if name in {"claude", "codex"} else None,
                run=self.run_cli,
                autostart=FakeAutostart(),
                environ={"CLAUDE_CONFIG_DIR": str(self.claude), "CODEX_HOME": str(self.codex)},
                home=self.home,
            ),
            service=ServiceDeps(connect=self.connect, autostart=FakeAutostart()),
            handshake=self.handshake,
            prefix=str(self.home / "uv" / "tools" / "orchestra"),
            command=COMMAND,
        )


def ours(vendor: Vendor) -> dict[str, Any]:
    return {"command": COMMAND, "args": personal_entry_args(vendor)}


def diagnose(world: World, *extra: str) -> tuple[int, str]:
    result = CliRunner().invoke(
        app, ["doctor", "--personal", "--config-dir", str(world.cfg), *extra], obj=world.deps()
    )
    return result.exit_code, result.output


@pytest.fixture
def world(tmp_path: Path) -> World:
    return World(tmp_path)


def test_each_stage_is_reported_separately(world: World) -> None:
    world.register(Vendor.CLAUDE, ours(Vendor.CLAUDE))
    world.register(Vendor.CODEX, {"command": "orchestra", "args": ["mcp", "--harness", "codex"]})
    code, output = diagnose(world, "--json")
    assert code == 0, output
    report = PersonalDiagnosis.model_validate_json(output)
    by = {v.vendor: v for v in report.vendors}

    claude = by[Vendor.CLAUDE]
    assert claude.discovered
    assert claude.registered == "ours"
    assert claude.handshake == "ok"
    assert not claude.dispatchable
    assert claude.reason is not None
    assert "orchestra service start" in claude.reason
    assert claude.other_servers == 1

    codex = by[Vendor.CODEX]
    assert codex.registered == "conflict"
    assert codex.handshake == "skipped"
    assert codex.reason is not None
    assert "--replace" in codex.reason

    agy = by[Vendor.AGY]
    assert not agy.discovered
    assert agy.registered == "absent"

    assert not report.service.running
    assert report.service.stale_registration
    assert report.service.autostart is False
    assert "uv tool" in report.install_source
    assert any("orchestra serve --personal" in c for c in report.start_commands)
    assert world.handshakes == [[COMMAND, *personal_entry_args(Vendor.CLAUDE)]]
    assert world.cli_calls == []


def test_no_values_of_other_servers_are_shown(world: World) -> None:
    for vendor in Vendor:
        world.register(vendor, ours(vendor))
    for extra in ((), ("--json",)):
        code, output = diagnose(world, *extra)
        assert code == 0
        assert SENTINEL not in output
        assert "npx" not in output


def test_dispatchable_needs_the_ask_capability(world: World) -> None:
    world.register(Vendor.CLAUDE, ours(Vendor.CLAUDE))
    world.capabilities = ("models", "stop")
    _code, output = diagnose(world, "--json")
    claude = PersonalDiagnosis.model_validate_json(output).vendors[0]
    assert not claude.dispatchable
    assert claude.reason is not None
    assert "尚未提供" in claude.reason

    world.capabilities = ("models", "stop", "ask")
    _code, output = diagnose(world, "--json")
    claude = PersonalDiagnosis.model_validate_json(output).vendors[0]
    assert claude.dispatchable
    assert claude.reason is None


def test_text_report(world: World) -> None:
    world.register(Vendor.CLAUDE, ours(Vendor.CLAUDE))
    world.file(Vendor.CODEX).parent.mkdir(parents=True)
    world.file(Vendor.CODEX).write_text("not = = toml", encoding="utf-8")
    code, output = diagnose(world)
    assert code == 0
    assert "== 个人入口 ==" in output
    assert "握手: 成功" in output
    assert "配置无法读取" in output
    assert "独立启动方式" in output
    assert "MCP_PROTOCOL_NEGOTIATION=auto" in output  # renegotiation hint (COOP-26)


def test_handshake_output_checks() -> None:
    tools = [{"name": n} for n in ("ask_models", "ask", "ask_get", "ask_cancel")]
    good = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": tools}})
    assert check_handshake_output("noise\n" + good) == ("ok", None)
    partial = json.dumps({"jsonrpc": "2.0", "id": 2, "result": {"tools": tools[:1]}})
    state, detail = check_handshake_output(partial)
    assert state == "failed"
    assert detail is not None
    assert "ask_get" in detail
    assert check_handshake_output("[]\n")[0] == "failed"


def test_install_source_words(tmp_path: Path) -> None:
    venv = tmp_path / "venv"
    venv.mkdir()
    (venv / "pyvenv.cfg").write_text("", encoding="utf-8")
    assert install_source("orchestra", str(venv)).startswith("虚拟环境")
    assert install_source("orchestra", str(tmp_path)).startswith("Python")


def test_a_real_handshake_with_the_personal_proxy() -> None:
    argv = [
        sys.executable,
        "-c",
        "from orchestra.cli.main import app; app()",
        "mcp",
        "--personal",
        "--harness",
        "codex",
    ]
    assert stdio_handshake(argv) == ("ok", None)
    state, detail = stdio_handshake([str(Path("does-not-exist.exe").resolve())])
    assert state == "failed"
    assert detail is not None
