"""The console parts of T-076, under node with a stub DOM: the member is Gemini (old names are
read), the brain bar lists the models the kernel read (a cautious one marked) with the efforts of
the chosen model, a refresh button and the reason a list fell back to the configuration, and the
work order shows the cautious model with the user's words."""

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
NODE = shutil.which("node")

NODE_STUB = r"""
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; this.attrs = {}; this.dataset = {}; this.value = ""; this.hidden = false; this.textContent = ""; this.className = ""; }
  get firstChild() { return this.children[0] || null; }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); }
  setAttribute(k, v) { this.attrs[k] = v; if (k === "value") this.value = v; }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  contains() { return false; }
  find(pred, out = []) { if (pred(this)) out.push(this); for (const c of this.children) if (c.find) c.find(pred, out); return out; }
}
globalThis.document = {
  createElement: (t) => new Node(t),
  createTextNode: (t) => { const n = new Node("#text"); n.textContent = t; return n; },
  activeElement: null,
};
const assert = (c, m) => { if (!c) throw new Error(m); };
"""  # noqa: E501 - embedded JavaScript

MODELS_CHECK = (
    NODE_STUB
    + r"""
const model = await import("__MODEL__");
const { createBrainBar } = await import("__BAR__");

const option = (key, name, efforts, cautious = false) => ({ key, id: key, name, efforts, source: "cli", tier: null, cautious });
const gemini = (over = {}) => ({
  member: "gemini", vendor: "agy", model: "hydrogen", effort: "medium",
  models: ["hydrogen", "gemini-4-neon"], efforts: ["low", "medium", "high"],
  model_options: [option("hydrogen", "Gemini 4 Hydrogen", ["low", "medium", "high"]), option("gemini-4-neon", "Gemini 4 Neon", ["medium", "xhigh"])],
  models_source: "cli", models_error: null,
  status: "idle", running: null, error: null, cache_warning: false, ...over,
});
const claude = (over = {}) => ({
  member: "claude", vendor: "claude", model: "opus", effort: "high",
  models: ["opus", "fable"], efforts: ["low", "medium", "high"],
  model_options: [option("opus", "opus", [], false), option("fable", "fable", [], true)],
  models_source: "config", models_error: null,
  status: "idle", running: null, error: null, cache_warning: false, ...over,
});

// the pure helpers
const items = model.modelItems(claude());
assert(items.map((i) => i.label).join() === "opus,fable · 谨慎", "a cautious model carries the mark: " + items.map((i) => i.label));
assert(model.modelLabel(option("x", "X", [], true)) === "X · 谨慎", "label");
assert(model.modelItems({ model: "z", models: ["a"] }).map((i) => i.value).join() === "z,a", "an older kernel: plain models, the current one listed");
assert(model.effortItems(gemini()).join() === "low,medium,high", "efforts of the chosen model");
assert(model.effortItems(gemini({ model: "gemini-4-neon", effort: "medium" })).join() === "medium,xhigh", "efforts of another model");
assert(model.effortItems(claude()).join() === "low,medium,high", "no efforts listed: the vendor's");
assert(model.effortFor(gemini(), "gemini-4-neon") === "medium", "an effort both support stays");
assert(model.effortFor(gemini({ effort: "low" }), "gemini-4-neon") === "medium" || model.effortFor(gemini({ effort: "low" }), "gemini-4-neon") === "xhigh", "else one of the new model's");
assert(model.listNote([gemini(), claude()]) === null, "no failure, no note");
const note = model.listNote([gemini({ models_error: "agy is not installed" })]);
assert(note && note.text.includes("agy is not installed") && note.title === "agy is not installed", "the reason is shown");
assert(model.signature([gemini()]) !== model.signature([gemini({ models_error: "x" })]), "a new reason redraws the bar");
assert(model.signature([gemini()]) !== model.signature([gemini({ model_options: [] })]), "a new list redraws the bar");
assert(model.BRAIN_NAMES.gemini === "Gemini" && model.BRAIN_NAMES.hydrogen === undefined, "the member is Gemini");

// the bar
let current = { brains: [claude(), gemini({ models_source: "config", models_error: "agy is not installed" })] };
const chosen = [];
let refreshed = 0;
const root = new Node("span");
const bar = createBrainBar(root, {
  load: async () => current,
  choose: async (m, c) => { chosen.push([m, c]); },
  confirm: () => true,
  onFailure: (e) => { throw e; },
  refreshModels: async () => { refreshed += 1; current = { brains: [claude(), gemini()] }; },
});
await bar.refresh();
const selects = () => root.find((n) => n.tag === "select");
const optionsOf = (select) => select.children.map((o) => o.textContent);
assert(optionsOf(selects()[0]).join() === "opus,fable · 谨慎", "Claude's dropdown marks Fable");
assert(optionsOf(selects()[2]).join() === "Gemini 4 Hydrogen,Gemini 4 Neon", "Gemini's dropdown has the models by name");
assert(optionsOf(selects()[3]).join() === "low,medium,high", "and the efforts of the chosen one");
const notes = root.find((n) => n.className === "brain-note");
assert(notes.length === 1 && notes[0].textContent.includes("agy is not installed"), "the fallback reason is visible");
const refresh = root.find((n) => n.className === "brain-refresh");
assert(refresh.length === 1 && refresh[0].textContent === "刷新模型", "a refresh button");

// choosing Neon takes an effort Neon supports
const neon = selects()[2];
neon.value = "gemini-4-neon";
for (const f of neon.listeners.change) await f();
assert(chosen.length === 1 && chosen[0][0] === "gemini" && chosen[0][1].model === "gemini-4-neon" && ["medium", "xhigh"].includes(chosen[0][1].effort), "model sent with a supported effort");

// refresh reads again and redraws without the note
for (const f of refresh[0].listeners.click) await f();
assert(refreshed === 1, "the kernel was asked to read again");
assert(root.find((n) => n.className === "brain-note").length === 0, "the note is gone after a good read");
"""  # noqa: E501 - embedded JavaScript
)

MEMBERS_CHECK = (
    NODE_STUB
    + r"""
const members = await import("__MEMBERS__");
const chat = await import("__CHAT_MODEL__");
const rec = await import("__RECIPIENTS__");
const threads = await import("__THREADS__");
const orders = await import("__ORDERS__");

assert(members.currentMember("hydrogen") === "gemini" && members.currentMember("claude") === "claude", "one old name");
assert(members.currentMembers(["hydrogen", "gemini", "claude"]).join() === "gemini,claude", "no repeats");
assert(JSON.stringify(members.migrateRecipients({ "thread-1": ["hydrogen"], "thread-2": ["claude", "hydrogen"] })) === '{"thread-1":["gemini"],"thread-2":["claude","gemini"]}', "stored recipients");
assert(JSON.stringify(members.migrateRecipients(null)) === "{}", "nothing stored");

// stored preferences and old events are read as Gemini
assert(threads.defaultRecipients({ id: "thread-1" }, { "thread-1": ["hydrogen"] }).join() === "gemini", "remembered recipients");
assert(threads.defaultRecipients({ id: "t", seat_member: "hydrogen" }, {}).join() === "gemini", "an old seat");
const old = chat.normalize({ type: "chat.message", seq: 3, payload: { id: "C-0001", author: "hydrogen", text: "hi", mentions: ["hydrogen"], to: ["claude", "hydrogen"], queued_for: ["hydrogen"] } });
assert(old.author === "gemini" && old.mentions.join() === "gemini" && old.to.join() === "claude,gemini" && old.queuedFor.join() === "gemini", "an old message");
assert(chat.normalize({ type: "chat.progress", seq: 4, payload: { author: "hydrogen", text: "x" } }).author === "gemini", "old progress");
assert(chat.normalize({ type: "chat.delivered", seq: 5, payload: { member: "hydrogen", upto_seq: 4 } }).member === "gemini", "an old delivery");
assert(chat.memberName("hydrogen") === "Gemini" && chat.memberName("gemini") === "Gemini", "the name shown");

// @Gemini is what is written; @Hydrogen is still understood
assert(rec.textRecipients("@Hydrogen then @Gemini and @Claude").join() === "gemini,claude", "both spellings, one member");
assert(rec.clickRecipient("@Hydrogen hi", threads.recipientState(["claude"]), "claude").text === "@Gemini @Claude hi", "the run is rewritten with the new name");
assert(threads.recipientSummary(threads.recipientState(["gemini"])) === "这条消息会发给：Gemini", "summary");

// the work order shows the cautious model and the user's words
const task = { pin_model: "gpt-6.2-astra", confirm_cautious: true, cautious_reason: "用就用 Astra" };
assert(orders.cautiousLine(task, null) === "谨慎模型：gpt-6.2-astra，依据：用就用 Astra", "the line");
assert(orders.cautiousLine({}, { spec: { routing: task } }) === "谨慎模型：gpt-6.2-astra，依据：用就用 Astra", "from the loaded order");
assert(orders.cautiousLine({ pin_model: "sonnet" }, null) === null, "an ordinary pin shows nothing");
assert(orders.cautiousLine({}, null) === null, "no pin");
"""  # noqa: E501, RUF001 - embedded JavaScript
)


def run_node(tmp_path: Path, source: str) -> None:
    assert NODE is not None
    script = tmp_path / "check.mjs"
    script.write_text(source, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


def uri(name: str) -> str:
    return (JS_DIR / name).as_uri()


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_bar_lists_the_models_the_kernel_read_and_offers_a_refresh(tmp_path: Path) -> None:
    source = MODELS_CHECK.replace("__MODEL__", uri("brains_model.js")).replace(
        "__BAR__", uri("brains.js")
    )
    run_node(tmp_path, source)


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_page_reads_the_old_member_name_and_shows_the_cautious_model(tmp_path: Path) -> None:
    source = (
        MEMBERS_CHECK.replace("__MEMBERS__", uri("members.js"))
        .replace("__CHAT_MODEL__", uri("chat_model.js"))
        .replace("__RECIPIENTS__", uri("recipients_model.js"))
        .replace("__THREADS__", uri("threads_model.js"))
        .replace("__ORDERS__", uri("orders_model.js"))
    )
    run_node(tmp_path, source)


def test_the_page_wires_the_refresh_and_no_member_is_called_hydrogen() -> None:
    api = (JS_DIR / "api.js").read_text(encoding="utf-8")
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert "/project/models:refresh" in api and "refreshModels" in app
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert "@Gemini" in index and "@Hydrogen" not in index and 'id="chip-gemini"' in index
    for name in (
        "chat.js",
        "brains_model.js",
        "threads_model.js",
        "usage_model.js",
        "tasks_model.js",
    ):
        text = (JS_DIR / name).read_text(encoding="utf-8")
        assert "Hydrogen" not in text, name  # "Hydrogen" is a model name, never a member's
