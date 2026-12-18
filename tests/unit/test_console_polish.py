"""T-074 console polish: failure marks, order card look, resizable columns and sections."""

# ruff: noqa: E501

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


@needs_node
def test_a_failure_can_be_marked_as_seen_and_comes_back_when_it_happens_again(
    tmp_path: Path,
) -> None:
    run_node(
        tmp_path,
        """
const a = await mod("ack_model.js");
const t1 = { id: "T-0001", status: "failed", reason: "tests red" };
const t2 = { id: "T-0002", status: "blocked", reason: null };
let acks = {};
assert.deepEqual(a.unseen([t1, t2], acks).map((t) => t.id), ["T-0001", "T-0002"]);
acks = a.acknowledge(acks, t1, 10);
assert.deepEqual(a.unseen([t1, t2], acks).map((t) => t.id), ["T-0002"]);
// all at once
acks = a.acknowledgeAll({}, [t1, t2], 10);
assert.deepEqual(a.unseen([t1, t2], acks), []);
// events at or before the mark change nothing; a retry or a new failure after it ends the mark
assert.equal(a.afterEvent(acks, "task.failed", "T-0001", 10), acks);
assert.equal(a.afterEvent(acks, "task.progress", "T-0001", 11), acks);
assert.equal(a.afterEvent(acks, "task.dispatched", "T-0009", 11), acks);
let after = a.afterEvent(acks, "task.dispatched", "T-0001", 11);
assert.deepEqual(a.unseen([t1], after).map((t) => t.id), ["T-0001"]);
assert.ok(after["T-0002"]); // others untouched
after = a.afterEvent(acks, "task.failed", "T-0001", 12);
assert.equal(after["T-0001"], undefined);
// a different failure (events missed while closed) shows again
assert.equal(a.isAcknowledged(acks, { ...t1, reason: "other" }), false);
assert.equal(a.isAcknowledged(acks, { ...t1, status: "interrupted" }), false);
// marks of orders that no longer need attention are dropped; unknown orders are kept
const pruned = a.prune(acks, ["T-0002"], ["T-0001", "T-0002"]);
assert.deepEqual(Object.keys(pruned), ["T-0002"]);
assert.equal(a.prune(acks, [], ["T-0007"]), acks);
// stored data is validated; marks are per project
assert.deepEqual(a.cleanAcks({ x: 1, "T-1": { status: "failed", seq: 3 } }), {
  "T-1": { status: "failed", reason: null, seq: 3 },
});
assert.deepEqual(a.cleanAcks("junk"), {});
assert.notEqual(a.ackKey("one"), a.ackKey("two"));
""",
    )


@needs_node
def test_acks_are_kept_per_project_in_prefs(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const a = await mod("ack_model.js");
const { createPrefs } = await mod("prefs.js");
const data = {};
const storage = { getItem: (k) => (k in data ? data[k] : null), setItem: (k, v) => { data[k] = v; } };
const prefs = createPrefs(storage);
const task = { id: "T-0001", status: "failed", reason: null };
prefs.set(a.ackKey("proj-a"), a.acknowledge({}, task, 5));
const again = createPrefs(storage); // a restart
assert.ok(a.isAcknowledged(a.cleanAcks(again.get(a.ackKey("proj-a"), {})), task));
assert.equal(a.isAcknowledged(a.cleanAcks(again.get(a.ackKey("proj-b"), {})), task), false);
""",
    )


@needs_node
def test_only_cancelled_orders_fade_and_an_old_decision_gets_a_label(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const o = await mod("orders_model.js");
assert.equal(o.isFaded({ status: "cancelled", superseded: true }), true);
assert.equal(o.isFaded({ status: "verified", superseded: true }), false);
assert.equal(o.oldDecisionTag({ superseded: false }, null), null);
const tag = o.oldDecisionTag({ superseded: true }, { spec: { from_decision: { id: "D-0003", version: 2 } } });
assert.equal(tag.label, "旧决策");
assert.ok(tag.title.includes("D-0003") && tag.title.includes("2"));
assert.ok(o.oldDecisionTag({ superseded: true }, null).title.length > 0);
""",
    )


@needs_node
def test_column_widths_stay_in_range_and_leave_the_chat_its_room(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const l = await mod("layout_model.js");
assert.deepEqual(l.effectiveWidths({}, 1600), { threads: 240, side: 344 });
assert.deepEqual(l.effectiveWidths({ threads: 300, side: 500 }, 1600), { threads: 300, side: 500 });
// unusable stored values
assert.equal(l.validWidth("side", 100), null);
assert.equal(l.validWidth("side", "wide"), null);
assert.equal(l.validWidth("threads", 200), 200);
// too narrow for the chat minimum: the right column gives way first, then the left
assert.deepEqual(l.effectiveWidths({ threads: 360, side: 560 }, 1100), { threads: 340, side: 280 });
assert.deepEqual(l.effectiveWidths({ threads: 360, side: 560 }, 1000), { threads: 240, side: 280 });
// collapsed list and drawer mode
assert.deepEqual(l.effectiveWidths({ threads: 300 }, 1600, { threadsCollapsed: true }), { threads: 52, side: 344 });
assert.equal(l.effectiveWidths({ side: 500 }, 700, { drawer: true }).side, 0);
// dragging
assert.equal(l.dragWidth("threads", 240, 500, 344, 1600), 360);
assert.equal(l.dragWidth("threads", 240, -500, 344, 1600), 180);
assert.equal(l.dragWidth("side", 344, 100, 240, 1600), 444);
assert.equal(l.dragWidth("side", 344, 400, 240, 900), 280); // chat keeps 480
assert.equal(l.dragWidth("side", 344, 400, 240, 1000), 280);
assert.equal(l.dragWidth("side", 344, 400, 240, 1200), 480);
""",
    )


@needs_node
def test_section_heights_are_validated_stepped_and_cleared(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const l = await mod("layout_model.js");
assert.deepEqual(l.cleanHeights({ orders: 300, quota: 5, missions: "x", other: 200 }), { orders: 300 });
assert.deepEqual(l.cleanHeights(null), {});
assert.equal(l.nextHeight(100, 5000), l.PANEL_LIMITS.max);
assert.equal(l.nextHeight(100, -5000), l.PANEL_LIMITS.min);
let h = l.withHeight({}, "orders", 250);
assert.deepEqual(h, { orders: 250 });
h = l.withHeight(h, "quota", 2000);
assert.equal(h.quota, l.PANEL_LIMITS.max);
assert.deepEqual(l.withHeight(h, "orders", null), { quota: l.PANEL_LIMITS.max }); // double click: default
// keys
assert.equal(l.keyStep("ArrowDown", false, true), 16);
assert.equal(l.keyStep("ArrowUp", true, true), -64);
assert.equal(l.keyStep("ArrowLeft", false, false), -16);
assert.equal(l.keyStep("ArrowRight", false, true), null);
assert.equal(l.keyStep("a", false, true), null);
""",
    )


def test_the_page_has_the_resize_handles_and_the_cards_look_right() -> None:
    html = read(STATIC / "index.html")
    for element_id in ("threads-resizer", "side-resizer"):
        assert f'id="{element_id}"' in html
    assert html.count('role="separator"') == 2
    css = read(STATIC / "console.css")
    assert ".order-card.superseded" not in css
    assert ".order-card.faded { opacity: 0.55; }" in css
    card = css[css.index(".order-card {") : css.index("}", css.index(".order-card {"))]
    assert "border: 1px solid var(--border);" in card and "background: var(--surface);" in card
    assert "var(--threads-w" in css and "var(--side-w" in css
    # the drawer mode ignores the stored right-column width
    drawer = css[css.index("@media (max-width: 899px)") :]
    assert "--side-w" not in drawer[: drawer.index("@media (max-width: 640px)")]
    app = read(STATIC / "js" / "app.js")
    assert "setupColumns" in app and "setupSections" in app and "全部知道了" in app
