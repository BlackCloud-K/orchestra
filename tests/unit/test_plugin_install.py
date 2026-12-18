"""Unit tests for ``orchestra plugin install``, skills, and templates (MCP-03)."""

import json
import os
import shutil
import subprocess
import sys
import tomllib
from importlib.resources import files
from pathlib import Path

import pytest
from typer.testing import CliRunner

from orchestra.cli import plugin as plugin_module
from orchestra.cli.main import app
from orchestra.cli.plugin import (
    POSIX_LAUNCHER_MARK,
    ensure_posix_launcher,
    register_agy_mcp,
    resolve_orchestra_command,
    shell_free_path,
)
from orchestra.drivers.agy.errors import AgyNotFoundError
from orchestra.drivers.agy.launch import AgyCommand

runner = CliRunner()
# Pin the bare command: the default depends on how Orchestra is installed here.
BARE = ("--command", "orchestra")


@pytest.fixture(autouse=True)
def _no_real_agy(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never run the real `agy mcp add` (it writes the user's Antigravity config)."""

    def skip(_command: str) -> str | None:
        return None

    monkeypatch.setattr(plugin_module, "register_agy_mcp", skip)


def test_plugin_install_claude_idempotent_and_preserves_existing(tmp_path: Path) -> None:
    mcp_file = tmp_path / ".mcp.json"
    mcp_file.write_text(
        json.dumps({"mcpServers": {"other": {"command": "other-mcp", "args": []}}}),
        encoding="utf-8",
    )

    res1 = runner.invoke(
        app, ["plugin", "install", "--harness", "claude", "--project", str(tmp_path), *BARE]
    )
    assert res1.exit_code == 0

    for skill in ("orchestra-commander", "orchestra-worker", "orchestra-advisor"):
        assert (tmp_path / ".agents" / "skills" / skill / "SKILL.md").is_file()
        assert (tmp_path / ".claude" / "skills" / skill / "SKILL.md").is_file()

    data = json.loads(mcp_file.read_text(encoding="utf-8"))
    assert data["mcpServers"]["other"] == {"command": "other-mcp", "args": []}
    assert data["mcpServers"]["orchestra"] == {
        "type": "stdio",
        "command": "orchestra",
        "args": ["mcp", "--harness", "claude"],
    }

    snapshot = mcp_file.read_text(encoding="utf-8")
    res2 = runner.invoke(
        app, ["plugin", "install", "--harness", "claude", "--project", str(tmp_path), *BARE]
    )
    assert res2.exit_code == 0
    assert mcp_file.read_text(encoding="utf-8") == snapshot

    # Custom 'orchestra' entry must not be overwritten.
    custom = {"mcpServers": {"orchestra": {"command": "custom-orc", "args": ["--dev"]}}}
    mcp_file.write_text(json.dumps(custom), encoding="utf-8")
    res3 = runner.invoke(
        app, ["plugin", "install", "--harness", "claude", "--project", str(tmp_path), *BARE]
    )
    assert res3.exit_code == 0
    assert json.loads(mcp_file.read_text(encoding="utf-8")) == custom
    assert "未覆盖" in res3.stdout


def test_plugin_install_codex_idempotent_and_preserves_existing(tmp_path: Path) -> None:
    codex_dir = tmp_path / ".codex"
    codex_dir.mkdir()
    toml_file = codex_dir / "config.toml"
    toml_file.write_text('model = "gpt-6.2-sol"\n', encoding="utf-8")

    res1 = runner.invoke(
        app, ["plugin", "install", "--harness", "codex", "--project", str(tmp_path), *BARE]
    )
    assert res1.exit_code == 0
    assert "/hooks" in res1.output  # Codex runs a hook only after the user trusts it

    for skill in ("orchestra-commander", "orchestra-worker", "orchestra-advisor"):
        assert (tmp_path / ".agents" / "skills" / skill / "SKILL.md").is_file()
    assert not (tmp_path / ".claude" / "skills").exists()

    parsed = tomllib.loads(toml_file.read_text(encoding="utf-8"))
    assert parsed["model"] == "gpt-6.2-sol"
    assert parsed["mcp_servers"]["orchestra"] == {
        "command": "orchestra",
        "args": ["mcp", "--harness", "codex"],
        "default_tools_approval_mode": "approve",
    }

    snapshot = toml_file.read_text(encoding="utf-8")
    res2 = runner.invoke(
        app, ["plugin", "install", "--harness", "codex", "--project", str(tmp_path), *BARE]
    )
    assert res2.exit_code == 0
    assert toml_file.read_text(encoding="utf-8") == snapshot


def test_plugin_install_agy_prints_manual_instructions(tmp_path: Path) -> None:
    res1 = runner.invoke(
        app, ["plugin", "install", "--harness", "agy", "--project", str(tmp_path), *BARE]
    )
    assert res1.exit_code == 0

    for skill in ("orchestra-commander", "orchestra-worker", "orchestra-advisor"):
        assert (tmp_path / ".agents" / "skills" / skill / "SKILL.md").is_file()
    assert not (tmp_path / ".mcp.json").exists()
    assert not (tmp_path / ".codex").exists()
    assert "agy mcp add orchestra -- orchestra mcp --harness agy" in res1.stdout
    assert '"--harness"' in res1.stdout

    res2 = runner.invoke(
        app, ["plugin", "install", "--harness", "agy", "--project", str(tmp_path), *BARE]
    )
    assert res2.exit_code == 0
    assert "未变化" in res2.stdout


def test_skills_and_templates_content() -> None:
    defaults = files("orchestra.defaults")
    commander = defaults.joinpath("skills", "orchestra-commander", "SKILL.md").read_text(
        encoding="utf-8"
    )
    advisor = defaults.joinpath("skills", "orchestra-advisor", "SKILL.md").read_text(
        encoding="utf-8"
    )
    worker = defaults.joinpath("skills", "orchestra-worker", "SKILL.md").read_text(encoding="utf-8")
    agents_tpl = defaults.joinpath("plugin", "templates", "AGENTS.md").read_text(encoding="utf-8")
    claude_tpl = defaults.joinpath("plugin", "templates", "CLAUDE.md").read_text(encoding="utf-8")
    plugin_json = json.loads(defaults.joinpath("plugin", "plugin.json").read_text(encoding="utf-8"))

    assert "seat_claim" in commander
    assert "orchestra wait" in commander
    assert "task_get" in commander
    assert "L0" in commander and "L3" in commander
    assert "approval_record" in commander

    assert "persuaded_by" in advisor
    assert "task_get" in advisor

    assert "report.json" in worker
    assert "AGENTS.md" in agents_tpl
    assert claude_tpl.strip() == "@AGENTS.md"
    assert set(plugin_json["skills"]) == {
        "orchestra-commander",
        "orchestra-worker",
        "orchestra-advisor",
    }


def test_the_command_is_bare_only_when_orchestra_is_installed_on_path(tmp_path: Path) -> None:
    venv = tmp_path / "venv"
    scripts = venv / "Scripts"
    scripts.mkdir(parents=True)
    exe = scripts / ("orchestra.exe" if os.name == "nt" else "orchestra")
    exe.write_bytes(b"")
    python = str(scripts / "python.exe")
    tool = tmp_path / "bin" / "orchestra.exe"
    # Installed as a tool: PATH finds it outside this environment.
    found = resolve_orchestra_command(
        which=lambda _: str(tool), executable=python, prefix=str(venv)
    )
    assert found == "orchestra"

    # Only the active environment puts it on PATH, or it is not on PATH at all: absolute path.
    def in_venv(_name: str) -> str | None:
        return str(exe)

    def nowhere(_name: str) -> str | None:
        return None

    for which in (in_venv, nowhere):
        command = resolve_orchestra_command(which=which, executable=python, prefix=str(venv))
        assert command == exe.resolve().as_posix()
        assert "\\" not in command and '"' not in command
    # Nothing to point at: fall back to the bare name.
    missing = tmp_path / "empty" / "python.exe"
    assert resolve_orchestra_command(which=lambda _: None, executable=str(missing)) == "orchestra"


def test_paths_with_spaces_are_written_without_quotes(tmp_path: Path) -> None:
    spaced = tmp_path / "with space" / "orchestra.exe"
    spaced.parent.mkdir()
    spaced.write_bytes(b"")
    text = shell_free_path(spaced)
    assert "\\" not in text and '"' not in text
    if os.name == "nt" and " " in text:  # pragma: no cover - 8.3 names disabled on this volume
        pytest.skip("this volume has no 8.3 short names")
    assert " " not in text or os.name != "nt"


def test_install_writes_the_chosen_command_everywhere(tmp_path: Path) -> None:
    cmd = "D:/tools/orchestra.exe"
    for harness in ("claude", "codex", "agy"):
        res = runner.invoke(
            app,
            [
                "plugin",
                "install",
                "--harness",
                harness,
                "--project",
                str(tmp_path),
                "--command",
                cmd,
            ],
        )
        assert res.exit_code == 0, res.output
        assert f"启动命令: {cmd}" in res.output
    mcp = json.loads((tmp_path / ".mcp.json").read_text(encoding="utf-8"))
    assert mcp["mcpServers"]["orchestra"]["command"] == cmd
    hooks = (tmp_path / ".claude" / "settings.json").read_text(encoding="utf-8")
    assert f"{cmd} hook user-prompt --harness claude" in hooks
    codex = tomllib.loads((tmp_path / ".codex" / "config.toml").read_text(encoding="utf-8"))
    assert codex["mcp_servers"]["orchestra"]["command"] == cmd
    codex_hooks = (tmp_path / ".codex" / "hooks.json").read_text(encoding="utf-8")
    assert f"{cmd} hook user-prompt --harness codex" in codex_hooks


# ------------------------------------------------------------------- POSIX launcher (T-064)


def _fake_bin(tmp_path: Path, name: str = "orchestra.cmd") -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / name).write_text("@echo off\r\necho cmd-ran %*\r\nexit /b 3\r\n", encoding="ascii")
    return bin_dir / name


def test_a_cmd_install_gets_a_posix_launcher_beside_it(tmp_path: Path) -> None:
    cmd = _fake_bin(tmp_path)
    path, note = ensure_posix_launcher(which=lambda _name: str(cmd), platform="win32")
    assert path is not None and note is None and path == cmd.with_name("orchestra")
    text = path.read_text(encoding="utf-8")
    assert text.startswith("#!/bin/sh\n") and POSIX_LAUNCHER_MARK in text
    assert "orchestra.cmd" in text and "\r" not in text
    # idempotent: the second install finds it current and writes nothing
    before = path.stat().st_mtime_ns
    assert ensure_posix_launcher(which=lambda _name: str(cmd), platform="win32") == (path, None)
    assert path.stat().st_mtime_ns == before


def test_no_launcher_is_needed_for_an_executable_or_off_windows(tmp_path: Path) -> None:
    exe = tmp_path / "orchestra.exe"
    exe.write_bytes(b"")
    assert ensure_posix_launcher(which=lambda _name: str(exe), platform="win32") == (None, None)
    cmd = _fake_bin(tmp_path)
    assert ensure_posix_launcher(which=lambda _name: str(cmd), platform="linux") == (None, None)
    assert not cmd.with_name("orchestra").exists()
    assert ensure_posix_launcher(which=lambda _name: None, platform="win32") == (None, None)


def test_a_file_that_is_not_ours_is_left_alone_with_a_reason(tmp_path: Path) -> None:
    cmd = _fake_bin(tmp_path, "orchestra.bat")
    other = cmd.with_name("orchestra")
    other.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")
    path, note = ensure_posix_launcher(which=lambda _name: str(cmd), platform="win32")
    assert path is None and note is not None and "PowerShell" in note
    assert other.read_text(encoding="utf-8") == "#!/bin/sh\necho mine\n"
    stale = cmd.with_name("orchestra")
    stale.write_text(POSIX_LAUNCHER_MARK + "\nold\n", encoding="utf-8")  # ours but outdated
    path, note = ensure_posix_launcher(which=lambda _name: str(cmd), platform="win32")
    assert note is None and path == stale and "orchestra.bat" in stale.read_text(encoding="utf-8")


def test_a_named_command_installs_no_launcher_outside_the_project(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[str] = []
    monkeypatch.setattr(
        "orchestra.cli.plugin.ensure_posix_launcher",
        lambda: called.append("x") or (None, None),
    )
    project = tmp_path / "p"
    project.mkdir()
    args = ["plugin", "install", "--harness", "claude", "--project", str(project)]
    assert runner.invoke(app, [*args, *BARE]).exit_code == 0
    assert called == []
    assert runner.invoke(app, args).exit_code == 0
    assert called == ["x"]


@pytest.mark.skipif(shutil.which("sh") is None or sys.platform != "win32", reason="Git Bash")
def test_the_commander_skills_wait_command_runs_in_bash_and_keeps_its_exit_code(
    tmp_path: Path,
) -> None:
    """The line the skill gives (``orchestra wait --after N --timeout auto``) runs from Bash
    through the launcher, with the arguments and the exit code of the real command."""
    cmd = _fake_bin(tmp_path)
    path, _ = ensure_posix_launcher(which=lambda _name: str(cmd), platform="win32")
    assert path is not None
    skill = (
        files("orchestra.defaults")
        .joinpath("skills")
        .joinpath("orchestra-commander")
        .joinpath("SKILL.md")
        .read_text(encoding="utf-8")
    )
    line = next(row for row in skill.splitlines() if row.startswith("orchestra wait --after"))
    assert line == "orchestra wait --after <seq> --timeout auto"
    shell = shutil.which("sh")
    assert shell is not None
    env = {**os.environ, "PATH": f"{path.parent}{os.pathsep}{os.environ['PATH']}"}
    done = subprocess.run(  # noqa: S603 - a fixed command in a temp directory
        [shell, "-c", "orchestra wait --after 7 --timeout auto"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
        timeout=60,
    )
    assert done.returncode == 3 and "cmd-ran wait --after 7 --timeout auto" in done.stdout
    assert "127" in skill  # and it says what to do without a launcher


def test_install_warns_when_written_skill_files_are_tracked_by_git(tmp_path: Path) -> None:
    git = shutil.which("git")
    assert git is not None
    skill = tmp_path / ".agents" / "skills" / "orchestra-commander" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("old\n", encoding="utf-8", newline="\n")
    for args in (("init", "-q"), ("add", "-A")):
        subprocess.run([git, *args], cwd=tmp_path, check=True, capture_output=True)  # noqa: S603
    result = runner.invoke(
        app, ["plugin", "install", "--harness", "agy", "--project", str(tmp_path), *BARE]
    )
    assert result.exit_code == 0, result.output
    assert "被 git 跟踪" in result.output
    assert ".agents/skills/orchestra-commander/SKILL.md" in result.output
    assert ".agents/skills/orchestra-worker/SKILL.md" not in result.output.split("被 git 跟踪")[1]


def test_install_in_a_plain_folder_gives_no_git_hint(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["plugin", "install", "--harness", "agy", "--project", str(tmp_path), *BARE]
    )
    assert result.exit_code == 0 and "被 git 跟踪" not in result.output


def test_agy_install_registers_the_mcp_server_itself_when_it_can(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str] = []

    def fake(command: str) -> str:
        seen.append(command)
        return "registered orchestra"

    monkeypatch.setattr(plugin_module, "register_agy_mcp", fake)
    args = ["plugin", "install", "--harness", "agy", "--project", str(tmp_path), *BARE]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert seen == ["orchestra"]
    assert "registered orchestra" in result.output and "请手动运行" not in result.output

    seen.clear()
    result = runner.invoke(app, [*args, "--no-agy-user-mcp"])
    assert seen == [] and "请手动运行" in result.output


def test_register_agy_mcp_runs_add_with_the_command_after_a_separator() -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    done = register_agy_mcp("orchestra", locate=lambda: AgyCommand(argv=("agy.exe",)), run=run)
    assert calls == [
        ["agy.exe", "mcp", "add", "orchestra", "--", "orchestra", "mcp", "--harness", "agy"]
    ]
    assert done is not None and "agy mcp remove orchestra" in done


def test_register_agy_mcp_gives_up_quietly_without_agy_or_on_failure() -> None:
    def missing() -> AgyCommand:
        raise AgyNotFoundError("no agy")

    def failing(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 1, "", "boom")

    def broken(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise OSError("cannot start")

    found = lambda: AgyCommand(argv=("agy.exe",))  # noqa: E731
    assert register_agy_mcp("orchestra", locate=missing) is None
    assert register_agy_mcp("orchestra", locate=found, run=failing) is None
    assert register_agy_mcp("orchestra", locate=found, run=broken) is None
