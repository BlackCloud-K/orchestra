"""Static checks of the console page (T-032): references, safety scans and a syntax check.

The page has no build step, so these scans stand in for a compiler: every local file the page
names exists, nothing assigns HTML except the one sanctioned bridge, and nothing reaches the
network except through the kernel's own origin.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
MODULES = sorted(JS_DIR.glob("*.js"))
INDEX = STATIC / "index.html"
BRIDGE = "render_bridge.js"
NODE = shutil.which("node")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_the_page_has_modules() -> None:
    assert {m.name for m in MODULES} >= {"app.js", "api.js", "stream.js", BRIDGE}


def test_index_references_existing_local_files() -> None:
    html = read(INDEX)
    refs = re.findall(r'(?:src|href)="([^"#]+)"', html)
    assert refs, "index.html should load the stylesheet and the app module"
    for ref in refs:
        assert not re.match(r"^[a-z]+:|^//", ref), f"{ref} is not a local file"
        assert (STATIC / ref).is_file(), f"index.html names {ref}, which does not exist"


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_static_imports_resolve(module: Path) -> None:
    for spec in re.findall(r'^\s*(?:import|export)\b[^;]*?from\s+"([^"]+)"', read(module), re.M):
        assert spec.startswith("."), f"{module.name}: {spec} is not a relative import"
        assert (module.parent / spec).resolve().is_file(), f"{module.name} imports missing {spec}"


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_html_is_only_assigned_in_the_bridge(module: Path) -> None:
    source = read(module)
    for forbidden in ("outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"):
        assert forbidden not in source, f"{module.name} uses {forbidden}"
    assignments = re.findall(r"innerHTML\s*=[^=]", source)
    if module.name != BRIDGE:
        assert not assignments, f"{module.name} assigns innerHTML; use setRich() or textContent"
        return
    # The bridge assigns exactly once, and only the value renderMarkdown returned.
    assert len(assignments) == 1
    assert re.search(r"html\s*=\s*renderer\.renderMarkdown\(", source)
    assert re.search(r"\.innerHTML\s*=\s*html;", source)


def test_no_external_urls_or_persistent_token_storage() -> None:
    files = [INDEX, STATIC / "console.css", *MODULES]
    for path in files:
        source = read(path)
        assert not re.search(r"https?://", source), f"{path.name} names an external URL"
        assert not re.search(r"""["'(]//[a-z]""", source), f"{path.name} has a protocol-less URL"
        if path.name != "prefs.js":  # the one place for UI preferences (T-044), never the token
            assert "localStorage" not in source, f"{path.name} must not use localStorage (token)"
        assert "location.search" not in source, f"{path.name} reads the URL query"


def test_preferences_module_does_not_touch_the_token() -> None:
    source = read(JS_DIR / "prefs.js")
    assert "token" not in source.lower().replace("never used for the access token", "")
    assert "sessionStorage" not in source


def test_token_is_never_logged() -> None:
    for path in MODULES:
        for line in read(path).splitlines():
            if "console." in line:
                assert "token" not in line.lower(), f"{path.name} may log the token: {line}"


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_modules_pass_a_node_syntax_check(module: Path) -> None:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a repository file
        [NODE, "--check", str(module)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr


PURE_MODULE_CHECK = r"""
import { createSseParser } from "__SSE__";
import { createChatModel, buildTimeline, readAllHistory } from "__MODEL__";
const assert = (c, m) => { if (!c) throw new Error(m); };

const p = createSseParser();
let frames = p.push('id: 5\nevent: chat.message\ndata: {"a"');
assert(frames.length === 0, "partial frame must wait");
frames = p.push(': 1}\n\n: ping\n\nid: 6\r\ndata: x\r\ndata: y\r\n\r\n');
assert(frames.length === 3, "expected 3 frames, got " + frames.length);
assert(frames[0].id === "5" && frames[0].event === "chat.message", "frame 0");
assert(frames[0].data === '{"a": 1}', "frame 0 data");
assert(frames[1].comment === "ping", "ping");
assert(frames[2].data === "x\ny", "multi-line data");

const env = (seq, type, payload) => ({ seq, type, ts: "2026-12-09T10:00:00+00:00", payload });
const msg = (seq, author, extra) => env(seq, "chat.message", {
  id: "C-" + seq, author, text: "t" + seq, mentions: [], both: null, attachments: [],
  round: 1, kind: "message", sealed: false, report: null, queued_for: [], ...extra });
const m = createChatModel();
assert(m.apply(msg(3, "claude")), "new message applies");
assert(m.apply(msg(3, "claude")) === null, "same seq is ignored");
assert(m.apply(msg(2, "user")), "out-of-order message applies");
assert(m.items.map((i) => i.seq).join() === "2,3", "items stay in seq order");
m.apply(env(4, "chat.progress", { round: 2, author: "gemini", text: "working" }));
assert(m.typing().has("gemini"), "progress without an answer means typing");
m.apply(msg(5, "gemini", { round: 2, sealed: true }));
assert(!m.typing().has("gemini"), "an answer ends typing");
let tl = buildTimeline(m);
assert(tl.at(-1).parts.at(-1).kind === "sealed", "sealed until revealed");
m.apply(env(6, "chat.revealed", { round: 2 }));
tl = buildTimeline(m);
assert(tl.at(-1).parts.at(-1).kind === "message", "revealed after chat.revealed");
assert(m.apply({ not: "chat" }) === null, "unknown shape ignored");
assert(m.apply(env(7, "task.failed", {})) === null, "non-chat event ignored");
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_sse_parser_and_chat_model_under_node(tmp_path: Path) -> None:
    """Run the pure modules (no DOM): frame splitting across chunks, de-duplication, sealing."""
    script = tmp_path / "check.mjs"
    script.write_text(
        PURE_MODULE_CHECK.replace("__SSE__", (JS_DIR / "sse.js").as_uri()).replace(
            "__MODEL__", (JS_DIR / "chat_model.js").as_uri()
        ),
        encoding="utf-8",
    )
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


def test_the_page_loads_the_render_libraries_before_the_app_module() -> None:
    html = read(INDEX)
    libraries = [
        "vendor/markdown-it.min.js",
        "vendor/highlight/highlight.min.js",
        "vendor/katex/katex.min.js",
        "vendor/texmath.js",
        "vendor/purify.min.js",
    ]
    app = html.index('type="module" src="js/app.js"')
    positions = [html.index(f'<script src="{name}">') for name in libraries]
    assert positions == sorted(positions) and positions[-1] < app
    for name in libraries:
        assert (STATIC / name).is_file()
    for sheet in ("vendor/highlight/github.min.css", "vendor/katex/katex.min.css"):
        assert f'href="{sheet}"' in html and (STATIC / sheet).is_file()


BRIDGE_CHECK = r"""
import { loadRenderer, setRich, hasRenderer } from "__BRIDGE__";
import { historyEntries, normalize } from "__MODEL__";
const assert = (c, m) => { if (!c) throw new Error(m); };

// without the libraries the bridge falls back to plain text and never throws
assert((await loadRenderer()) === false, "no libraries: renderer must be absent");
assert(!hasRenderer(), "hasRenderer");
const node = { textContent: "", innerHTML: "" };
setRich(node, "**bold** <b>x</b>", null);
assert(node.textContent === "**bold** <b>x</b>" && node.innerHTML === "", "plain text fallback");

const body = {
  messages: [{ seq: 2, id: "C-0001", author: "user", text: "hi", kind: "message", round: 1,
               waiting_for: ["claude"] }],
  progress: [{ seq: 3, round: 1, author: "claude", text: "working" }],
  revealed: [1],
};
const types = historyEntries(body).map((e) => normalize(e)?.type);
assert(types.join() === "message,progress,revealed", "history tagging: " + types.join());
assert(normalize(historyEntries(body)[0]).queuedFor.join() === "claude", "waiting_for");
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_bridge_falls_back_to_plain_text_and_history_is_tagged(tmp_path: Path) -> None:
    script = tmp_path / "bridge.mjs"
    script.write_text(
        BRIDGE_CHECK.replace("__BRIDGE__", (JS_DIR / BRIDGE).as_uri()).replace(
            "__MODEL__", (JS_DIR / "chat_model.js").as_uri()
        ),
        encoding="utf-8",
    )
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


DESKTOP_BRIDGE_CHECK = """
import assert from "node:assert/strict";
const target = new EventTarget();
globalThis.window = Object.assign(target, {
  location: { search: "?desktop=1" },
  sessionStorage: { getItem: () => null, setItem: () => {} },
});
// pywebview adds its object only after the page's scripts have started.
setTimeout(() => {
  window.pywebview = { api: { get_token: async () => "tok-desktop" } };
  window.dispatchEvent(new Event("pywebviewready"));
}, 100);
const { findToken } = await import("__API__");
assert.equal(await findToken(), "tok-desktop");
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_desktop_page_waits_for_the_bridge_that_arrives_after_it_starts(
    tmp_path: Path,
) -> None:
    script = tmp_path / "desktop_token.mjs"
    script.write_text(
        DESKTOP_BRIDGE_CHECK.replace("__API__", (JS_DIR / "api.js").as_uri()), encoding="utf-8"
    )
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


RECIPIENTS_CHECK = """
import assert from "node:assert/strict";
const { pickRecipient, recipientState } = await import("__MODEL__");
const show = (s) => ({ mentions: [...s.mentions].sort(), both: s.both });
let s = recipientState(["claude"]);
s = pickRecipient(s, "claude"); // the last one cannot be switched off
assert.deepEqual(show(s), { mentions: ["claude"], both: false });
s = pickRecipient(s, "gemini"); // picking the other brain is both answer
assert.deepEqual(show(s), { mentions: ["claude", "gemini"], both: true });
s = pickRecipient(s, "claude"); // dropping one turns both answer off
assert.deepEqual(show(s), { mentions: ["gemini"], both: false });
s = pickRecipient(s, "both"); // both answer takes every brain, not Gemini alone
assert.deepEqual(show(s), { mentions: ["claude", "codex", "gemini"], both: true });
s = pickRecipient(s, "both"); // and off again goes back to the one picked before
assert.deepEqual(show(s), { mentions: ["gemini"], both: false });
s = pickRecipient(s, "gemini");
assert.deepEqual(show(s), { mentions: ["gemini"], both: false });
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_both_answer_and_the_brain_switches_always_agree(tmp_path: Path) -> None:
    script = tmp_path / "recipients.mjs"
    script.write_text(
        RECIPIENTS_CHECK.replace("__MODEL__", (JS_DIR / "threads_model.js").as_uri()),
        encoding="utf-8",
    )
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


NEAR_BOTTOM_CHECK = r"""
import { isNearBottom } from "__MODEL__";
const assert = (c, m) => { if (!c) throw new Error(m); };
const box = (top, h = 1000, view = 400) =>
  ({ scrollHeight: h, scrollTop: top, clientHeight: view });
assert(isNearBottom(box(600)), "exactly at the bottom");
assert(isNearBottom(box(530)), "within the threshold");
assert(!isNearBottom(box(500)), "scrolled up past the threshold");
assert(!isNearBottom(box(0)), "at the top");
assert(isNearBottom({ scrollHeight: 0, scrollTop: 0, clientHeight: 0 }), "empty list follows");
assert(isNearBottom(box(0, 300, 400)), "content shorter than the box");
assert(!isNearBottom(box(500), 50) && isNearBottom(box(500), 101), "custom threshold");
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_at_bottom_decision_for_following_new_messages(tmp_path: Path) -> None:
    script = tmp_path / "near_bottom.mjs"
    script.write_text(
        NEAR_BOTTOM_CHECK.replace("__MODEL__", (JS_DIR / "chat_model.js").as_uri()),
        encoding="utf-8",
    )
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


def test_the_page_keeps_its_own_height_and_scrolls_inside_the_columns() -> None:
    css = read(STATIC / "console.css")
    assert re.search(r"html, body \{[^}]*overflow: hidden", css)
    app = re.search(r"\.app \{[^}]*\}", css)
    assert app is not None
    assert "height: 100dvh" in app.group(0) and "overflow: hidden" in app.group(0)
    assert "minmax(0, 1fr)" in app.group(0)  # the chat row may shrink below its content
    assert re.search(r"\.messages \{[^}]*overflow-y: auto", css)
    assert re.search(r"\.composer \{[^}]*flex: none", css)
    assert re.search(r"\.side \{[^}]*overflow-y: auto", css)


def test_markdown_tables_are_styled_for_the_class_the_chat_uses() -> None:
    css = read(STATIC / "render.css")
    assert 'class: "md"' in read(JS_DIR / "chat.js") or 'richDiv("md"' in read(JS_DIR / "chat.js")
    assert ".md table" in css and ".md th" in css and ".md td" in css
    assert re.search(
        r"\.md th,\s*\n\s*\.md td \{[^}]*border: 1px solid var\(--table-border, var\(--border", css
    )
    assert "overflow-x: auto" in css


def test_the_page_has_a_jump_button_and_a_quota_refresh_button() -> None:
    html = read(INDEX)
    for element_id in ("jump-latest", "jump-count", "quota-refresh"):
        assert f'id="{element_id}"' in html
    app = read(JS_DIR / "app.js")
    assert '$("quota-refresh").addEventListener("click"' in app
    assert "quotaPoller.start(" in app
    poll_js = read(JS_DIR / "quota_poll.js")
    assert "QUOTA_REFRESH_MS = 60000" in poll_js
