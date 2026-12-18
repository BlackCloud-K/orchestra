"""T-084 (B5): the console's notice about the project's Orchestra skills."""

# ruff: noqa: E501

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
NODE = shutil.which("node")

needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def run_node(tmp_path: Path, body: str) -> None:
    prelude = (
        'import assert from "node:assert/strict";\n'
        f'const mod = (name) => import("{JS_DIR.as_uri()}/" + name);\n'
    )
    script = tmp_path / "check.mjs"
    script.write_text(prelude + body, encoding="utf-8")
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


@needs_node
def test_the_notice_shows_for_missing_and_outdated_skills_and_not_otherwise(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const { skillNotice, INSTALL_HINT } = await mod("skill_model.js");
const missing = skillNotice({ state: "missing", files: [] });
assert.match(missing.text, /还没有安装/);
assert.equal(missing.button, "安装指挥手册");
assert.equal(missing.hint, INSTALL_HINT);
assert.match(INSTALL_HINT, /写入/); // says that files are written into the project
const old = skillNotice({ state: "outdated", files: [{ state: "current" }, { state: "outdated" }, { state: "missing" }] });
assert.match(old.text, /旧版/);
assert.match(old.text, /2 个文件/);
assert.equal(old.button, "更新指挥手册");
assert.equal(skillNotice({ state: "current", files: [] }), null);
assert.equal(skillNotice(null), null);
assert.equal(skillNotice(undefined), null);
assert.equal(skillNotice({ state: "weird" }), null);
""",
    )


def test_the_page_has_the_notice_and_the_button_and_the_script_wires_them() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    api = (JS_DIR / "api.js").read_text(encoding="utf-8")
    for element in ("skill-note", "skill-note-text", "skill-install-btn", "skill-note-hint"):
        assert f'id="{element}"' in html
        assert f'"{element}"' in app
    assert 'skillStatus: () => json("GET", "/skills/status")' in api
    assert 'installSkills: () => json("POST", "/skills:install")' in api
    assert "api.installSkills()" in app and "refreshSkillNote()" in app
