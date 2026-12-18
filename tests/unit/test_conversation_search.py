"""T-075: the Ctrl+F search of the open conversation: the pure rules under node, and the wiring."""

# ruff: noqa: E501
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
NODE = shutil.which("node")

CHECK = r"""
import assert from "node:assert/strict";
const m = await import("__MODEL__");
assert.deepEqual(m.findMatches("Abc abc ABC", "abc"), [{ start: 0, end: 3 }, { start: 4, end: 7 }, { start: 8, end: 11 }]);
assert.deepEqual(m.findMatches("aaaa", "aa"), [{ start: 0, end: 2 }, { start: 2, end: 4 }]); // no overlap
assert.deepEqual(m.findMatches("anything", ""), []);
assert.deepEqual(m.findMatches("工作笔记 · 3 步", "笔记"), [{ start: 2, end: 4 }]);
// stepping wraps in both directions; no matches give -1
assert.equal(m.stepIndex(-1, 3, 1), 0);
assert.equal(m.stepIndex(-1, 3, -1), 2);
assert.equal(m.stepIndex(2, 3, 1), 0);
assert.equal(m.stepIndex(0, 3, -1), 2);
assert.equal(m.stepIndex(1, 3, 1), 2);
assert.equal(m.stepIndex(0, 0, 1), -1);
assert.equal(m.summaryText(2, 12, "x"), "第 3 处 / 共 12 处");
assert.equal(m.summaryText(-1, 0, "x"), "没有结果");
assert.equal(m.summaryText(-1, 0, ""), "");
// new messages arrive: keep the place, clamp it, or none
assert.equal(m.keepIndex(4, 10), 4);
assert.equal(m.keepIndex(4, 3), 2);
assert.equal(m.keepIndex(-1, 3), 0);
assert.equal(m.keepIndex(2, 0), -1);
assert.equal(m.isSearchKey({ ctrlKey: true, key: "f" }), true);
assert.equal(m.isSearchKey({ ctrlKey: true, key: "F" }), true);
assert.equal(m.isSearchKey({ metaKey: true, key: "f" }), true);
assert.equal(m.isSearchKey({ ctrlKey: true, altKey: true, key: "f" }), false);
assert.equal(m.isSearchKey({ key: "f" }), false);
assert.equal(m.isSearchKey({ ctrlKey: true, key: "g" }), false);
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_search_rules_under_node(tmp_path: Path) -> None:
    script = tmp_path / "check.mjs"
    script.write_text(CHECK.replace("__MODEL__", (JS_DIR / "search_model.js").as_uri()), "utf-8")
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


def test_the_search_marks_with_the_highlight_api_and_never_edits_the_messages() -> None:
    source = (JS_DIR / "search.js").read_text(encoding="utf-8")
    assert "CSS.highlights" in source and "new Highlight(" in source
    for forbidden in ("innerHTML", "textContent =", "surroundContents", "replaceChild"):
        assert forbidden not in source.replace("els.count.textContent =", ""), forbidden
    assert "details" in source.lower() and "report-detail" in source  # folded parts unfold
    assert (
        '"keydown"' in source and "preventDefault" in source and "\n    true,\n  );" in source
    )  # Ctrl+F, in the capture phase
    css = (STATIC / "console.css").read_text(encoding="utf-8")
    assert "::highlight(search-hit)" in css and "::highlight(search-current)" in css


def test_the_page_has_the_search_bar_and_the_app_wires_it() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    for element in ("chat-search", "chat-search-input", "chat-search-count"):
        assert f'id="{element}"' in html
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert "createSearch(" in app and "search?.refresh()" in app and "search?.reset()" in app
    chat = (JS_DIR / "chat.js").read_text(encoding="utf-8")
    assert "fillReportDetails" in chat and "detail.fill" in chat
