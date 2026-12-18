"""T-063: commander acceptance replaces automatic review; skill files refresh on ``serve``.

Covers what the scenario tests do not reach: the wake line of an advisory review, the skill and
prompt texts, the review tool and its HTTP body, old config files, and the plugin refresh.
"""

import json
from datetime import UTC, datetime
from importlib.resources import files
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from effects_support import load_policy
from orchestra.cli.main import app
from orchestra.cli.plugin import install_plugin, refresh_installed_skills
from orchestra.client import KernelClient
from orchestra.kernel import server as kernel_server
from orchestra.kernel.brains import INSTRUCTIONS
from orchestra.kernel.config import load_configs
from orchestra.kernel.pending import WAKE_TYPES, describe_event
from orchestra.mcp.tools import TOOLS_BY_NAME
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import Event, EventType, KernelActor
from orchestra.schemas.payloads import ReviewCompleted
from orchestra.schemas.review import ReviewFinding, Severity

runner = CliRunner()
BARE = ("--command", "orchestra")
FAKE_TOKEN = "test-only"  # noqa: S105 - not a credential
SKILLS = ("orchestra-commander", "orchestra-worker", "orchestra-advisor")


def shipped(name: str) -> str:
    skill = files("orchestra.defaults").joinpath("skills").joinpath(name).joinpath("SKILL.md")
    return skill.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------- the wake line


def completed(verdict: str, *findings: ReviewFinding) -> Event:
    payload = ReviewCompleted(
        task="T-0005",
        review_task="T-0009",
        verdict="approve" if verdict == "approve" else "request_changes",
        findings=findings,
    )
    return Event.model_validate(
        {
            "seq": 12,
            "id": "01HZZZZZZZZZZZZZZZZZZZZZZZ",
            "ts": datetime(2026, 12, 10, tzinfo=UTC),
            "type": EventType.REVIEW_COMPLETED,
            "actor": KernelActor().model_dump(mode="json"),
            "mission": "M-0001",
            "payload": payload.model_dump(mode="json"),
        }
    )


def test_an_approving_review_wakes_the_commander_with_a_plain_line() -> None:
    line = describe_event(completed("approve"))
    assert "T-0005" in line and "T-0009" in line
    assert "没有发现问题" in line and "工单状态不变" in line
    assert EventType.REVIEW_COMPLETED in WAKE_TYPES


def test_a_review_with_problems_lists_them_and_says_it_is_only_advice() -> None:
    finding = ReviewFinding(
        severity=Severity.MAJOR, file="src/a.py", line=3, issue="Wrong.", suggestion="Fix it."
    )
    many = tuple(
        ReviewFinding(severity=Severity.NIT, issue=f"style {n} " + "x" * 400) for n in range(9)
    )
    line = describe_event(completed("request_changes", finding, *many))
    assert "认为有问题" in line and "只是意见" in line and "由你决定" in line
    assert "[major] src/a.py:3 Wrong. Suggestion: Fix it." in line
    assert "另有 2 条" in line  # eight findings are shown, the rest counted
    assert "..." in line  # a long finding is cut, not the whole line


# ---------------------------------------------------------------------------- texts


def test_the_commander_skill_explains_how_to_accept_verified_work() -> None:
    text = shipped("orchestra-commander").replace("\n", " ")
    assert "`verified` only means the acceptance commands passed" in text
    for part in (
        "Accepting verified work",
        "delivery note",
        '`kind: "fix"`',
        "`task_retry` the same order",
        "Do **not** ask by default",
        "large changes, foundations",
        "only an opinion",
        "review_request",
    ):
        assert part in text
    assert "the kernel dispatches the fix task itself" not in text
    assert "`review`: `auto`" not in text  # the dispatch field is gone from the guidance


def test_the_hosted_brain_prompt_tells_the_same_story() -> None:
    text = INSTRUCTIONS.replace("\\\n", "")
    assert '"verified" only means the acceptance commands passed' in text
    assert "review_request" in text and "advice and never changes the order" in text


def test_the_worker_skill_calls_a_review_advisory() -> None:
    text = shipped("orchestra-worker").replace("\n", " ")
    assert "advisory opinion" in text and "starts no fix" in text
    assert "after the review limit" not in text


# ---------------------------------------------------------------------------- the review tool


def test_the_review_tool_takes_an_optional_vendor_and_dispatch_hides_kernel_fields() -> None:
    schema = TOOLS_BY_NAME["review_request"].input_schema
    assert schema["required"] == ["task_id"]
    assert schema["properties"]["vendor"]["enum"] == ["claude", "codex", "agy"]
    props = TOOLS_BY_NAME["task_dispatch"].input_schema["properties"]
    assert not {"review", "review_of", "fix_of"} & set(props)
    assert "mission" in props and "routing" in props


def test_the_client_posts_the_vendor_only_when_one_is_named() -> None:
    seen: list[tuple[str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, request.content))
        body = {"id": "01HZZZZZZZZZZZZZZZZZZZZZZZ", "seq": 5, "type": "review.requested"}
        return httpx.Response(200, json=body)

    http = httpx.Client(base_url="http://kernel.invalid", transport=httpx.MockTransport(handler))
    client = KernelClient(http, token=FAKE_TOKEN)
    client.review_task("T-0001")
    client.review_task("T-0001", Vendor.AGY)
    assert seen[0] == ("/api/v1/tasks/T-0001:review", b"")
    assert json.loads(seen[1][1]) == {"vendor": "agy"}


# ---------------------------------------------------------------------------- old configuration


def test_an_old_config_that_still_sets_review_max_rounds_loads(tmp_path: Path) -> None:
    config = load_policy(tmp_path)
    assert config.global_config.review_max_rounds == 2  # deprecated: the default is harmless
    path = tmp_path / "config.yaml"
    text = path.read_text(encoding="utf-8")
    assert "review_max_rounds" not in text  # the shipped file no longer carries it
    path.write_text(text + "review_max_rounds: 5\n", encoding="utf-8", newline="\n")
    assert load_configs(tmp_path).global_config.review_max_rounds == 5


# ---------------------------------------------------------------------------- skill refresh


def stale(project: Path) -> list[Path]:
    """Make every installed skill file differ from the shipped text; return them."""
    found = sorted(project.rglob("SKILL.md"))
    for path in found:
        path.write_text(path.read_text(encoding="utf-8") + "\nold text\n", encoding="utf-8")
    return found


def test_installed_skills_are_overwritten_when_they_differ(tmp_path: Path) -> None:
    install_plugin(tmp_path, Vendor.CLAUDE, "orchestra")
    old = stale(tmp_path)
    assert len(old) == 6  # three skills, in .agents and .claude

    updated = refresh_installed_skills(tmp_path)

    assert sorted(updated) == [p.resolve() for p in old]
    for path in old:
        assert path.read_text(encoding="utf-8") == shipped(path.parent.name)
    assert refresh_installed_skills(tmp_path) == ()  # up to date: nothing to do


def test_only_the_skill_files_are_touched(tmp_path: Path) -> None:
    install_plugin(tmp_path, Vendor.CLAUDE, "orchestra")
    mcp = tmp_path / ".mcp.json"
    settings = tmp_path / ".claude" / "settings.json"
    mcp.write_text('{"mcpServers": {"orchestra": {"command": "mine"}}}\n', encoding="utf-8")
    settings.write_text('{"hooks": {}}\n', encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("mine\n", encoding="utf-8")
    other = tmp_path / ".claude" / "skills" / "my-own-skill" / "SKILL.md"
    other.parent.mkdir(parents=True)
    other.write_text("not orchestra's\n", encoding="utf-8")
    before = {p: p.read_bytes() for p in (mcp, settings, tmp_path / "AGENTS.md", other)}
    stale(tmp_path / ".agents")

    updated = refresh_installed_skills(tmp_path)

    assert updated and all(".agents" in p.parts for p in updated)
    assert {p: p.read_bytes() for p in before} == before


def test_a_project_without_the_plugin_is_left_alone(tmp_path: Path) -> None:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
    before = sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*"))
    assert refresh_installed_skills(tmp_path) == ()
    assert sorted(p.relative_to(tmp_path) for p in tmp_path.rglob("*")) == before


def test_a_missing_skill_file_is_not_recreated_and_an_unreadable_one_is_skipped(
    tmp_path: Path,
) -> None:
    install_plugin(tmp_path, Vendor.CODEX, "orchestra")  # only .agents/skills
    commander = tmp_path / ".agents" / "skills" / "orchestra-commander" / "SKILL.md"
    worker = tmp_path / ".agents" / "skills" / "orchestra-worker" / "SKILL.md"
    commander.unlink()
    worker.write_bytes(b"\xff\xfe not utf-8")
    assert refresh_installed_skills(tmp_path) == ()
    assert not commander.exists()  # never created: the project did not ask for it


def test_serve_prints_a_line_naming_the_refreshed_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_serve(
        project: Path,
        *,
        config_dir: Path,
        port: int = 0,
        fake_drivers: bool = False,
        notify_sender: object = None,
    ) -> None:
        return None

    monkeypatch.setattr(kernel_server, "serve", fake_serve)
    project = tmp_path / "project"
    project.mkdir()
    install_plugin(project, Vendor.CODEX, "orchestra")
    stale(project)
    res = runner.invoke(app, ["serve", str(project), "--config-dir", str(tmp_path / "cfg")])
    assert res.exit_code == 0
    assert "已更新项目里的 Orchestra 说明文件" in res.output
    for name in SKILLS:
        assert f"{name}" in res.output
    again = runner.invoke(app, ["serve", str(project), "--config-dir", str(tmp_path / "cfg")])
    assert "已更新项目里的 Orchestra 说明文件" not in again.output  # nothing left to update


def test_serve_does_not_install_the_plugin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fake_serve(
        project: Path,
        *,
        config_dir: Path,
        port: int = 0,
        fake_drivers: bool = False,
        notify_sender: object = None,
    ) -> None:
        return None

    monkeypatch.setattr(kernel_server, "serve", fake_serve)
    project = tmp_path / "project"
    project.mkdir()
    res = runner.invoke(app, ["serve", str(project), "--config-dir", str(tmp_path / "cfg")])
    assert res.exit_code == 0 and "说明文件" not in res.output
    assert list(project.iterdir()) == []
