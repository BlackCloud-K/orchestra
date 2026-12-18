"""Who a message goes to: the text's @ over the buttons (T-074 item 7), run under node."""

# ruff: noqa: RUF001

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
        'const m = await mod("recipients_model.js");\n'
        'const t = await mod("threads_model.js");\n'
        'const base = t.recipientState(["claude"]);\n'
        'const who = (state) => [...state.mentions].sort().join(",");\n'
    )
    script = tmp_path / "check.mjs"
    script.write_text(prelude + body, encoding="utf-8")
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


def test_the_text_decides_and_without_an_at_the_default_does(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
assert.equal(who(m.effectiveRecipients("@Gemini hi", base)), "gemini");
assert.equal(who(m.effectiveRecipients("hi", base)), "claude");
const both = m.effectiveRecipients("@Claude and @Gemini", base);
assert.equal(both.both, true);
// not complete mentions: no @ effect
for (const text of ["@Claudes hi", "a@Claude", "@Cla", "mail@Gemini.com"]) {
  assert.equal(m.textRecipients(text).length, 0, text);
}
assert.deepEqual(m.textRecipients("@gemini then @CLAUDE then @Claude"), ["gemini", "claude"]);
// the stored default is untouched by the text
const picked = t.recipientState(["gemini"]);
const eff = m.effectiveRecipients("@Claude x", picked);
assert.equal(who(picked), "gemini");
assert.equal(who(eff), "claude");
assert.equal(who(m.effectiveRecipients("x", picked)), "gemini");
""",
    )


def test_what_is_sent_matches_the_effective_recipients(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
assert.deepEqual(m.sendFields("@Gemini hi", base), { mentions: ["gemini"], both: null });
assert.deepEqual(m.sendFields("hi", base), { mentions: ["claude"], both: null });
// the text's order is the answer order
assert.deepEqual(
  m.sendFields("@Gemini @Claude hi", base),
  { mentions: ["gemini", "claude"], both: "blind" },
);
assert.deepEqual(
  m.sendFields("@Gemini @Claude hi", t.recipientState(["claude"], false)),
  { mentions: ["gemini", "claude"], both: "sequential" },
);
const bothDefault = t.recipientState(["gemini", "claude"], false);
assert.deepEqual(m.sendFields("hi", bothDefault), {
  mentions: ["gemini", "claude"],
  both: "sequential",
});
assert.deepEqual(m.sendFields("@Claude hi", bothDefault), {
  mentions: ["claude"],
  both: null,
});
""",
    )


def test_a_click_rewrites_only_the_leading_mentions_and_sets_the_default(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
// members are an ordered pick: the leading run follows the order of the clicks
let r = m.clickRecipient("@Gemini 你看看", base, "claude");
assert.equal(r.text, "@Gemini @Claude 你看看");
assert.deepEqual(r.picked.order, ["gemini", "claude"]);
r = m.clickRecipient(r.text, r.picked, "gemini"); // a picked member is removed
assert.equal(r.text, "@Claude 你看看");
r = m.clickRecipient("@Gemini 你看看", base, "both"); // all: the default order
assert.equal(r.text, "@Claude @Gemini @Codex 你看看");
assert.equal(r.picked.both, true);
r = m.clickRecipient("@Gemini 你看看", base, "both", ["gemini", "claude"]);
assert.equal(r.text, "@Gemini @Claude 你看看");
// a run of two mentions, then back to one by clicking both again
r = m.clickRecipient("@Claude @Gemini @Codex 你看看", base, "both");
assert.equal(r.text, "@Claude 你看看");
// leading whitespace and body (even with other @) stay
r = m.clickRecipient("  @Claude @Gemini see @Claude", base, "gemini");
assert.equal(r.text, "  @Claude see @Claude");
// mid-sentence mention: the text is left alone, with a hint, and the default follows
r = m.clickRecipient("你看看 @Gemini 吧", base, "claude");
assert.equal(r.text, "你看看 @Gemini 吧");
assert.ok(r.hint);
assert.equal(who(r.picked), "claude,gemini");
// no mention: the plain toggle, text untouched
r = m.clickRecipient("hello", base, "gemini");
assert.equal(r.text, "hello");
assert.equal(who(r.picked), "claude,gemini");
assert.equal(r.hint, null);
""",
    )


def test_deleting_a_mention_as_a_whole(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const del = m.mentionDeletion;
// Backspace at the end of the mention, or inside it
assert.deepEqual(del("@Gemini 你看看", 7, 7, "Backspace"), { start: 0, end: 8 });
assert.deepEqual(del("@Gemini 你看看", 4, 4, "Backspace"), { start: 0, end: 8 });
assert.equal(del("@Gemini 你看看", 0, 0, "Backspace"), null); // before the @: nothing to its left
assert.equal(del("@Gemini 你看看", 8, 8, "Backspace"), null); // after the space: a plain space
// Delete at the start or inside
assert.deepEqual(del("a @Claude b", 2, 2, "Delete"), { start: 2, end: 10 });
assert.deepEqual(del("a @Claude b", 5, 5, "Delete"), { start: 2, end: 10 });
assert.equal(del("a @Claude b", 9, 9, "Delete"), null); // at the end of it: deletes the space
// at the end of the text there is no space to take along
assert.deepEqual(del("hi @Claude", 10, 10, "Backspace"), { start: 3, end: 10 });
// a selection, other keys and incomplete mentions are left to the browser
assert.equal(del("@Claude x", 0, 3, "Backspace"), null);
assert.equal(del("@Claude x", 3, 3, "a"), null);
assert.equal(del("@Claudex y", 4, 4, "Backspace"), null);
// typing inside a mention makes it plain text: it no longer counts
assert.equal(m.textRecipients("@Cl x aude").length, 0);
assert.equal(m.textRecipients("@Clxaude hi").length, 0);
// after removing, the default is back
const after = "你看看";
assert.equal(who(m.effectiveRecipients(after, t.recipientState(["gemini"]))), "gemini");
""",
    )


def test_an_ordered_pick_with_badges_and_the_hint(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
let s = t.recipientState(["claude"]);
s = t.pickRecipient(s, "gemini"); // click order, not the fixed order
assert.deepEqual(s.order, ["claude", "gemini"]);
s = t.pickRecipient(t.recipientState(["gemini"]), "claude");
assert.deepEqual(s.order, ["gemini", "claude"]);
assert.equal(t.recipientSummary({ ...s, blind: false }), "这条消息会发给：Gemini → Claude");
assert.equal(t.recipientSummary({ ...s, blind: true }), "这条消息会发给：Gemini、Claude（盲答）");
s = t.pickRecipient(s, "gemini"); // removing renumbers the rest
assert.deepEqual(s.order, ["claude"]);
assert.equal(t.recipientSummary(s), "这条消息会发给：Claude");
// "both" picks the default order, and clicking it again goes back to the single one
s = t.pickRecipient(t.recipientState(["gemini"]), "both", ["claude", "gemini"]);
assert.deepEqual(s.order, ["claude", "gemini"]);
s = t.pickRecipient(s, "both");
assert.deepEqual(s.order, ["gemini"]);
// the mode survives a pick
s = t.pickRecipient(t.recipientState(["claude"], false), "gemini");
assert.equal(s.blind, false);
// the text's order beats the default order
const eff = m.effectiveRecipients("@Gemini @Claude go", t.recipientState(["claude"], false));
assert.deepEqual(eff.order, ["gemini", "claude"]);
assert.equal(t.recipientSummary(eff), "这条消息会发给：Gemini → Claude");
""",
    )
