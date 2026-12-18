"""Pure logic of the console's sidebar and panels, run under node (T-044)."""

# ruff: noqa: RUF001, E501

import re
import shutil
import subprocess
from pathlib import Path

import pytest

JS_DIR = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static" / "js"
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


def test_conversation_names_order_and_recipient_defaults(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const t = await mod("threads_model.js");
assert.equal(t.defaultTitle("  hello\\n world  "), "hello world");
assert.equal(t.defaultTitle(""), "新对话");
const long = "一二三四五六七八九十一二三四五六七八九十多出来的";
assert.equal(t.defaultTitle(long), "一二三四五六七八九十一二三四五六七八九十…");
assert.equal([...t.defaultTitle("😀".repeat(25))].length, 21); // code points, not UTF-16 units
const threads = [{ id: "thread-2" }, { id: "thread-10" }, { id: "thread-1" }];
assert.deepEqual(t.orderThreads(threads).map((x) => x.id), ["thread-10", "thread-2", "thread-1"]);
assert.equal(t.commandLabel({ commanding: ["M-0001", "M-0002"] }), "指挥 M-0001、M-0002");
assert.equal(t.commandLabel({ commanding: [] }), null);
assert.match(t.deleteBlockReason({ commanding: ["M-0001"] }, false), /M-0001.*转移/);
assert.match(t.deleteBlockReason({ commanding: [] }, true), /生成/);
assert.equal(t.deleteBlockReason({ commanding: [] }, false), null);
// default recipients: the seat holder, else the last choice in that thread, else Claude
const last = { "thread-2": ["gemini"], "thread-3": ["claude", "gemini"] };
assert.deepEqual(t.defaultRecipients({ id: "thread-2", seat_member: "claude" }, last), ["claude"]);
assert.deepEqual(t.defaultRecipients({ id: "thread-2", seat_member: null }, last), ["gemini"]);
assert.deepEqual(t.defaultRecipients({ id: "thread-3" }, last), ["claude", "gemini"]);
assert.deepEqual(t.defaultRecipients({ id: "thread-9" }, last), ["claude"]);
assert.equal(t.generatingIn([{ status: "answering", thread: "thread-2" }], "thread-2"), true);
assert.equal(t.recipientSummary(t.recipientState(["gemini"])), "这条消息会发给：Gemini");
""",
    )


def test_task_column_sorting_commanders_and_statuses(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("tasks_model.js");
const ms = [{ id: "M-0002" }, { id: "M-0010" }, { id: "M-0001" }];
assert.deepEqual(m.sortMissions(ms).map((x) => x.id), ["M-0010", "M-0002", "M-0001"]);
assert.deepEqual(m.sortMissions(ms, "asc").map((x) => x.id), ["M-0001", "M-0002", "M-0010"]);
assert.equal(m.flipDirection("desc"), "asc");
const threads = [{ id: "thread-2", title: "plan", seat_member: "claude", commanding: ["M-0001"] }];
assert.deepEqual(m.commanderOf({ id: "M-0001" }, threads),
  { text: "Claude · plan", thread: "thread-2", member: "claude" });
// a mission nobody commands says so, and has no conversation to jump to
const nobody = m.commanderOf({ id: "M-0002" }, threads);
assert.equal(nobody.text, "无总指挥");
assert.equal(nobody.thread, null);
assert.equal(nobody.none, true);
const native = m.commanderOf({ id: "M-0002", seat_holder: "codex s1" }, threads);
assert.equal(native.thread, null);
assert.notEqual(native.none, true);
// legacy paused and draft missions are simply "not running" (T-049)
assert.equal(m.MISSION_STATUS_LABELS.active, "进行中");
assert.equal(m.MISSION_STATUS_LABELS.completed, "已完成");
assert.equal(m.MISSION_STATUS_LABELS.paused, "未进行");
assert.equal(m.MISSION_STATUS_LABELS.draft, "未进行");
// the model decides how a mission starts and ends: the page has no lifecycle controls
for (const name of ["lifecycleActions", "cardActions", "lockReason", "rejectionText"]) {
  assert.equal(m[name], undefined, name);
}
""",
    )


def test_the_task_card_only_shows_status_commander_and_the_jump(tmp_path: Path) -> None:
    static = JS_DIR.parent
    panel = (JS_DIR / "mission_panel.js").read_text(encoding="utf-8")
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    api = (JS_DIR / "api.js").read_text(encoding="utf-8")
    cards = (JS_DIR / "cards.js").read_text(encoding="utf-8")
    for label in ("完成", "暂停", "激活", "重新打开"):
        assert f'text: "{label}"' not in panel
    assert "跳到对话" in panel
    assert "ctx.act" not in panel and "runLifecycle" not in app
    assert "lifecycle" not in api and ":pause" not in api
    assert "pause_and_activate" not in cards and '"draft"' not in cards
    assert "action-menu" not in (static / "console.css").read_text(encoding="utf-8")
    # a card with a commander has the jump button; one without has none (no "无总指挥" button)
    assert "if (cmd.thread)" in panel


def test_work_order_classes_filters_lines_and_sorting(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const o = await mod("orders_model.js");
const cls = (status, extra = {}) => o.classOf({ status, ...extra });
for (const s of ["dispatched", "accepted", "running", "verifying", "reported"]) {
  assert.equal(cls(s), "running", s);
}
for (const s of ["submitted", "queued", "waiting_deps", "ready", "paused_quota"]) {
  assert.equal(cls(s), "queued", s);
}
for (const s of ["interrupted", "failed", "rejected", "blocked"]) {
  assert.equal(cls(s), "attention", s);
}
assert.equal(cls("verified"), "done");
assert.equal(cls("verified", { integration: "conflict" }), "attention");
assert.equal(cls("cancelled"), "cancelled");
assert.equal(cls("something_new"), "attention");
const tasks = [
  { id: "T-0002", status: "queued" }, { id: "T-0010", status: "failed" },
  { id: "T-0001", status: "verified" }, { id: "T-0003", status: "cancelled" },
];
assert.deepEqual(o.countByClass(tasks),
  { all: 4, running: 0, queued: 1, done: 1, cancelled: 1, attention: 1 });
assert.deepEqual(o.filterOrders(tasks, "attention").map((t) => t.id), ["T-0010"]);
assert.equal(o.filterOrders(tasks, "all").length, 4);
assert.deepEqual(o.sortOrders(tasks).map((t) => t.id), ["T-0010", "T-0003", "T-0002", "T-0001"]);
assert.deepEqual(o.sortOrders(tasks, "asc").map((t) => t.id), ["T-0001", "T-0002", "T-0003", "T-0010"]);
// the model line: constraints before dispatch, the real model after
assert.equal(o.modelLine({ pin_vendor: "claude", min_tier: null }, { spec: { routing: { max_tier: "low" } } }),
  "claude · 上限 low");
assert.equal(o.modelLine({}, null), "未指定执行器");
assert.equal(o.modelLine({ pin_vendor: "claude", max_tier: "low" }, null), "claude · 上限 low");
assert.equal(o.modelLine({ min_tier: "mid" }, null), "未指定执行器 · 下限 mid");
assert.equal(o.modelLine({ vendor: "claude", model: "haiku", effort: "medium" }, null),
  "claude haiku · medium");
assert.equal(o.modelLine({ vendor: "codex", model: "sol" }, null), "codex sol");
assert.equal(o.reasonLine({ reason: "merge conflict" }), "merge conflict");
assert.equal(o.reasonLine({}), null);
assert.deepEqual(o.orderTags({ branch: "B-01", mission: "M-0001" }, null), ["M-0001"]);
assert.deepEqual(o.orderTags({ branch: "B-01", mission: "M-0001" }, "M-0001"), []);
""",
    )


def test_usage_bars_notes_and_saved_preferences(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const u = await mod("usage_model.js");
const seg = (key, kind, tokens, pct) => ({ key, label: key, kind, tokens, input_tokens: tokens,
  cached_tokens: 0, output_tokens: 0, quota_pct: pct });
const known = { quota_pct_known: true, total_quota_pct: 12, total_tokens: 300, segments: [
  seg("M-0001", "mission", 200, 8), seg("chat", "chat", 100, 4)] };
const bar = u.barLayout(known, ["M-0001"]);
assert.equal(bar.known, true);
// the bar is the token split even when the percentage is known; the % is only text
assert.deepEqual(bar.items.map((i) => Math.round(i.width)), [67, 33]);
assert.equal(bar.headline, "300 token · 周额度 ≈12.0%");
assert.match(bar.items[0].title, /200 token.*≈8\\.0%/);
assert.notEqual(bar.items[0].color, bar.items[1].color);
const unknown = { quota_pct_known: false, total_quota_pct: null, total_tokens: 300, segments: [
  seg("M-0001", "mission", 200, null), seg("chat", "chat", 100, null)] };
const guess = u.barLayout(unknown, ["M-0001"]);
assert.equal(guess.known, false);
assert.equal(guess.headline, "300 token");
assert.match(guess.items[0].title, /未统计/);
assert.equal(Math.round(guess.items[0].width), 67);
assert.equal(u.windowNote({ window_source: "last_7_days" }, "week") !== null, true);
assert.equal(u.windowNote({ window_source: "quota_window" }, "week"), null);
assert.equal(u.windowNote({ window_source: "last_7_days" }, "1d"), null);
assert.match(u.chatNote({ chat_gap: true }), /未统计/);
assert.equal(u.chatNote({ chat_gap: false, chat_measured_from: "2026-01-01T00:00:00Z" }), null);
assert.deepEqual(u.RANGES.map((r) => r.key), ["1d", "3d", "week", "all"]);
assert.deepEqual(u.VENDOR_NAMES, { claude: "Claude", codex: "Codex", agy: "Gemini" });
const naming = seg("title", "title", 97000, null);
assert.notEqual(u.colorOf(naming, []), u.colorOf(seg("chat", "chat", 1, null), []));
assert.match(u.segmentTitle({ ...naming, label: "起名" }), /起名：97,000 token.*不是对话/);
assert.equal(u.DEFAULT_RANGE, "week");

const { createPrefs } = await mod("prefs.js");
const store = new Map();
const storage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) };
const prefs = createPrefs(storage);
assert.equal(prefs.get("orders.sort", "desc"), "desc");
prefs.set("orders.sort", "asc");
assert.equal(createPrefs(storage).get("orders.sort", "desc"), "asc"); // survives a reload
assert.equal(prefs.get("orders.sort", "desc", (v) => v === "desc"), "desc"); // a bad value is ignored
store.set("orchestra.broken", "{not json");
assert.equal(prefs.get("broken", 5), 5);
const blocked = { getItem() { throw new Error("blocked"); }, setItem() { throw new Error("blocked"); } };
assert.equal(createPrefs(blocked).get("x", 1), 1);
createPrefs(blocked).set("x", 2);
assert.equal(createPrefs(null).get("x", 3), 3);
""",
    )


def test_every_element_the_page_script_looks_up_exists_in_the_markup() -> None:
    static = JS_DIR.parent
    html = (static / "index.html").read_text(encoding="utf-8")
    ids = set(re.findall(r'id="([^"]+)"', html))
    for name in ("app.js", "chat.js"):
        source = (JS_DIR / name).read_text(encoding="utf-8")
        wanted = set(re.findall(r'\$\("([^"]+)"\)', source))
        assert wanted <= ids, f"{name} looks up {sorted(wanted - ids)}, which index.html lacks"
    assert 'id="thread-select"' not in html and 'id="mission-select"' not in html


def test_the_conversation_sidebar_collapses_and_remembers_it(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const t = await mod("threads_model.js");
const { createPrefs } = await mod("prefs.js");
const store = new Map();
const storage = { getItem: (k) => store.get(k) ?? null, setItem: (k, v) => store.set(k, v) };
const prefs = createPrefs(storage);
assert.equal(t.loadCollapsed(prefs), false);
assert.equal(t.toggleCollapsed(prefs, false), true);
assert.equal(t.loadCollapsed(createPrefs(storage)), true); // a reload keeps it
assert.equal(t.toggleCollapsed(prefs, true), false);
assert.equal(t.loadCollapsed(createPrefs(storage)), false);
store.set("orchestra.threads.collapsed", '"yes"');
assert.equal(t.loadCollapsed(prefs), false); // a bad value is ignored
assert.equal(t.loadCollapsed(createPrefs(null)), false); // blocked storage: expanded
assert.notEqual(t.collapseButton(true).label, t.collapseButton(false).label);
""",
    )


def test_the_collapse_button_exists_and_the_collapsed_strip_keeps_it() -> None:
    static = JS_DIR.parent
    html = (static / "index.html").read_text(encoding="utf-8")
    css = (static / "console.css").read_text(encoding="utf-8")
    assert 'id="threads-toggle"' in html
    # everything but the head is hidden when collapsed; the toggle is not among the hidden parts
    assert ".app.threads-collapsed .threads > :not(.threads-head)" in css
    assert "#threads-toggle" not in css.split(".app.threads-collapsed .threads > :not")[1][:300]


def test_work_order_cards_cannot_fall_into_the_task_grid() -> None:
    """The live test showed T-0011 wrapped and the pill on the model line: the card also had the
    ``task`` class, a three-column grid made for another list (T-046)."""
    panels = (JS_DIR / "panels.js").read_text(encoding="utf-8")
    assert "class: `order-card${" in panels and "order-card task" not in panels
    css = (JS_DIR.parent / "console.css").read_text(encoding="utf-8")
    assert ".order-card .line1 .id { flex: none; white-space: nowrap; }" in css


def test_selected_text_holds_back_repainting_but_a_text_box_selection_does_not(
    tmp_path: Path,
) -> None:
    run_node(
        tmp_path,
        """
const u = await mod("util.js");
const pick = (text, collapsed = false, count = 1) => {
  globalThis.getSelection = () => ({ isCollapsed: collapsed, rangeCount: count, toString: () => text });
};
globalThis.document = { activeElement: { tagName: "DIV" } };
pick("some words");
assert.equal(u.selectionActive(), true);
pick("", true, 0);
assert.equal(u.selectionActive(), false);
pick("some words");
globalThis.document = { activeElement: { tagName: "TEXTAREA" } };
assert.equal(u.selectionActive(), false); // text typed in the composer is not page text
""",
    )


def test_events_that_close_approvals_take_them_off_the_pending_list(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("approvals_model.js");
const status = { seq: 5, pending_approvals: [{ id: "A-0009" }, { id: "A-0010" }] };
const done = { summary: "", withdrawn: [], closed_approvals: ["A-0009"] };
assert.deepEqual(m.closedApprovalIds("mission.completed", done), ["A-0009"]);
assert.deepEqual(m.closedApprovalIds("approval.resolved", { approval: "A-0010" }), ["A-0010"]);
assert.deepEqual(m.closedApprovalIds("task.failed", { task: "T-1" }), []);
assert.equal(m.changesPendingApprovals("mission.completed", done), true);
assert.equal(m.changesPendingApprovals("approval.resolved", { approval: "A-1" }), true);
assert.equal(m.changesPendingApprovals("task.progress", {}), false);
const after = m.withoutClosedApprovals(status, "mission.completed", done);
assert.deepEqual(after.pending_approvals.map((a) => a.id), ["A-0010"]);
assert.equal(status.pending_approvals.length, 2); // the old object is not changed
assert.equal(m.withoutClosedApprovals(status, "task.failed", {}), status);
assert.equal(m.withoutClosedApprovals(null, "mission.completed", done), null);
""",
    )
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert "changesPendingApprovals(type, payload)" in app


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


def test_a_recipient_picked_on_the_start_page_survives_creating_the_conversation(
    tmp_path: Path,
) -> None:
    """The first message creates the conversation, and switching to it used to reset the picked
    recipients to the default, so a message meant for Gemini went to Claude (T-050)."""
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
let thread = null;
let composer;
composer = createComposer({
  getThread: () => thread,
  resolveThread: async () => {
    thread = "thread-7";
    composer.setRecipients(["claude"]); // what switching to the new conversation does
    return thread;
  },
  onPick: () => {},
});
document.getElementById("chip-gemini").handlers.click[0](); // add Gemini
document.getElementById("chip-claude").handlers.click[0](); // drop Claude
document.getElementById("input").value = "hello there";
await document.getElementById("send-btn").handlers.click[0]();
assert.equal(sent.length, 1);
assert.deepEqual(sent[0].mentions, ["gemini"]);
assert.equal(sent[0].thread, "thread-7");
""",
    )


def test_switching_to_a_conversation_picks_the_brain_that_commands_there(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const t = await mod("threads_model.js");
const last = { "thread-2": ["claude"] };
// the commander wins over the last choice made in that conversation
assert.deepEqual(t.defaultRecipients({ id: "thread-2", seat_member: "gemini" }, last), ["gemini"]);
// no single commander (neither, or both): the choice stays as it was
assert.deepEqual(t.defaultRecipients({ id: "thread-2", seat_member: null }, last), ["claude"]);
assert.deepEqual(t.defaultRecipients({ id: "thread-4" }, {}), ["claude"]);
""",
    )


def test_the_send_button_becomes_stop_while_a_brain_answers(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        FAKE_DOM
        + """
const calls = [];
globalThis.fetch = async (url, init) => {
  calls.push({ url, body: init.body ? JSON.parse(init.body) : null });
  return { ok: true, json: async () => ({}) };
};
const { createComposer } = await mod("chat.js");
const t = await mod("threads_model.js");
const brains = [
  { member: "claude", status: "answering", thread: "thread-2" },
  { member: "gemini", status: "answering", thread: "thread-2" },
  { member: "claude", status: "idle", thread: null },
];
assert.deepEqual(t.answeringMembers(brains, "thread-2"), ["claude", "gemini"]);
assert.deepEqual(t.answeringMembers(brains, "thread-3"), []);
const stopped = [];
const composer = createComposer({
  getThread: () => "thread-2",
  onStop: async (members) => {
    stopped.push(members);
  },
});
const button = document.getElementById("send-btn");
assert.equal(button.textContent, "发送");
composer.setAnswering(["claude", "gemini"]);
assert.equal(button.textContent, "停止");
document.getElementById("input").value = "typed while it answers";
await button.handlers.click[0]();
assert.deepEqual(stopped, [["claude", "gemini"]]); // both are stopped, nothing was sent
assert.equal(calls.length, 0);
assert.equal(document.getElementById("input").value, "typed while it answers"); // text is kept
composer.setAnswering([]);
assert.equal(button.textContent, "发送");
await button.handlers.click[0]();
assert.equal(calls.length, 1); // now it sends
assert.equal(calls[0].body.thread, "thread-2");
""",
    )
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert "api.stopThread(currentThread, members)" in app and "setAnswering" in app
    assert "stopThread" in (JS_DIR / "api.js").read_text(encoding="utf-8")


def test_the_reserve_setting_checks_values_and_describes_what_is_in_force(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("reserve_model.js");
assert.equal(m.parseReserve("10"), 10);
assert.equal(m.parseReserve(" 0 "), 0);
assert.equal(m.parseReserve("50"), 50);
for (const bad of ["", "abc", "-1", "50.5", null, undefined]) assert.equal(m.parseReserve(bad), null);
assert.deepEqual(m.reserveRequest("5", "25"), { five_hour: 5, weekly: 25 });
assert.match(m.reserveRequest("", "25").error, /五小时/);
assert.match(m.reserveRequest("5", "80").error, /周/);
const set = m.reserveSummary({ five_hour: 15, weekly: 5, is_default: false });
assert.ok(set.includes("五小时 15%") && set.includes("周 5%") && set.includes("已调整"));
assert.ok(m.reserveSummary({ five_hour: 10, weekly: 10, is_default: true }).includes("默认值"));
assert.ok(m.reserveSummary(null).includes("读取中"));
""",
    )


def test_the_reserve_control_sits_beside_the_autonomy_select_and_is_wired() -> None:
    html = (JS_DIR.parent / "index.html").read_text(encoding="utf-8")
    assert html.index('id="reserve-btn"') < html.index('id="autonomy-select"')
    for ident in ("reserve-pop", "reserve-five", "reserve-weekly", "reserve-save", "reserve-error"):
        assert f'id="{ident}"' in html
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert "api.setReserve(" in app and "project.reserve_set" in app and "api.reserve()" in app
    api_js = (JS_DIR / "api.js").read_text(encoding="utf-8")
    assert '"/project/reserve"' in api_js


def test_scoreboard_render_data_for_items_none_and_all_done(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("scoreboard_model.js");
// no checklist: nothing to show, whatever the mission carries
assert.equal(m.scoreboardView({ id: "M-0001" }), null);
assert.equal(m.scoreboardView({ id: "M-0001", scoreboard: { items: [], done_count: 0, total: 0 } }), null);
// some items: a tally, one row per item, notes kept, ticks follow `done`
const part = m.scoreboardView({ scoreboard: { done_count: 1, total: 2, items: [
  { id: "s1", title: "parse", done: true, note: null },
  { id: "s2", title: "render", done: false, note: "waits for s1" },
] } });
assert.equal(part.tally, "1 / 2");
assert.equal(part.allDone, false);
assert.deepEqual(part.rows, [
  { id: "s1", title: "parse", done: true, note: "" },
  { id: "s2", title: "render", done: false, note: "waits for s1" },
]);
assert.equal(part.hidden, 0);
// everything ticked
const all = m.scoreboardView({ scoreboard: { done_count: 2, total: 2, items: [
  { id: "s1", title: "a", done: true }, { id: "s2", title: "b", done: true },
] } });
assert.equal(all.tally, "2 / 2");
assert.equal(all.allDone, true);
// a long list shows the first 20 lines and counts the rest
const many = Array.from({ length: 25 }, (_, i) => ({ id: `s${i + 1}`, title: `t${i}`, done: false }));
const long = m.scoreboardView({ scoreboard: { done_count: 0, total: 25, items: many } });
assert.equal(long.rows.length, 20);
assert.equal(long.hidden, 5);
""",
    )


def test_the_task_card_shows_the_checklist_read_only() -> None:
    panel = (JS_DIR / "mission_panel.js").read_text(encoding="utf-8")
    css = (JS_DIR.parent / "console.css").read_text(encoding="utf-8")
    assert "scoreboardView(mission)" in panel and "disabled: true" in panel
    assert "api." not in panel and "fetch(" not in panel  # folding is a view setting only
    assert ".scoreboard-row" in css


UNATTENDED_JS = """
const m = await mod("unattended_model.js");
const base = { approval: "A-1", tickets: ["T-1", "T-2"], ticket_count: 2, budget_pct: 20, ends_at: "2026-12-11T07:00:00+00:00" };
"""


def test_unattended_state_label_buttons_and_facts_follow_the_run(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        UNATTENDED_JS
        + """
assert.equal(m.runState(null), "none");
const cases = [
  [null, "未计划", []],
  [{ ...base, status: "planned", approved: false }, "待批准", []],
  [{ ...base, status: "planned", approved: true }, "已批准待开始", ["start", "budget"]],
  [{ ...base, status: "active", approved: true }, "运行中", ["end", "budget"]],
  [{ ...base, status: "ended", approved: true }, "已结束", []],
];
for (const [view, label, buttons] of cases) {
  const model = m.panelModel(view);
  assert.equal(model.label, label);
  assert.deepEqual(model.buttons, buttons);
}
const planned = m.panelModel({ ...base, status: "planned", approved: false });
assert.ok(planned.facts[0].includes("2") && planned.facts.some((f) => f.includes("20%")) && planned.facts.some((f) => f.includes("结束")));
assert.ok(!planned.facts.some((f) => f.includes("搁置")));
assert.equal(planned.deferred, null);
""",
    )


def test_unattended_deferred_list_while_running_and_summary_after_the_end(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        UNATTENDED_JS
        + """
const none = m.panelModel({ ...base, status: "active", approved: true });
assert.deepEqual(none.deferred, []);
assert.ok(none.facts.includes("搁置 0 条"));
const rows = [
  { at: "2026-12-11T03:00:00+00:00", kind: "needs_approval", task: "T-1", subject: "合并到主线", reason: "红线" },
  { at: null, kind: "budget", task: "T-2", subject: "", reason: "预算已用完" },
];
const running = m.panelModel({ ...base, status: "active", approved: true, deferred: rows });
assert.equal(running.deferred.length, 2);
assert.equal(running.deferred[0].subject, "合并到主线");
assert.equal(running.deferred[0].reason, "红线");
assert.ok(running.deferred[0].at.length > 0);
assert.equal(running.deferred[1].subject, "T-2");
assert.equal(running.deferred[1].at, "");
const ended = m.panelModel({ ...base, status: "ended", approved: true, deferred: rows, end_reason: "expired" });
assert.equal(ended.deferred, null);
assert.ok(ended.summary.includes("2 条") && ended.summary.includes("到了结束时间"));
assert.ok(m.panelModel({ ...base, status: "ended", approved: true }).summary.includes("0 条"));
""",
    )


def test_unattended_budget_input_accepts_only_whole_numbers_from_0_to_50(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("unattended_model.js");
for (const [text, value] of [["0", 0], [" 20 ", 20], ["50", 50]]) assert.equal(m.parseBudget(text), value);
for (const bad of ["", "abc", "-1", "51", "12.5", "1e1", null, undefined]) assert.equal(m.parseBudget(bad), null);
assert.deepEqual(m.budgetRequest("30"), { op: "budget", budget_pct: 30, reason: "用户在控制台修改" });
assert.match(m.budgetRequest("7.5").error, /0 到 50/);
""",
    )


def test_night_plan_card_shows_its_parts(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        UNATTENDED_JS
        + """
const view = { ...base, status: "planned", approved: false };
const plan = m.planCard({ id: "A-1", kind: "night_plan" }, view);
assert.deepEqual(plan.tickets, ["T-1", "T-2"]);
assert.deepEqual(plan.drafts, []);
assert.equal(plan.budget, "20%");
assert.ok(plan.endsAt.length > 0);
assert.equal(m.planCard({ id: "A-9", kind: "night_plan" }, view), null);
assert.equal(m.planCard({ id: "A-1" }, null), null);
""",
    )


def test_night_plan_card_is_one_tick_box_per_draft_and_two_lines(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        UNATTENDED_JS
        + """
const drafts = [
  { index: 0, title: "写 A 模块", vendor: "agy", state: "pending", task: null },
  { index: 1, title: "写 B 模块", vendor: null, state: "pending", task: null },
  { index: 2, title: "写 C 模块", vendor: "codex", state: "pending", task: null },
];
const view = { ...base, tickets: [], ticket_count: 0, drafts, status: "planned", approved: false };
const plan = m.planCard({ id: "A-1", kind: "night_plan" }, view);
assert.deepEqual(plan.drafts, [
  { index: 0, title: "写 A 模块", vendor: "agy" },
  { index: 1, title: "写 B 模块", vendor: "" },
  { index: 2, title: "写 C 模块", vendor: "codex" },
]);
assert.equal(plan.budget, "20%");
// the ticks the user left decide `selected`, in plan order; unticking one drops it
assert.deepEqual(m.selectedDrafts(plan, new Set([2, 0, 1])), [0, 1, 2]);
assert.deepEqual(m.selectedDrafts(plan, new Set([2, 0])), [0, 2]);
assert.deepEqual(m.selectedDrafts(plan, new Set()), []);
// the kernel's clock is shown with its zone
assert.match(m.kernelNowText("2026-12-10T12:50:00+00:00"), /^[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2} [(]UTC[+-][0-9]{2}:[0-9]{2}[)]$/);
assert.equal(m.kernelNowText(null), "");
""",
    )


def test_a_plan_with_drafts_has_no_start_button_and_shows_the_kernel_time(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        UNATTENDED_JS
        + """
const drafts = [{ index: 0, title: "a", vendor: null, state: "pending", task: null }];
const withDrafts = { ...base, drafts, tickets: [], ticket_count: 0, status: "planned", approved: true };
assert.deepEqual(m.panelModel(withDrafts).buttons, ["budget"]); // the kernel starts it itself
const legacy = { ...base, status: "planned", approved: true };
assert.deepEqual(m.panelModel(legacy).buttons, ["start", "budget"]);
const model = m.panelModel(withDrafts, "2026-12-10T12:50:00+00:00");
assert.ok(model.facts.some((f) => f.startsWith("内核现在 ")));
assert.ok(model.facts.includes("工单 1 个"));
assert.ok(!m.panelModel(withDrafts).facts.some((f) => f.startsWith("内核现在")));
""",
    )


def test_the_unattended_section_is_gone_but_night_plan_cards_remain() -> None:
    html = (JS_DIR.parent / "index.html").read_text(encoding="utf-8")
    assert "unattended" not in html
    assert not (JS_DIR / "unattended_panel.js").exists()
    assert "unattended_panel" not in (JS_DIR / "app.js").read_text(encoding="utf-8")
    api_js = (JS_DIR / "api.js").read_text(encoding="utf-8")
    assert '"/project/unattended"' in api_js  # the kernel side and the card's calls stay
    cards = (JS_DIR / "cards.js").read_text(encoding="utf-8")
    assert "nightBody" in cards and "night_budget" not in cards
    assert 'type: "checkbox"' in cards and "selectedDrafts" in cards  # one tick box per draft
    assert "selected" in api_js
    assert "unattended" in (JS_DIR / "app.js").read_text(encoding="utf-8")  # the card's context
    css = (JS_DIR.parent / "console.css").read_text(encoding="utf-8")
    assert "unattended" not in css
    model = (JS_DIR / "layout_model.js").read_text(encoding="utf-8")
    assert 'PANEL_KEYS = ["missions", "orders", "quota"]' in model


def test_the_usage_panel_has_no_caption_line_and_titles_its_estimate() -> None:
    panel = (JS_DIR / "usage_panel.js").read_text(encoding="utf-8")
    model = (JS_DIR / "usage_model.js").read_text(encoding="utf-8")
    assert "UNIT_TEXT" not in panel and "UNIT_TEXT" not in model
    assert "按账户额度读数换算的估算值" in panel
