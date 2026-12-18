"""``orchestra setup``: user-level personal entry in three vendors, with fake CLIs (T-092).

Every vendor folder is under ``tmp_path``; the vendor CLIs are a fake that edits those files the
way the real ``mcp add`` / ``mcp remove`` do. Other servers carry sentinel values that must
never appear in any output.
"""

import json
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import pytest
from typer.testing import CliRunner

from orchestra.autostart import AUTOSTART_NAME
from orchestra.cli.main import app
from orchestra.cli.setup import (
    CliResult,
    SetupDeps,
    SetupOptions,
    personal_skill_text,
    read_servers,
    vendor_target,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import SetupRecord, SetupReport

COMMAND = "orchestra-test"
SENTINELS = ("SENTINEL-ARG-9f1", "SENTINEL-ENV-77c", "SENTINEL-URL-31d")
NOW = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)


def _toml_value(value: object) -> str:
    if isinstance(value, str):
        return json.dumps(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(_toml_value(v) for v in cast("list[object]", value)) + "]"
    if isinstance(value, dict):
        items = cast("dict[str, object]", value).items()
        return "{ " + ", ".join(f"{json.dumps(k)} = {_toml_value(v)}" for k, v in items) + " }"
    return str(value)


def dump_toml(data: Mapping[str, Any]) -> str:
    """Enough TOML for a Codex config: top-level values and ``[mcp_servers.<name>]`` tables."""
    lines = [f"{k} = {_toml_value(v)}" for k, v in data.items() if k != "mcp_servers"]
    for name, server in cast("dict[str, dict[str, Any]]", data.get("mcp_servers", {})).items():
        lines.append(f"\n[mcp_servers.{json.dumps(name)}]")
        lines.extend(f"{k} = {_toml_value(v)}" for k, v in server.items())
    return "\n".join(lines) + "\n"


@dataclass
class Dirs:
    claude: Path
    codex: Path
    agy: Path
    cfg: Path

    def file(self, vendor: Vendor) -> Path:
        return {
            Vendor.CLAUDE: self.claude / ".claude.json",
            Vendor.CODEX: self.codex / "config.toml",
            Vendor.AGY: self.agy / "config" / "mcp_config.json",
        }[vendor]

    def args(self) -> list[str]:
        return [
            "--claude-config-dir",
            str(self.claude),
            "--codex-home",
            str(self.codex),
            "--agy-dir",
            str(self.agy),
            "--config-dir",
            str(self.cfg),
            "--command",
            COMMAND,
        ]


def read_config(dirs: Dirs, vendor: Vendor) -> dict[str, Any]:
    path = dirs.file(vendor)
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    return tomllib.loads(text) if vendor is Vendor.CODEX else json.loads(text)


def write_config(dirs: Dirs, vendor: Vendor, data: Mapping[str, Any]) -> None:
    path = dirs.file(vendor)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = dump_toml(data) if vendor is Vendor.CODEX else json.dumps(data, indent=2)
    path.write_text(text, encoding="utf-8")


def servers_of(dirs: Dirs, vendor: Vendor) -> dict[str, dict[str, Any]]:
    key = "mcp_servers" if vendor is Vendor.CODEX else "mcpServers"
    return read_config(dirs, vendor).get(key, {})


def set_servers(dirs: Dirs, vendor: Vendor, servers: Mapping[str, Any]) -> None:
    data = read_config(dirs, vendor)
    data["mcp_servers" if vendor is Vendor.CODEX else "mcpServers"] = dict(servers)
    write_config(dirs, vendor, data)


@dataclass
class FakeClis:
    """``claude``, ``codex`` and ``agy`` as far as ``mcp add`` / ``mcp remove`` go."""

    dirs: Dirs
    calls: list[tuple[str, ...]] = field(default_factory=list[tuple[str, ...]])
    envs: list[dict[str, str]] = field(default_factory=list[dict[str, str]])
    fail: bool = False

    def __call__(self, argv: Sequence[str], env: Mapping[str, str]) -> CliResult:
        self.calls.append(tuple(argv))
        self.envs.append(dict(env))
        if self.fail:
            return CliResult(1, "", "boom")
        name = Path(argv[0]).name
        rest = list(argv[1:])
        if name == "agy" and rest[:1] == ["--gemini_dir"]:
            assert Path(rest[1]) == self.dirs.agy
            rest = rest[2:]
        vendor = Vendor(name)
        if vendor is Vendor.CLAUDE:
            assert env["CLAUDE_CONFIG_DIR"] == str(self.dirs.claude)
        if vendor is Vendor.CODEX:
            assert env["CODEX_HOME"] == str(self.dirs.codex)
        assert rest[0] == "mcp"
        verb = rest[1]
        rest = rest[2:]
        if vendor is Vendor.CLAUDE:
            assert rest[:2] == ["--scope", "user"]
            rest = rest[2:]
        server = rest[0]
        servers = servers_of(self.dirs, vendor)
        if verb == "remove":
            if server not in servers:
                return CliResult(1, "", f"No MCP server named {server}")
            del servers[server]
        else:
            assert rest[1] == "--"
            if vendor is Vendor.CLAUDE and server in servers:
                return CliResult(1, "", f"MCP server {server} already exists")
            entry: dict[str, Any] = {"command": rest[2], "args": rest[3:]}
            if vendor is Vendor.CLAUDE:
                entry = {"type": "stdio", **entry, "env": {}}
            servers[server] = entry
        set_servers(self.dirs, vendor, servers)
        return CliResult(0, "ok", "")


class FakeAutostart:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    @property
    def location(self) -> str:
        return "FAKE\\Run"

    def read(self, name: str) -> str | None:
        return self.values.get(name)

    def write(self, name: str, value: str) -> None:
        self.values[name] = value

    def delete(self, name: str) -> None:
        self.values.pop(name, None)


@pytest.fixture
def dirs(tmp_path: Path) -> Dirs:
    found = Dirs(tmp_path / "claude", tmp_path / "codex", tmp_path / "gemini", tmp_path / "cfg")
    others = {
        "secret-server": {
            "command": "npx",
            "args": ["--token", SENTINELS[0]],
            "env": {"API_KEY": SENTINELS[1]},
        },
        "web": {"url": f"https://example.invalid/{SENTINELS[2]}"},
    }
    for vendor in Vendor:
        if vendor is Vendor.CODEX:
            write_config(found, vendor, {"model": "gpt", "mcp_servers": others})
        elif vendor is Vendor.CLAUDE:
            write_config(found, vendor, {"numStartups": 3, "mcpServers": others})
        else:
            write_config(found, vendor, {"mcpServers": others})
    return found


@pytest.fixture
def autostart() -> FakeAutostart:
    return FakeAutostart()


@pytest.fixture
def clis(dirs: Dirs) -> FakeClis:
    return FakeClis(dirs)


@pytest.fixture
def deps(clis: FakeClis, autostart: FakeAutostart, tmp_path: Path) -> SetupDeps:
    python = tmp_path / "py" / "python.exe"
    python.parent.mkdir()
    python.write_text("", encoding="utf-8")
    (tmp_path / "py" / "pythonw.exe").write_text("", encoding="utf-8")
    return SetupDeps(
        which=lambda name: f"/fake/bin/{name}" if name in {"claude", "codex", "agy"} else None,
        run=clis,
        autostart=autostart,
        now=lambda: NOW,
        environ={},
        home=tmp_path / "home",
        executable=str(python),
    )


def setup(deps: SetupDeps, dirs: Dirs, *args: str) -> tuple[int, str]:
    result = CliRunner().invoke(app, ["setup", *dirs.args(), *args], obj=deps)
    return result.exit_code, result.output


def report_of(deps: SetupDeps, dirs: Dirs, *args: str) -> SetupReport:
    code, output = setup(deps, dirs, "--json", *args)
    assert code in {0, 1}, output
    return SetupReport.model_validate_json(output)


def assert_no_sentinel(text: str) -> None:
    for sentinel in SENTINELS:
        assert sentinel not in text


def personal(vendor: Vendor) -> dict[str, Any]:
    return {"command": COMMAND, "args": ["mcp", "--personal", "--harness", vendor.value]}


def ours(dirs: Dirs, vendor: Vendor) -> bool:
    entry = servers_of(dirs, vendor).get("orchestra")
    return entry is not None and {k: entry[k] for k in ("command", "args")} == personal(vendor)


def snapshot(dirs: Dirs) -> dict[Vendor, bytes]:
    return {v: dirs.file(v).read_bytes() for v in Vendor}


def test_preview_changes_nothing_and_shows_only_names(
    deps: SetupDeps, dirs: Dirs, clis: FakeClis
) -> None:
    before = snapshot(dirs)
    code, output = setup(deps, dirs)
    assert code == 0
    assert "secret-server" in output
    assert "web" in output
    assert_no_sentinel(output)
    report = report_of(deps, dirs)
    assert report.mode == "preview"
    assert [v.action for v in report.vendors] == ["add", "add", "add"]
    assert all(v.other_servers == ("secret-server", "web") for v in report.vendors)
    assert_no_sentinel(report.model_dump_json())
    assert snapshot(dirs) == before
    assert clis.calls == []
    assert not (dirs.cfg / "setup.json").exists()


@pytest.mark.parametrize("vendor", list(Vendor))
def test_full_cycle_for_one_vendor(
    deps: SetupDeps, dirs: Dirs, clis: FakeClis, vendor: Vendor
) -> None:
    others_before = {k: v for k, v in servers_of(dirs, vendor).items() if k != "orchestra"}
    only = ("--vendor", vendor.value)
    original = dirs.file(vendor).read_bytes()

    # install
    code, output = setup(deps, dirs, "--apply", *only)
    assert code == 0, output
    assert_no_sentinel(output)
    assert ours(dirs, vendor)
    assert len(clis.calls) == 1
    record = SetupRecord.model_validate_json((dirs.cfg / "setup.json").read_text("utf-8"))
    assert record.entries[vendor].command == COMMAND
    backups = list((dirs.cfg / "setup-backups").iterdir())
    assert len(backups) == 1
    assert backups[0].read_bytes() == original

    # reinstall: nothing to do
    clis.calls.clear()
    again = report_of(deps, dirs, "--apply", *only)
    assert again.vendors[0].action == "keep"
    assert clis.calls == []

    # someone else's orchestra entry: a conflict, refused without --replace
    foreign = {"command": "orchestra", "args": ["mcp", "--harness", vendor.value]}
    set_servers(dirs, vendor, {**servers_of(dirs, vendor), "orchestra": foreign})
    preview = report_of(deps, dirs, *only)
    assert preview.vendors[0].entry == "conflict"
    assert preview.vendors[0].entry_args == ("mcp", "--harness", vendor.value)
    before = dirs.file(vendor).read_bytes()
    code, output = setup(deps, dirs, "--apply", *only)
    assert code == 1
    assert "--replace" in output
    assert dirs.file(vendor).read_bytes() == before
    assert clis.calls == []

    # --replace backs the file up first
    code, output = setup(deps, dirs, "--apply", "--replace", *only)
    assert code == 0, output
    assert ours(dirs, vendor)
    backups = sorted((dirs.cfg / "setup-backups").iterdir())
    assert len(backups) == 2
    replaced = [b for b in backups if b.read_bytes() != original]
    assert len(replaced) == 1
    assert "--personal" not in replaced[0].read_text(encoding="utf-8")

    # uninstall removes only ours
    code, output = setup(deps, dirs, "--uninstall", "--apply", *only)
    assert code == 0, output
    assert "orchestra" not in servers_of(dirs, vendor)
    assert servers_of(dirs, vendor) == others_before
    record = SetupRecord.model_validate_json((dirs.cfg / "setup.json").read_text("utf-8"))
    assert vendor not in record.entries

    # recheck
    after = report_of(deps, dirs, *only)
    assert after.vendors[0].entry == "absent"
    assert after.vendors[0].action == "add"


def test_codex_keeps_its_other_settings(deps: SetupDeps, dirs: Dirs) -> None:
    setup(deps, dirs, "--apply", "--vendor", "codex")
    assert read_config(dirs, Vendor.CODEX)["model"] == "gpt"
    setup(deps, dirs, "--apply", "--vendor", "claude")
    assert read_config(dirs, Vendor.CLAUDE)["numStartups"] == 3


def test_uninstall_leaves_an_entry_setup_did_not_write(
    deps: SetupDeps, dirs: Dirs, clis: FakeClis
) -> None:
    foreign = {"command": "orchestra", "args": ["mcp", "--harness", "agy"]}
    set_servers(dirs, Vendor.AGY, {**servers_of(dirs, Vendor.AGY), "orchestra": foreign})
    report = report_of(deps, dirs, "--uninstall", "--apply", "--vendor", "agy")
    assert report.vendors[0].action == "keep"
    assert servers_of(dirs, Vendor.AGY)["orchestra"] == foreign
    assert clis.calls == []


def test_a_missing_cli_blocks_only_that_vendor(deps: SetupDeps, dirs: Dirs) -> None:
    deps.which = lambda name: f"/fake/bin/{name}" if name == "codex" else None
    report = report_of(deps, dirs, "--apply", "--vendor", "codex", "--vendor", "claude")
    actions = {v.vendor: v.action for v in report.vendors}
    assert actions[Vendor.CODEX] == "add"
    assert actions[Vendor.CLAUDE] == "blocked"
    assert not report.ok
    assert ours(dirs, Vendor.CODEX)


def test_a_failing_cli_is_reported(deps: SetupDeps, dirs: Dirs, clis: FakeClis) -> None:
    clis.fail = True
    code, output = setup(deps, dirs, "--apply", "--vendor", "codex")
    assert code == 1
    assert "boom" in output
    assert not ours(dirs, Vendor.CODEX)


def test_an_unreadable_config_is_not_touched(deps: SetupDeps, dirs: Dirs, clis: FakeClis) -> None:
    dirs.file(Vendor.CLAUDE).write_text("{broken", encoding="utf-8")
    report = report_of(deps, dirs, "--apply", "--vendor", "claude")
    assert report.vendors[0].entry == "unreadable"
    assert report.vendors[0].action == "blocked"
    assert clis.calls == []
    assert dirs.file(Vendor.CLAUDE).read_text(encoding="utf-8") == "{broken"


def test_a_missing_config_file_is_created_by_the_cli(deps: SetupDeps, dirs: Dirs) -> None:
    dirs.file(Vendor.AGY).unlink()
    report = report_of(deps, dirs, "--apply", "--vendor", "agy")
    assert report.vendors[0].action == "add"
    assert report.vendors[0].backup is None
    assert ours(dirs, Vendor.AGY)


def test_skill_install_and_uninstall(deps: SetupDeps, dirs: Dirs) -> None:
    report = report_of(deps, dirs, "--apply", "--skill")
    skills = {v.vendor: v for v in report.vendors}
    claude_skill = dirs.claude / "skills" / "orchestra" / "SKILL.md"
    codex_skill = dirs.codex / "skills" / "orchestra" / "SKILL.md"
    assert claude_skill.read_text(encoding="utf-8") == personal_skill_text()
    assert codex_skill.is_file()
    assert skills[Vendor.AGY].skill_action == "skipped"
    text = personal_skill_text().lower()
    assert "card" not in text
    assert "button" not in text
    assert "wait_seconds=0" in text

    again = report_of(deps, dirs, "--apply", "--skill")
    assert {v.skill_action for v in again.vendors} == {"keep", "skipped"}

    report_of(deps, dirs, "--uninstall", "--apply")
    assert not claude_skill.exists()
    assert not claude_skill.parent.exists()
    assert not codex_skill.exists()


def test_a_foreign_skill_is_a_conflict(deps: SetupDeps, dirs: Dirs) -> None:
    mine = dirs.claude / "skills" / "orchestra" / "SKILL.md"
    mine.parent.mkdir(parents=True)
    mine.write_text("my own skill", encoding="utf-8")
    report = report_of(deps, dirs, "--apply", "--skill", "--vendor", "claude")
    assert report.vendors[0].skill == "conflict"
    assert report.vendors[0].skill_action == "blocked"
    assert mine.read_text(encoding="utf-8") == "my own skill"
    report_of(deps, dirs, "--uninstall", "--apply", "--vendor", "claude")
    assert mine.read_text(encoding="utf-8") == "my own skill"


def test_autostart_install_and_uninstall(
    deps: SetupDeps, dirs: Dirs, autostart: FakeAutostart
) -> None:
    preview = report_of(deps, dirs, "--autostart")
    assert preview.autostart is not None
    assert preview.autostart.action == "add"
    assert autostart.values == {}

    report = report_of(deps, dirs, "--apply", "--autostart")
    value = autostart.values[AUTOSTART_NAME]
    assert "pythonw.exe" in value
    assert "service run" in value
    assert str(dirs.cfg) in value
    assert report.autostart is not None
    assert report.autostart.action == "add"

    again = report_of(deps, dirs, "--apply", "--autostart")
    assert again.autostart is not None
    assert again.autostart.action == "keep"

    report_of(deps, dirs, "--uninstall", "--apply")
    assert autostart.values == {}
    record = SetupRecord.model_validate_json((dirs.cfg / "setup.json").read_text("utf-8"))
    assert record.autostart is None
    assert record.entries == {}


def test_autostart_leaves_a_foreign_value(
    deps: SetupDeps, dirs: Dirs, autostart: FakeAutostart
) -> None:
    autostart.values[AUTOSTART_NAME] = "something else"
    report = report_of(deps, dirs, "--apply", "--autostart", "--vendor", "codex")
    assert report.autostart is not None
    assert report.autostart.action == "blocked"
    assert autostart.values[AUTOSTART_NAME] == "something else"


def test_autostart_without_pythonw_is_refused(
    deps: SetupDeps, dirs: Dirs, autostart: FakeAutostart, tmp_path: Path
) -> None:
    (tmp_path / "py" / "pythonw.exe").unlink()
    report = report_of(deps, dirs, "--apply", "--autostart", "--vendor", "codex")
    assert report.autostart is not None
    assert report.autostart.action == "blocked"
    assert autostart.values == {}


def test_vendor_dirs_from_the_environment(deps: SetupDeps, dirs: Dirs, tmp_path: Path) -> None:
    deps.environ = {"CLAUDE_CONFIG_DIR": str(dirs.claude), "CODEX_HOME": str(dirs.codex)}
    result = CliRunner().invoke(
        app,
        ["setup", "--json", "--config-dir", str(dirs.cfg), "--command", COMMAND],
        obj=deps,
    )
    report = SetupReport.model_validate_json(result.output)
    files = {v.vendor: Path(v.config_file) for v in report.vendors}
    assert files[Vendor.CLAUDE] == dirs.file(Vendor.CLAUDE)
    assert files[Vendor.CODEX] == dirs.file(Vendor.CODEX)
    assert files[Vendor.AGY] == tmp_path / "home" / ".gemini" / "config" / "mcp_config.json"


def test_uninstall_keeps_manual_entry_without_install_record_and_reinstall_does_not_adopt(
    deps: SetupDeps, dirs: Dirs
) -> None:
    manual = {"command": COMMAND, "args": ["mcp", "--personal", "--harness", "codex"]}
    write_config(
        dirs,
        Vendor.CODEX,
        {"mcp_servers": {"orchestra": manual, "other": {"command": "gh"}}},
    )
    preview = report_of(deps, dirs, "--uninstall", "--vendor", "codex")
    assert preview.vendors[0].action == "keep"
    assert preview.vendors[0].detail is not None

    # Repeated install keeps it without adopting ownership into setup.json.
    install_again = report_of(deps, dirs, "--apply", "--vendor", "codex")
    assert install_again.vendors[0].action == "keep"
    record = SetupRecord.model_validate_json((dirs.cfg / "setup.json").read_text("utf-8"))
    assert record.entries == {}

    applied = report_of(deps, dirs, "--uninstall", "--apply", "--vendor", "codex")
    assert applied.vendors[0].action == "keep"
    deps.environ = {"CODEX_HOME": str(dirs.codex)}
    servers = read_servers(
        vendor_target(
            Vendor.CODEX,
            SetupOptions(config_dir=dirs.cfg, command=COMMAND, vendors=(Vendor.CODEX,)),
            deps,
        )
    )
    assert "orchestra" in servers
    assert "other" in servers


@pytest.mark.parametrize(
    "extra_fields",
    [
        {"enabled": False},
        {"cwd": "C:/custom/dir"},
        {"startup_timeout_sec": 30},
    ],
)
def test_uninstall_keeps_installed_entry_when_user_added_fields(
    deps: SetupDeps, dirs: Dirs, extra_fields: dict[str, Any]
) -> None:
    report_of(deps, dirs, "--apply", "--vendor", "codex")
    deps.environ = {"CODEX_HOME": str(dirs.codex)}
    target = vendor_target(
        Vendor.CODEX,
        SetupOptions(config_dir=dirs.cfg, command=COMMAND, vendors=(Vendor.CODEX,)),
        deps,
    )
    servers = read_servers(target)
    modified = {**servers["orchestra"], **extra_fields}
    write_config(
        dirs,
        Vendor.CODEX,
        {"mcp_servers": {"orchestra": modified, "github": {"command": "gh"}}},
    )
    uninstall = report_of(deps, dirs, "--uninstall", "--apply", "--vendor", "codex")
    assert uninstall.vendors[0].action == "keep"
    after = read_servers(target)
    assert after["orchestra"] == modified
    assert after["github"] == {"command": "gh"}


def test_uninstall_keeps_entry_when_config_path_changed(
    deps: SetupDeps, dirs: Dirs, tmp_path: Path
) -> None:
    deps.environ = {"CODEX_HOME": str(dirs.codex)}
    CliRunner().invoke(
        app,
        [
            "setup",
            "--json",
            "--config-dir",
            str(dirs.cfg),
            "--command",
            COMMAND,
            "--apply",
            "--vendor",
            "codex",
        ],
        obj=deps,
    )
    moved = tmp_path / "moved-codex"
    moved.mkdir()
    entry = {"command": COMMAND, "args": ["mcp", "--personal", "--harness", "codex"]}
    text = f'[mcp_servers.orchestra]\ncommand = "{COMMAND}"\nargs = {json.dumps(entry["args"])}\n'
    (moved / "config.toml").write_text(text, encoding="utf-8")
    deps.environ = {"CODEX_HOME": str(moved)}

    result = CliRunner().invoke(
        app,
        [
            "setup",
            "--json",
            "--config-dir",
            str(dirs.cfg),
            "--command",
            COMMAND,
            "--uninstall",
            "--apply",
            "--vendor",
            "codex",
        ],
        obj=deps,
    )
    uninstall = SetupReport.model_validate_json(result.output)
    assert uninstall.vendors[0].action == "keep"
    assert "orchestra" in read_servers(
        vendor_target(
            Vendor.CODEX,
            SetupOptions(config_dir=dirs.cfg, command=COMMAND, vendors=(Vendor.CODEX,)),
            deps,
        )
    )
