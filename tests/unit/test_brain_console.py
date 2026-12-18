"""The brain selectors of the console page (T-034): the pure model and the bar's behaviour under
node with a stub DOM, and the page's wiring."""

import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
NODE = shutil.which("node")

MODEL_CHECK = r"""
import { statusText, statusTitle, needsConfirm, optionsFor, signature } from "__MODEL__";
const assert = (c, m) => { if (!c) throw new Error(m); };

assert(statusText({ status: "answering" }) === "生成中", "answering");
assert(statusText({ status: "starting" }) === "启动中", "starting");
assert(statusText({ status: "error" }) === "出错", "error");
assert(statusText({ status: "idle" }) === "", "idle shows nothing");
assert(statusText(null) === "", "no brain");
assert(statusTitle({ status: "error", error: "no CLI" }) === "no CLI", "error text is the title");
const waiting = { status: "idle", model: "sonnet", effort: "low", running: { model: "opus", effort: "high" } };
assert(statusTitle(waiting).includes("下一轮"), "a change that waits says so");
assert(statusTitle({ status: "idle", running: null }) === "", "nothing to say");
assert(needsConfirm({ cache_warning: true }) && !needsConfirm({ cache_warning: false }) && !needsConfirm(null), "confirm");
assert(optionsFor(["a", "b"], "b").join() === "a,b", "whitelist as is");
assert(optionsFor(["a", "b"], "z").join() === "z,a,b", "a current value off the list stays visible");
assert(optionsFor(undefined, "z").join() === "z", "no list");
const one = { member: "claude", model: "opus", effort: "high", models: ["opus"], efforts: ["high"], status: "idle", error: null, running: null, cache_warning: true };
assert(signature([one]) === signature([{ ...one }]), "same view, same signature");
assert(signature([one]) !== signature([{ ...one, status: "answering" }]), "state changes it");
assert(signature([one]) !== signature([{ ...one, model: "sonnet" }]), "choice changes it");
"""  # noqa: E501 - embedded JavaScript

BAR_CHECK = r"""
class Node {
  constructor(tag) { this.tag = tag; this.children = []; this.listeners = {}; this.attrs = {}; this.dataset = {}; this.value = ""; this.hidden = false; this.textContent = ""; this.className = ""; }
  get firstChild() { return this.children[0] || null; }
  appendChild(c) { this.children.push(c); return c; }
  removeChild(c) { this.children = this.children.filter((x) => x !== c); }
  setAttribute(k, v) { this.attrs[k] = v; if (k === "value") this.value = v; if (k === "selected") this.selected = true; }
  addEventListener(t, f) { (this.listeners[t] ||= []).push(f); }
  contains() { return false; }
  find(pred, out = []) { if (pred(this)) out.push(this); for (const c of this.children) if (c.find) c.find(pred, out); return out; }
}
globalThis.document = {
  createElement: (t) => new Node(t),
  createTextNode: (t) => { const n = new Node("#text"); n.textContent = t; return n; },
  activeElement: null,
};
const { createBrainBar } = await import("__BAR__");
const assert = (c, m) => { if (!c) throw new Error(m); };

const view = (over = {}) => ({ brains: [
  { member: "claude", vendor: "claude", model: "opus", effort: "high", models: ["opus", "sonnet"], efforts: ["low", "high"], status: "idle", session_id: "s", running: null, error: null, cache_warning: true, ...over },
  { member: "gemini", vendor: "agy", model: "gemini", effort: "medium", models: ["gemini"], efforts: ["medium"], status: "idle", session_id: null, running: null, error: null, cache_warning: false },
] });
const selects = (root) => root.find((n) => n.tag === "select");
const pick = async (select, value) => { select.value = value; for (const f of select.listeners.change) await f(); };

let current = view();
const chosen = [];
const failures = [];
let answer = true;
const asked = [];
const root = new Node("span");
const bar = createBrainBar(root, {
  load: async () => current,
  choose: async (member, choice) => { chosen.push([member, choice]); },
  confirm: (text) => { asked.push(text); return answer; },
  onFailure: (err) => failures.push(String(err.message || err)),
});

await bar.refresh();
assert(root.hidden === false, "shown once the kernel answers");
assert(selects(root).length === 4, "two selects per brain");
assert(root.find((n) => n.className === "brain-name").map((n) => n.textContent).join() === "Claude,Gemini", "names");

// a change that may lose the cache asks first; no declines it
answer = false;
await pick(selects(root)[0], "sonnet");
assert(asked.length === 1 && asked[0].includes("缓存"), "asked about the cache");
assert(chosen.length === 0, "declined: nothing sent");
assert(selects(root)[0].value === "opus", "declined: the select goes back");

// yes sends the model with the current effort
answer = true;
await pick(selects(root)[0], "sonnet");
assert(chosen.length === 1 && chosen[0][0] === "claude" && chosen[0][1].model === "sonnet" && chosen[0][1].effort === "high", "model sent");
await pick(selects(root)[1], "low");
assert(chosen[1][1].model === "opus" && chosen[1][1].effort === "low", "effort sent with the current model");

// Gemini's change asks nothing
asked.length = 0;
await pick(selects(root)[3], "medium");
assert(asked.length === 0 && chosen[2][0] === "gemini", "no cache to lose, no question");

// the state shows next to the select
current = view({ status: "answering" });
await bar.refresh();
const pills = root.find((n) => String(n.className).includes("brain-status"));
assert(pills.length === 1 && pills[0].textContent === "生成中", "answering shown");

// a refusal is shown and the select goes back
const failing = createBrainBar(root, {
  load: async () => view({ cache_warning: false }),
  choose: async () => { throw new Error("model not allowed"); },
  confirm: () => true,
  onFailure: (err) => failures.push(String(err.message)),
});
await failing.refresh();
await pick(selects(root)[0], "sonnet");
assert(failures.includes("model not allowed"), "the kernel's reason is shown");
// the bar is drawn again after the refusal (T-077): the chosen option is the current model
const kept = selects(root)[0].find((n) => n.tag === "option" && "selected" in n.attrs);
assert(kept.length === 1 && kept[0].attrs.value === "opus", "refused: back to the current value");

// no brains hosted: the bar hides
const none = createBrainBar(root, { load: async () => null, choose: async () => {}, confirm: () => true, onFailure: () => {} });
await none.refresh();
assert(root.hidden === true, "hidden when the kernel hosts no brains");
"""  # noqa: E501 - embedded JavaScript


PER_THREAD_CHECK = r"""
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
const model = await import("__MODEL__");
const { createBrainBar } = await import("__BAR__");
const assert = (c, m) => { if (!c) throw new Error(m); };

// the start page: defaults with what was chosen there laid over them
const base = [{ member: "claude", model: "opus", effort: "high", cache_warning: true, running: { model: "x", effort: "y" } }];
const shownOnStart = model.withPending(base, { claude: { model: "sonnet", effort: "low" } })[0];
assert(shownOnStart.model === "sonnet" && shownOnStart.overridden && !shownOnStart.cache_warning && shownOnStart.running === null, "pending laid over");
assert(model.withPending(base, {})[0].overridden !== true, "nothing pending: the default");
// the signature follows the conversation and its own setting
const own = { ...base[0], overridden: true };
assert(model.signature(base, "thread-1") !== model.signature(base, "thread-2"), "scope changes it");
assert(model.signature(base, "t") !== model.signature([own], "t"), "override changes it");
assert(model.overrideTitle({ default_model: "opus", default_effort: "high" }).includes("opus"), "title names the default");

const brain = (over) => ({ member: "claude", vendor: "claude", model: "sonnet", effort: "low", models: ["opus", "sonnet"], efforts: ["low", "high"], status: "idle", running: null, error: null, cache_warning: false, overridden: true, default_model: "opus", default_effort: "high", ...over });
const calls = [];
let current = { thread: "thread-2", brains: [brain({})] };
const root = new Node("span");
const bar = createBrainBar(root, {
  load: async () => current,
  choose: async () => {},
  confirm: () => true,
  onFailure: (e) => calls.push(["fail", String(e.message)]),
  restore: async (m) => { calls.push(["restore", m]); current = { thread: "thread-2", brains: [brain({ overridden: false, model: "opus", effort: "high" })] }; },
  makeDefault: async (m, c) => { calls.push(["default", m, c.model, c.effort]); },
  startPage: () => false,
});
await bar.refresh();
const buttons = (cls) => root.find((n) => n.tag === "button" && n.className === cls);
assert(buttons("brain-restore").length === 1 && buttons("brain-default").length === 1, "marks shown for an own setting");
await buttons("brain-default")[0].listeners.click[0]();
assert(calls[0].join() === "default,claude,sonnet,low", "the current setting becomes the default");
await buttons("brain-restore")[0].listeners.click[0]();
assert(calls.some((c) => c[0] === "restore"), "restore asked");
assert(buttons("brain-restore").length === 0, "after restoring no mark is shown");
"""  # noqa: E501 - embedded JavaScript


def run_node(tmp_path: Path, source: str) -> None:
    assert NODE is not None
    script = tmp_path / "check.mjs"
    script.write_text(source, encoding="utf-8")
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_brain_model_under_node(tmp_path: Path) -> None:
    run_node(tmp_path, MODEL_CHECK.replace("__MODEL__", (JS_DIR / "brains_model.js").as_uri()))


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_brain_bar_asks_before_losing_a_cache_and_shows_refusals(tmp_path: Path) -> None:
    run_node(tmp_path, BAR_CHECK.replace("__BAR__", (JS_DIR / "brains.js").as_uri()))


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_bar_follows_the_conversation_and_offers_restore_and_default(tmp_path: Path) -> None:
    source = PER_THREAD_CHECK.replace("__MODEL__", (JS_DIR / "brains_model.js").as_uri()).replace(
        "__BAR__", (JS_DIR / "brains.js").as_uri()
    )
    run_node(tmp_path, source)


def test_the_page_has_the_bar_and_the_app_loads_it() -> None:
    index = (STATIC / "index.html").read_text(encoding="utf-8")
    assert 'id="brain-bar"' in index
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    api = (JS_DIR / "api.js").read_text(encoding="utf-8")
    assert 'from "./brains.js"' in app and "createBrainBar" in app
    assert '"/brains"' in api and "`/brains/${" in api
    css = (STATIC / "console.css").read_text(encoding="utf-8")
    assert ".brain-bar" in css and ".brain-status" in css
