"""T-083: the console shows Codex as the third brain (members, mentions, names, chips), run
under node."""

# ruff: noqa: RUF001, E501

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")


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


FAKE_DOM = """
const fakeElement = () => {
  const el = {
    value: "", disabled: false, hidden: false, textContent: "", dataset: {},
    classList: { toggle() {}, add() {}, remove() {} },
    addEventListener(type, fn) { (el.handlers[type] ||= []).push(fn); },
    setAttribute() {}, appendChild() {}, focus() {}, click() {}, replaceChildren() {},
    removeChild() {}, firstChild: null, files: [],
  };
  el.handlers = {};
  return el;
};
const elements = {};
globalThis.document = {
  getElementById: (id) => (elements[id] ||= fakeElement()),
  createElement: () => fakeElement(),
  createTextNode: (t) => t,
};
globalThis.window = { addEventListener() {}, pywebview: null };
"""


def test_names_labels_and_mentions_know_codex(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const t = await mod("threads_model.js");
const r = await mod("recipients_model.js");
const c = await mod("chat_model.js");
const b = await mod("brains_model.js");
const k = await mod("cards.js");
const tm = await mod("tasks_model.js");
assert.deepEqual(t.BRAINS, ["claude", "gemini", "codex"]);
assert.equal(t.MEMBER_LABELS.codex, "Codex");
assert.equal(b.BRAIN_NAMES.codex, "Codex");
assert.equal(c.memberName("codex"), "Codex");
assert.equal(k.brainName("codex"), "Codex");
assert.equal(k.brainName("agy"), "Gemini");
assert.deepEqual(r.textRecipients("@codex and @Claude"), ["codex", "claude"]);
assert.equal(t.recipientSummary(t.recipientState(["codex", "claude"], false)), "这条消息会发给：Codex → Claude");
// "all answer" picks every brain in the configured order
const all = t.pickRecipient(t.recipientState(["claude"]), "both", ["codex", "claude", "gemini"]);
assert.deepEqual(all.order, ["codex", "claude", "gemini"]);
// the task card names a Codex commander as Codex, not as Claude
const who = tm.commanderOf({ id: "M-0001" }, [{ id: "t1", title: "plan", seat_member: "codex", commanding: ["M-0001"] }]);
assert.equal(who.text, "Codex · plan");
const gem = tm.commanderOf({ id: "M-0001" }, [{ id: "t1", title: "plan", seat_member: "gemini", commanding: ["M-0001"] }]);
assert.equal(gem.text, "Gemini · plan");
""",
    )


def test_the_composer_has_a_codex_chip_and_sends_it(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        FAKE_DOM
        + """
const sent = [];
globalThis.fetch = async (url, init) => {
  sent.push(JSON.parse(init.body));
  return { ok: true, json: async () => ({}) };
};
const { createComposer } = await mod("chat.js");
createComposer({ getThread: () => "thread-1", resolveThread: async () => "thread-1", onPick: () => {} });
document.getElementById("chip-codex").handlers.click[0](); // add Codex
document.getElementById("chip-claude").handlers.click[0](); // drop Claude
document.getElementById("input").value = "hello there";
await document.getElementById("send-btn").handlers.click[0]();
assert.deepEqual(sent[0].mentions, ["codex"]);
""",
    )


def test_the_page_has_the_codex_chip_and_styles() -> None:
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    css = (STATIC / "console.css").read_text(encoding="utf-8")
    assert 'id="chip-codex"' in html and "大家都答" in html
    for selector in (".msg.who-codex", ".seg .chip.who-codex.on", '.brain[data-member="codex"]'):
        assert selector in css
