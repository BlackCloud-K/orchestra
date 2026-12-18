"""The redesigned console (T-073): approval tray, order drawer, theme switch, @ completion."""

# ruff: noqa: E501

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
NODE = shutil.which("node")

needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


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


def test_the_page_has_the_tray_the_drawer_and_the_theme_switch() -> None:
    html = read(STATIC / "index.html")
    for element_id in (
        "tray",
        "tray-toggle",
        "tray-peek",
        "attention-chips",
        "approvals-body",
        "approvals-count",
        "approvals-badge",
        "order-drawer",
        "order-scrim",
        "drawer-body",
        "drawer-close",
        "theme-switch",
        "project-name",
        "mention-pop",
    ):
        assert f'id="{element_id}"' in html, element_id
    for choice in ("system", "light", "dark"):
        assert f'data-theme-choice="{choice}"' in html
    # every side section folds; the approvals moved out of the side column into the tray
    side = html[html.index('<aside class="side"') :]
    side = side[: side.index("</aside>")]
    assert side.count('class="panel-toggle"') == 3
    assert "approvals-body" not in side
    # icons are inline templates: no files, no network, no SVG namespace URL
    assert '<template id="icon-check">' in html


def test_theme_tray_and_panel_choices_are_kept_through_prefs() -> None:
    app = read(JS_DIR / "app.js")
    for key in ('"theme"', '"tray.collapsed"', '"panels.collapsed"'):
        assert f"prefs.get({key}" in app and f"prefs.set({key}" in app
    assert "localStorage" not in app  # prefs.js stays the only module that touches storage
    css = read(STATIC / "console.css")
    assert ':root[data-theme="dark"]' in css
    assert ':root:not([data-theme="light"])' in css  # "system" follows prefers-color-scheme
    assert re.search(r"\.panel\.collapsed \.panel-body \{ display: none; \}", css)
    assert re.search(r"\.tray-body \{[^}]*overflow-y: auto", css)  # a capped tray scrolls
    assert "prefers-reduced-motion" in css


def test_escape_closes_the_order_drawer_before_the_side_drawer() -> None:
    app = read(JS_DIR / "app.js")
    assert 'if (!closeDrawer()) $("app").classList.remove("drawer-open");' in app
    assert '$("order-scrim").addEventListener("click", closeDrawer)' in app


@needs_node
def test_a_unified_diff_is_split_into_files_with_counts(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const { parseDiff } = await mod("panels.js");
const patch = [
  "diff --git a/src/a.py b/src/a.py",
  "index 111..222 100644",
  "--- a/src/a.py",
  "+++ b/src/a.py",
  "@@ -1,3 +1,3 @@",
  " keep",
  "-old",
  "+new",
  "+more",
  "diff --git a/tests/t.py b/tests/t.py",
  "new file mode 100644",
  "@@ -0,0 +1 @@",
  "+def test(): pass",
  "",
].join("\\n");
const files = parseDiff(patch);
assert.deepEqual(files.map((f) => [f.path, f.added, f.removed]), [["src/a.py", 2, 1], ["tests/t.py", 1, 0]]);
assert.deepEqual(files[0].lines.map((l) => l.cls), ["hunk", "", "del", "add", "add"]);
assert.deepEqual(parseDiff(""), []);
// text without a file header still shows, under no path
assert.equal(parseDiff("+loose line")[0].path, "");
assert.equal(parseDiff("+loose line")[0].added, 1);
""",
    )


@needs_node
def test_the_at_popup_finds_the_word_before_the_caret(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
globalThis.document = undefined;
const c = await mod("chat.js");
assert.deepEqual(c.mentionAt("请 @ge", 5), { start: 2, query: "ge" });
assert.deepEqual(c.mentionAt("@", 1), { start: 0, query: "" });
assert.equal(c.mentionAt("mail a@b", 8), null); // inside a word: not a mention
assert.equal(c.mentionAt("@Claude done", 12), null); // the caret left the word
assert.deepEqual(c.mentionOptions("").map((o) => o.member), ["claude", "gemini", "codex"]);
assert.deepEqual(c.mentionOptions("g").map((o) => o.member), ["gemini"]);
assert.deepEqual(c.mentionOptions("x"), []);
// a member the text already mentions is not offered again; with all named, nothing is
assert.deepEqual(c.mentionOptions("", "@Gemini 看看 @").map((o) => o.member), ["claude", "codex"]);
assert.deepEqual(c.mentionOptions("g", "@Gemini 看看 @g"), []);
assert.deepEqual(c.mentionOptions("", "@Claude @Gemini @Codex @"), []);
assert.deepEqual(c.mentionOptions("", "邮件 a@gemini.org @").length, 3); // not a mention
""",
    )


def test_a_sized_side_section_never_overflows_or_leaves_blank_space() -> None:
    """T-074 follow-up: the missions body is itself a .scroll-body, and a rule meant for inner
    scroll areas turned its overflow to visible, so a section dragged small spilled over the
    next one. A dragged height is also a ceiling, not a fixed height, so no blank space."""
    css = (STATIC / "console.css").read_text(encoding="utf-8")
    assert ".panel.sized > .panel-body { max-height: var(--panel-h); overflow-y: auto; }" in css
    assert ".panel.sized .scroll-body {" not in css  # would also match the body itself
    assert ".panel.sized > .panel-body .scroll-body {" in css
    layout = (STATIC / "js" / "layout.js").read_text(encoding="utf-8")
    assert "contentHeight(section)" in layout  # a drag stops where everything is shown


@needs_node
def test_an_approval_row_says_kind_title_and_where_it_comes_from(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const { approvalHead } = await mod("cards.js");
const merge = { id: "A-0021", kind: "merge_main", task: "T-0015", mission: "M-0002", question: "## 合并\\n**总指挥**请求把 T-0015 合并到主线" };
assert.deepEqual(approvalHead(merge), { layout: "decision", kind: "合并到主线", title: "合并", meta: "工单 T-0015 · M-0002 · A-0021" });
const seat = {
  id: "A-0024", kind: "seat_transfer", question: "转移",
  seat_transfer: { mission: "M-0003", from_thread_title: "旧对话", to_thread_title: "新对话" },
};
assert.equal(approvalHead(seat).title, "旧对话 → 新对话");
assert.equal(approvalHead(seat).meta, "任务 M-0003 · A-0024");
const night = { id: "A-0022", kind: "night_plan", question: "夜间计划" };
const run = { approval: "A-0022", drafts: [{ index: 0, title: "a" }, { index: 1, title: "b" }], budget_pct: 20, ends_at: null, duration_minutes: 90 };
assert.equal(approvalHead(night, run).title, "2 个工单 · 预算 20% · 结束 批准后 90 分钟");
assert.equal(approvalHead(night, null).title, "夜间计划"); // run not read yet
const long = { id: "A-1", kind: "other", question: "x".repeat(80) };
assert.equal(approvalHead(long).title.length, 61);
""",
    )
