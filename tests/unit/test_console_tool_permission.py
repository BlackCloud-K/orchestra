"""T-079: the console cards of the questions a brain's CLI asks, and the "I'm away" switch."""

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
def test_a_question_about_a_tool_is_a_card_with_brain_tool_and_command(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const { approvalHead, decisionLabels, cardKind } = await mod("cards.js");
const card = {
  id: "A-0007", kind: "tool_permission", question: "允许 Claude 使用 Bash: git push origin x",
  tool_permission: { brain: "claude", thread: "thread-1", tool: "Bash", summary: "git push origin x", reason: "matches the ask list" },
};
assert.equal(cardKind(card), "tool");
const head = approvalHead(card);
assert.equal(head.layout, "tool");
assert.equal(head.kind, "工具权限");
assert.equal(head.title, "Bash: git push origin x");
assert.equal(head.meta, "Claude · 等你确认 · 大脑这一轮挂起 · A-0007");
assert.deepEqual(decisionLabels(card, "tool"), { approve: "允许", reject: "拒绝" });
const away = { ...card, deferred: "away", tool_permission: { ...card.tool_permission, brain: "agy" } };
assert.equal(approvalHead(away).meta, "Gemini · 已记下 · 大脑已继续做别的 · A-0007");
assert.deepEqual(decisionLabels(away, "tool"), { approve: "执行", reject: "不用了" });
assert.deepEqual(decisionLabels({}, "night"), { approve: "批准计划", reject: "拒绝计划" });
assert.deepEqual(decisionLabels({}, "decision"), { approve: "批准", reject: "拒绝" });
assert.equal(cardKind({ kind: "tool_permission" }), "decision"); // without details: a plain card
""",
    )


@needs_node
def test_the_away_switch_says_what_a_click_does(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const { awaySwitch } = await mod("presence_model.js");
const here = awaySwitch({ present: true, away_reason: null, away_switch: false });
assert.equal(here.label, "我先离开"); assert.equal(here.away, true); assert.equal(here.disabled, false);
const left = awaySwitch({ present: false, away_reason: "我先离开", away_switch: true });
assert.equal(left.label, "我回来了"); assert.equal(left.away, false); assert.equal(left.active, true);
const night = awaySwitch({ present: false, away_reason: "无人值守", away_switch: false });
assert.equal(night.label, "已离开 · 无人值守"); assert.equal(night.disabled, true);
const both = awaySwitch({ present: false, away_reason: "无人值守", away_switch: true });
assert.equal(both.label, "我回来了"); // the switch is the user's own as well: it can be cleared
assert.equal(awaySwitch(null).label, "我先离开"); // an older kernel says nothing
""",
    )


def test_the_top_bar_has_the_switch_and_the_page_wires_it() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="away-toggle"' in html
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert "api.setPresence(" in app and "renderAway(" in app
    assert 'type === "chat.message" && payload.author === "user"' in app
    assert 'setPresence: (away) => json("PUT", "/project/presence"' in (
        JS_DIR / "api.js"
    ).read_text(encoding="utf-8")


@needs_node
def test_a_brain_waiting_for_the_user_says_so(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const { statusText, statusTitle } = await mod("brains_model.js");
assert.equal(statusText({ status: "answering", waiting: false }), "生成中");
assert.equal(statusText({ status: "answering", waiting: true }), "等你确认");
assert.equal(statusText({ status: "idle", waiting: false }), "");
assert.match(statusTitle({ status: "answering", waiting: true }), /等你/);
""",
    )
