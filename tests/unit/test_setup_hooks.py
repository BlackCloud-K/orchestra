"""``orchestra setup --notify-hooks``: Codex and agy result hooks, plus their doctor state (T-122).

Everything lives under ``tmp_path``. The MCP entries are pre-registered, so setup has nothing to
run through a vendor CLI and the hooks are the only thing that changes.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from orchestra.cli.main import app
from orchestra.cli.personal_doctor import DoctorDeps, run_personal_doctor
from orchestra.cli.service import ServiceDeps
from orchestra.cli.setup import SetupDeps, SetupOptions, run_setup
from orchestra.cli.setup_hooks import hook_command
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    HookSetup,
    PersonalDiagnosis,
    SetupRecord,
    SetupReport,
    VendorDiagnosis,
)

COMMAND = "orchestra-test"
NOW = datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
USER_CODEX_HOOK = {"hooks": [{"type": "command", "command": "my-linter --fast", "timeout": 5}]}
USER_AGY_HOOK = {"type": "command", "command": "my-agy-hook", "timeout": 3}


class NoAutostart:
    location = "FAKE\\Run"

    def read(self, name: str) -> str | None:
        return None

    def write(self, name: str, value: str) -> None:
        raise AssertionError("hooks must not touch the login autostart")

    def delete(self, name: str) -> None:
        raise AssertionError("hooks must not touch the login autostart")


@dataclass
class World:
    tmp: Path
    deps: SetupDeps
    codex: Path
    agy: Path
    cfg: Path

    @property
    def codex_hooks(self) -> Path:
        return self.codex / "hooks.json"

    @property
    def agy_hooks(self) -> Path:
        return self.agy / "config" / "hooks.json"

    @property
    def record_file(self) -> Path:
        return self.cfg / "setup.json"

    def command(self, vendor: Vendor, event: str) -> str:
        return hook_command(self.deps.executable, vendor, event)

    def options(self, **kw: Any) -> SetupOptions:
        base: dict[str, Any] = {
            "config_dir": self.cfg,
            "command": COMMAND,
            "vendors": (Vendor.CODEX, Vendor.AGY),
            "codex_home": self.codex,
            "agy_dir": self.agy,
        }
        return SetupOptions(**{**base, **kw})

    def run(self, **kw: Any) -> SetupReport:
        return run_setup(self.options(**kw), self.deps)

    def hooks(self, report: SetupReport, vendor: Vendor) -> HookSetup:
        view = next(v for v in report.vendors if v.vendor is vendor).hooks
        assert view is not None
        return view

    def record(self) -> SetupRecord:
        return SetupRecord.model_validate_json(self.record_file.read_text("utf-8"))

    def backups(self) -> list[Path]:
        folder = self.cfg / "setup-backups"
        return sorted(folder.iterdir()) if folder.is_dir() else []

    def snapshot(self) -> dict[str, bytes]:
        return {
            str(p.relative_to(self.tmp)): p.read_bytes()
            for p in sorted(self.tmp.rglob("*"))
            if p.is_file() and p.parent.name != "py"
        }


def _personal(vendor: Vendor) -> dict[str, Any]:
    return {"command": COMMAND, "args": ["mcp", "--personal", "--harness", vendor.value]}


@pytest.fixture
def world(tmp_path: Path) -> World:
    python = tmp_path / "py" / "python.exe"
    python.parent.mkdir()
    python.write_text("", encoding="utf-8")
    codex = tmp_path / "codex"
    agy = tmp_path / "gemini"
    (codex).mkdir()
    (agy / "config").mkdir(parents=True)
    # Already registered, so the MCP part of setup is a no-op ("keep").
    (codex / "config.toml").write_text(
        'model = "gpt"\n\n[mcp_servers.orchestra]\ncommand = "orchestra-test"\n'
        'args = ["mcp", "--personal", "--harness", "codex"]\n',
        encoding="utf-8",
    )
    (agy / "config" / "mcp_config.json").write_text(
        json.dumps({"mcpServers": {"orchestra": _personal(Vendor.AGY)}}), encoding="utf-8"
    )
    deps = SetupDeps(
        which=lambda name: f"/fake/bin/{name}" if name in {"claude", "codex", "agy"} else None,
        run=lambda argv, env: pytest.fail(f"no vendor CLI may run: {argv}"),
        autostart=NoAutostart(),
        now=lambda: NOW,
        environ={},
        home=tmp_path / "home",
        executable=str(python),
    )
    return World(tmp_path, deps, codex, agy, tmp_path / "cfg")


def load(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text("utf-8"))


def codex_expected(world: World) -> dict[str, Any]:
    def entry(event: str) -> dict[str, Any]:
        return {"type": "command", "command": world.command(Vendor.CODEX, event), "timeout": 20}

    return {
        "hooks": {
            "UserPromptSubmit": [{"hooks": [entry("UserPromptSubmit")]}],
            "PostToolUse": [{"matcher": ".*", "hooks": [entry("PostToolUse")]}],
            "Stop": [{"hooks": [entry("Stop")]}],
        }
    }


def agy_expected(world: World) -> dict[str, Any]:
    def entry(event: str) -> dict[str, Any]:
        return {"type": "command", "command": world.command(Vendor.AGY, event), "timeout": 10}

    return {
        "orchestra-notify": {"PreInvocation": [entry("PreInvocation")], "Stop": [entry("Stop")]}
    }


# ---------------------------------------------------------------------------- preview


def test_preview_writes_nothing_and_says_what_it_costs(world: World) -> None:
    before = world.snapshot()
    report = world.run(notify_hooks=True)
    assert world.snapshot() == before
    assert not world.record_file.exists()
    assert report.mode == "preview"

    codex = world.hooks(report, Vendor.CODEX)
    assert codex.action == "add"
    assert codex.file == str(world.codex_hooks)
    assert [e.event for e in codex.events] == ["UserPromptSubmit", "PostToolUse", "Stop"]
    assert all(e.action == "add" for e in codex.events)
    assert codex.command_template is not None
    assert "-m orchestra.hooknotify --harness codex --event" in codex.command_template
    assert any("/hooks" in n for n in codex.notes)
    assert any("0.2 秒" in n and "Stop" in n and "额度" in n for n in codex.notes)

    agy = world.hooks(report, Vendor.AGY)
    assert agy.action == "add"
    assert agy.file == str(world.agy_hooks)
    assert any("尚未实测" in n for n in agy.notes)


def test_without_the_flag_setup_is_unchanged(world: World) -> None:
    report = world.run(apply=True)
    assert all(v.hooks is None for v in report.vendors)
    assert not world.codex_hooks.exists()
    assert not world.agy_hooks.exists()
    assert world.record().hooks == {}


def test_cli_text_and_json(world: World) -> None:
    args = [
        "setup",
        "--notify-hooks",
        "--codex-home",
        str(world.codex),
        "--agy-dir",
        str(world.agy),
        "--config-dir",
        str(world.cfg),
        "--command",
        COMMAND,
        "--vendor",
        "codex",
        "--vendor",
        "agy",
    ]
    result = CliRunner().invoke(app, args, obj=world.deps)
    assert result.exit_code == 0, result.output
    assert "结果通知钩子" in result.output
    assert "/hooks" in result.output
    assert "尚未实测" in result.output
    as_json = CliRunner().invoke(app, [*args, "--json"], obj=world.deps)
    report = SetupReport.model_validate_json(as_json.output)
    assert world.hooks(report, Vendor.CODEX).action == "add"
    assert not world.codex_hooks.exists()


# ---------------------------------------------------------------------------- install


def test_install_creates_missing_files_with_the_exact_entries(world: World) -> None:
    config_toml = (world.codex / "config.toml").read_bytes()
    report = world.run(notify_hooks=True, apply=True)
    assert report.ok
    assert load(world.codex_hooks) == codex_expected(world)
    assert load(world.agy_hooks) == agy_expected(world)
    # No trust record: Codex's own configuration is not touched.
    assert (world.codex / "config.toml").read_bytes() == config_toml
    assert world.codex_hooks.read_bytes().endswith(b"}\n")
    assert b"\r" not in world.codex_hooks.read_bytes()

    record = world.record()
    assert set(record.hooks) == {Vendor.CODEX, Vendor.AGY}
    assert record.hooks[Vendor.CODEX].file == str(world.codex_hooks)
    stop = next(e for e in record.hooks[Vendor.CODEX].events if e.event == "Stop")
    assert stop.command == world.command(Vendor.CODEX, "Stop")
    assert stop.timeout == 20
    post = next(e for e in record.hooks[Vendor.CODEX].events if e.event == "PostToolUse")
    assert post.matcher == ".*"
    assert world.command(Vendor.CODEX, "Stop").endswith(
        "-m orchestra.hooknotify --harness codex --event Stop"
    )


def test_install_treats_an_empty_file_like_a_missing_one(world: World) -> None:
    world.codex_hooks.write_text("  \n", encoding="utf-8")
    report = world.run(notify_hooks=True, apply=True, vendors=(Vendor.CODEX,))
    assert report.ok
    assert load(world.codex_hooks) == codex_expected(world)


def test_install_keeps_the_users_hooks_and_backs_the_file_up(world: World) -> None:
    codex_before: dict[str, Any] = {
        "theme": "dark",
        "hooks": {
            "Stop": [USER_CODEX_HOOK],
            "PreToolUse": [{"matcher": "shell", "hooks": [USER_CODEX_HOOK["hooks"][0]]}],
        },
    }
    agy_before = {
        "my-group": {"Stop": [USER_AGY_HOOK]},
        "orchestra-notify": {"Stop": [USER_AGY_HOOK]},
    }
    world.codex_hooks.write_text(json.dumps(codex_before, indent=4), encoding="utf-8")
    world.agy_hooks.write_text(json.dumps(agy_before), encoding="utf-8")
    codex_bytes = world.codex_hooks.read_bytes()
    agy_bytes = world.agy_hooks.read_bytes()

    assert world.run(notify_hooks=True, apply=True).ok

    codex = load(world.codex_hooks)
    assert codex["theme"] == "dark"
    assert codex["hooks"]["PreToolUse"] == codex_before["hooks"]["PreToolUse"]
    stop = codex["hooks"]["Stop"]
    assert stop[0] == USER_CODEX_HOOK
    assert stop[1] == codex_expected(world)["hooks"]["Stop"][0]
    assert len(stop) == 2

    agy = load(world.agy_hooks)
    assert agy["my-group"] == agy_before["my-group"]
    assert agy["orchestra-notify"]["Stop"][0] == USER_AGY_HOOK
    assert agy["orchestra-notify"]["Stop"][1] == agy_expected(world)["orchestra-notify"]["Stop"][0]

    backups = {p.name.split("-", 1)[-1]: p for p in world.backups()}
    assert backups["codex-hooks.json"].read_bytes() == codex_bytes
    assert backups["agy-hooks.json"].read_bytes() == agy_bytes


def test_install_twice_changes_nothing(world: World) -> None:
    assert world.run(notify_hooks=True, apply=True).ok
    files = (world.codex_hooks.read_bytes(), world.agy_hooks.read_bytes())
    record = world.record_file.read_bytes()
    backups = world.backups()

    again = world.run(notify_hooks=True, apply=True)
    assert again.ok
    for vendor in (Vendor.CODEX, Vendor.AGY):
        view = world.hooks(again, vendor)
        assert view.action == "keep"
        assert view.state == "installed"
        assert all(e.action == "keep" for e in view.events)
    assert (world.codex_hooks.read_bytes(), world.agy_hooks.read_bytes()) == files
    assert world.record_file.read_bytes() == record
    assert world.backups() == backups


def test_an_identical_entry_already_there_is_not_added_again(world: World) -> None:
    stop = codex_expected(world)["hooks"]["Stop"]
    world.codex_hooks.write_text(json.dumps({"hooks": {"Stop": stop}}), encoding="utf-8")
    report = world.run(notify_hooks=True, apply=True, vendors=(Vendor.CODEX,))
    hooks = world.hooks(report, Vendor.CODEX)
    assert {e.event: e.action for e in hooks.events} == {
        "UserPromptSubmit": "add",
        "PostToolUse": "add",
        "Stop": "keep",
    }
    assert load(world.codex_hooks)["hooks"]["Stop"] == stop
    # The user's own identical entry is not ours to remove.
    assert {e.event for e in world.record().hooks[Vendor.CODEX].events} == {
        "UserPromptSubmit",
        "PostToolUse",
    }


@pytest.mark.parametrize(
    "text",
    [
        "{not json",
        "[1, 2]",
        '{"hooks": []}',
        '{"hooks": {"Stop": {}}}',
        '{"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "user1"}]}],'
        ' "Stop": [{"hooks": [{"type": "command", "command": "user2"}]}]}}',
        '{"hooks": {}, "hooks": {}}',
    ],
    ids=[
        "syntax",
        "not-object",
        "hooks-not-object",
        "event-not-list",
        "duplicate-event",  # M2 integration review, item 6: one would be lost silently
        "duplicate-group",
    ],
)
def test_an_unusable_file_is_never_rewritten(world: World, text: str) -> None:
    world.codex_hooks.write_text(text, encoding="utf-8")
    before = world.codex_hooks.read_bytes()
    report = world.run(notify_hooks=True, apply=True, vendors=(Vendor.CODEX,))
    assert not report.ok
    view = world.hooks(report, Vendor.CODEX)
    assert view.action == "blocked"
    assert view.state == "unreadable"
    assert view.detail is not None
    assert "建议" in view.detail
    assert world.codex_hooks.read_bytes() == before
    assert world.backups() == []
    assert Vendor.CODEX not in world.record().hooks


def test_a_changed_executable_replaces_only_the_entry_setup_wrote(world: World) -> None:
    assert world.run(notify_hooks=True, apply=True, vendors=(Vendor.AGY,)).ok
    old_stop = world.command(Vendor.AGY, "Stop")
    data = load(world.agy_hooks)
    data["orchestra-notify"]["Stop"].append(USER_AGY_HOOK)
    world.agy_hooks.write_text(json.dumps(data), encoding="utf-8")

    other = world.tmp / "py2" / "python.exe"
    other.parent.mkdir()
    other.write_text("", encoding="utf-8")
    world.deps.executable = str(other)
    report = run_setup(
        world.options(notify_hooks=True, apply=True, vendors=(Vendor.AGY,)), world.deps
    )
    assert world.hooks(report, Vendor.AGY).action == "replace"
    stops = load(world.agy_hooks)["orchestra-notify"]["Stop"]
    assert [s["command"] for s in stops] == [
        world.command(Vendor.AGY, "Stop"),
        "my-agy-hook",
    ]
    assert old_stop != stops[0]["command"]
    assert world.record().hooks[Vendor.AGY].events[-1].command == stops[0]["command"]


# ---------------------------------------------------------------------------- uninstall


def test_uninstall_removes_only_what_setup_wrote(world: World) -> None:
    world.codex_hooks.write_text(
        json.dumps({"theme": "dark", "hooks": {"Stop": [USER_CODEX_HOOK]}}), encoding="utf-8"
    )
    world.agy_hooks.write_text(
        json.dumps({"my-group": {"Stop": [USER_AGY_HOOK]}}), encoding="utf-8"
    )
    assert world.run(notify_hooks=True, apply=True).ok

    preview = world.run(uninstall=True)  # no --notify-hooks: the record decides
    assert world.hooks(preview, Vendor.CODEX).action == "remove"
    assert load(world.codex_hooks) != {"theme": "dark", "hooks": {"Stop": [USER_CODEX_HOOK]}}

    done = world.run(uninstall=True, apply=True)
    assert done.ok
    assert load(world.codex_hooks) == {"theme": "dark", "hooks": {"Stop": [USER_CODEX_HOOK]}}
    assert load(world.agy_hooks) == {"my-group": {"Stop": [USER_AGY_HOOK]}}
    assert world.record().hooks == {}


def test_uninstall_cleans_empty_arrays_and_groups_but_keeps_the_file(world: World) -> None:
    assert world.run(notify_hooks=True, apply=True).ok
    assert world.run(uninstall=True, apply=True).ok
    assert load(world.codex_hooks) == {}
    assert load(world.agy_hooks) == {}
    assert world.codex_hooks.is_file()
    assert world.agy_hooks.is_file()


def test_uninstall_keeps_an_entry_the_user_changed_and_says_so(world: World) -> None:
    assert world.run(notify_hooks=True, apply=True).ok
    data = load(world.codex_hooks)
    data["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 99  # the user tuned it
    data["hooks"]["PostToolUse"][0]["hooks"].append(USER_CODEX_HOOK["hooks"][0])  # shares our group
    world.codex_hooks.write_text(json.dumps(data), encoding="utf-8")

    report = world.run(uninstall=True, apply=True, vendors=(Vendor.CODEX,))
    view = world.hooks(report, Vendor.CODEX)
    by_event = {e.event: e for e in view.events}
    assert by_event["UserPromptSubmit"].action == "remove"
    for event in ("Stop", "PostToolUse"):
        assert by_event[event].action == "keep"
        detail = by_event[event].detail
        assert detail is not None
        assert "保留" in detail
    left = load(world.codex_hooks)["hooks"]
    assert set(left) == {"Stop", "PostToolUse"}
    assert left["Stop"][0]["hooks"][0]["timeout"] == 99
    assert world.record().hooks.get(Vendor.CODEX) is None


def test_uninstall_without_a_record_or_with_another_path_keeps_the_file(world: World) -> None:
    assert world.run(notify_hooks=True, apply=True, vendors=(Vendor.CODEX,)).ok
    before = world.codex_hooks.read_bytes()

    elsewhere = world.tmp / "other-codex"
    elsewhere.mkdir()
    report = world.run(uninstall=True, apply=True, vendors=(Vendor.CODEX,), codex_home=elsewhere)
    view = world.hooks(report, Vendor.CODEX)
    assert view.action == "keep"
    assert view.detail is not None
    assert "不一致" in view.detail
    assert world.codex_hooks.read_bytes() == before
    assert Vendor.CODEX in world.record().hooks

    world.record_file.unlink()
    none = world.run(uninstall=True, apply=True, notify_hooks=True, vendors=(Vendor.CODEX,))
    assert world.hooks(none, Vendor.CODEX).action == "none"
    assert world.codex_hooks.read_bytes() == before


# ---------------------------------------------------------------------------- combinations


def test_vendor_option_limits_the_hooks_to_the_chosen_vendor(world: World) -> None:
    report = world.run(notify_hooks=True, apply=True, vendors=(Vendor.AGY,))
    assert [v.vendor for v in report.vendors] == [Vendor.AGY]
    assert world.agy_hooks.is_file()
    assert not world.codex_hooks.exists()
    assert set(world.record().hooks) == {Vendor.AGY}


def test_hook_files_follow_codex_home_and_agy_dir(world: World) -> None:
    other_codex = world.tmp / "elsewhere" / "codex"
    other_agy = world.tmp / "elsewhere" / "agy"
    (other_agy / "config").mkdir(parents=True)
    other_codex.mkdir(parents=True)
    report = world.run(
        notify_hooks=True,
        codex_home=other_codex,
        agy_dir=other_agy,
    )
    assert world.hooks(report, Vendor.CODEX).file == str(other_codex / "hooks.json")
    assert world.hooks(report, Vendor.AGY).file == str(other_agy / "config" / "hooks.json")


def test_codex_home_variable_is_honoured(world: World) -> None:
    via_env = world.tmp / "env-codex"
    via_env.mkdir()
    (via_env / "config.toml").write_bytes((world.codex / "config.toml").read_bytes())
    world.deps.environ = {"CODEX_HOME": str(via_env)}
    options = SetupOptions(
        config_dir=world.cfg,
        command=COMMAND,
        vendors=(Vendor.CODEX,),
        notify_hooks=True,
        apply=True,
    )
    report = run_setup(options, world.deps)
    assert world.hooks(report, Vendor.CODEX).file == str(via_env / "hooks.json")
    assert load(via_env / "hooks.json") == codex_expected(world)


def test_claude_gets_no_hooks(world: World) -> None:
    claude_dir = world.tmp / "claude"
    claude_dir.mkdir()
    (claude_dir / ".claude.json").write_text(
        json.dumps({"mcpServers": {"orchestra": _personal(Vendor.CLAUDE)}}), encoding="utf-8"
    )
    report = world.run(
        notify_hooks=True, apply=True, vendors=(Vendor.CLAUDE,), claude_config_dir=claude_dir
    )
    view = world.hooks(report, Vendor.CLAUDE)
    assert view.action == "skipped"
    assert view.file is None
    assert any("MCP Tasks" in n for n in view.notes)
    assert list(claude_dir.iterdir()) == [claude_dir / ".claude.json"]


def test_a_record_written_before_hooks_existed_still_loads(world: World) -> None:
    world.cfg.mkdir()
    world.record_file.write_text(
        json.dumps({"version": 1, "entries": {}, "skills": {}, "autostart": None}),
        encoding="utf-8",
    )
    assert SetupRecord.model_validate_json(world.record_file.read_text("utf-8")).hooks == {}
    report = world.run(notify_hooks=True, apply=True)
    assert report.ok
    assert set(world.record().hooks) == {Vendor.CODEX, Vendor.AGY}


# ---------------------------------------------------------------------------- doctor


def doctor_deps(world: World) -> DoctorDeps:
    return DoctorDeps(
        setup=world.deps,
        service=ServiceDeps(autostart=NoAutostart()),
        handshake=lambda argv: ("ok", None),
        command=COMMAND,
    )


def diagnose(world: World, vendor: Vendor) -> VendorDiagnosis:
    deps = doctor_deps(world)
    options = world.options(vendors=(vendor,))
    state = world.tmp / "state"
    report: PersonalDiagnosis = run_personal_doctor(options, deps, state)
    return report.vendors[0]


def test_doctor_reports_the_three_states(world: World) -> None:
    before = diagnose(world, Vendor.CODEX)
    assert before.notify_hooks == "not_installed"

    assert world.run(notify_hooks=True, apply=True).ok
    for vendor in (Vendor.CODEX, Vendor.AGY):
        got = diagnose(world, vendor)
        assert got.notify_hooks == "installed"
        assert got.notify_hooks_file is not None

    # The user edits the Stop entry: the record and the file disagree.
    data = load(world.codex_hooks)
    data["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 1
    world.codex_hooks.write_text(json.dumps(data), encoding="utf-8")
    changed = diagnose(world, Vendor.CODEX)
    assert changed.notify_hooks == "mismatch"
    assert changed.notify_hooks_detail is not None
    assert "Stop" in changed.notify_hooks_detail

    # The file is deleted but the record stays; and the reverse: entries without a record.
    world.agy_hooks.unlink()
    assert diagnose(world, Vendor.AGY).notify_hooks == "mismatch"
    world.record_file.unlink()
    assert diagnose(world, Vendor.CODEX).notify_hooks == "mismatch"
    assert diagnose(world, Vendor.AGY).notify_hooks == "not_installed"


def test_doctor_handles_a_broken_file_and_claude(world: World) -> None:
    world.agy_hooks.write_text("{oops", encoding="utf-8")
    broken = diagnose(world, Vendor.AGY)
    assert broken.notify_hooks == "unreadable"
    assert world.agy_hooks.read_text("utf-8") == "{oops"
    assert diagnose(world, Vendor.CLAUDE).notify_hooks == "not_applicable"


def test_doctor_text_shows_the_hook_line(world: World) -> None:
    world.deps.environ = {"CODEX_HOME": str(world.codex)}
    result = CliRunner().invoke(
        app,
        [
            "doctor",
            "--personal",
            "--config-dir",
            str(world.cfg),
        ],
        obj=doctor_deps(world),
    )
    assert result.exit_code == 0, result.output
    assert "结果通知钩子: 未安装" in result.output
    assert "不适用" in result.output
