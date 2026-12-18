"""The console keeps its preferences with the kernel, under node (T-078)."""

# ruff: noqa: E501

import shutil
import subprocess
from pathlib import Path

import pytest

JS_DIR = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static" / "js"
NODE = shutil.which("node")

pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")

PRELUDE = """
import assert from "node:assert/strict";
const { createKernelPrefs, createPrefs } = await import("__JS__/prefs.js");

function makeStorage(seed = {}) {
  const map = new Map(Object.entries(seed));
  return {
    map,
    get length() { return map.size; },
    key: (i) => [...map.keys()][i] ?? null,
    getItem: (k) => map.get(k) ?? null,
    setItem: (k, v) => map.set(k, String(v)),
  };
}
// The kernel side: survives "restarts" (a new storage, a new page) like the real file does.
function makeKernel() {
  const kernel = { doc: null, saves: [], down: false };
  kernel.remote = {
    async load() {
      if (kernel.down) throw new Error("down");
      return kernel.doc === null ? { exists: false, values: {} } : { exists: true, values: { ...kernel.doc } };
    },
    async save(update) {
      if (kernel.down) throw new Error("down");
      kernel.saves.push(update);
      kernel.doc = { ...(kernel.doc ?? {}), ...update.values };
    },
  };
  return kernel;
}
// Timers that run only when the test says so.
function makeTimers() {
  const queue = new Map();
  let next = 1;
  return {
    setTimeout: (fn) => { queue.set(next, fn); return next++; },
    clearTimeout: (id) => queue.delete(id),
    fire() { const fns = [...queue.values()]; queue.clear(); fns.forEach((f) => f()); },
    get size() { return queue.size; },
  };
}
""".replace("__JS__", JS_DIR.as_uri())


def run_node(tmp_path: Path, body: str) -> None:
    script = tmp_path / "check.mjs"
    script.write_text(PRELUDE + body, encoding="utf-8")
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


def test_preferences_survive_a_restart_on_another_port(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const kernel = makeKernel();
const timers = makeTimers();
const first = await createKernelPrefs(makeStorage(), kernel.remote, { timers });
first.set("acks.proj", { "T-1": 5 });
first.set("layout.side", 320);
first.set("panels.collapsed", ["quota"]);
assert.equal(kernel.saves.length, 0); // batched, not sent yet
timers.fire();
await first.flush();
assert.equal(kernel.saves.length, 1); // three writes, one request
assert.deepEqual(Object.keys(kernel.saves[0].values).sort(), ["acks.proj", "layout.side", "panels.collapsed"]);

// A new kernel port is a new origin: the browser storage is empty, the kernel's file is not.
const second = await createKernelPrefs(makeStorage(), kernel.remote, { timers });
assert.deepEqual(second.get("acks.proj", {}), { "T-1": 5 });
assert.equal(second.get("layout.side", 0), 320);
assert.deepEqual(second.get("panels.collapsed", []), ["quota"]);
assert.equal(second.get("layout.side", 0, (v) => v < 100), 0); // a bad value is ignored
assert.equal(second.get("missing", "d"), "d");
""",
    )


def test_a_kernel_that_cannot_be_reached_falls_back_to_local_storage(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const kernel = makeKernel();
kernel.down = true;
const local = makeStorage({ "orchestra.theme": '"dark"' });
const prefs = await createKernelPrefs(local, kernel.remote, { timers: makeTimers() });
assert.equal(prefs.get("theme", "system"), "dark");
prefs.set("theme", "light");
assert.equal(local.map.get("orchestra.theme"), '"light"');
assert.equal(kernel.saves.length, 0);

// A load that never answers does not hold the page.
const hung = { load: () => new Promise(() => {}), save: async () => {} };
const timers = makeTimers();
const waiting = createKernelPrefs(local, hung, { timers });
timers.fire();
assert.equal((await waiting).get("theme", "system"), "light");
// Blocked storage and a dead kernel: still usable, nothing remembered.
const none = await createKernelPrefs(null, kernel.remote, { timers: makeTimers() });
assert.equal(none.get("x", 1), 1);
""",
    )


def test_local_preferences_are_uploaded_once_when_the_kernel_has_none(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const kernel = makeKernel();
const local = makeStorage({
  "orchestra.theme": '"dark"',
  "orchestra.orders.sort": '"asc"',
  "other.key": '"not ours"',
  "orchestra.broken": "{nope",
});
const prefs = await createKernelPrefs(local, kernel.remote, { timers: makeTimers() });
await prefs.flush();
assert.deepEqual(kernel.doc, { theme: "dark", "orders.sort": "asc" });
assert.equal(kernel.saves.length, 1);
assert.equal(prefs.get("theme", "system"), "dark");

// With something on the kernel, the local copy is not uploaded again and does not win.
const other = makeStorage({ "orchestra.theme": '"light"' });
const again = await createKernelPrefs(other, kernel.remote, { timers: makeTimers() });
await again.flush();
assert.equal(kernel.saves.length, 1);
assert.equal(again.get("theme", "system"), "dark");
""",
    )


def test_a_failed_save_is_retried_with_the_next_write(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const kernel = makeKernel();
const timers = makeTimers();
const prefs = await createKernelPrefs(makeStorage(), kernel.remote, { timers });
kernel.doc = {};
kernel.down = true;
prefs.set("a", 1);
await prefs.flush(); // the kernel is away: no error, the value stays in the page
assert.equal(prefs.get("a", 0), 1);
kernel.down = false;
prefs.set("b", 2);
await prefs.flush();
assert.deepEqual(kernel.doc, { a: 1, b: 2 });
""",
    )


def test_values_read_back_are_copies(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const kernel = makeKernel();
const prefs = await createKernelPrefs(makeStorage(), kernel.remote, { timers: makeTimers() });
const given = { x: [1] };
prefs.set("k", given);
given.x.push(2);
const read = prefs.get("k", null);
assert.deepEqual(read, { x: [1] });
read.x.push(3);
assert.deepEqual(prefs.get("k", null), { x: [1] });
""",
    )
