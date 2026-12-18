# ruff: noqa: E501
"""T-075: the console opens where it was left (the pure rule, under node) and saves the place at
every switch (the wiring)."""

import shutil
import subprocess
from pathlib import Path

import pytest

JS_DIR = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static" / "js"
NODE = shutil.which("node")

CHECK = r"""
import assert from "node:assert/strict";
const m = await import("__MODEL__");
const threads = [{ id: "thread-1" }, { id: "thread-3" }];
assert.deepEqual(m.choosePlace({ stored: "thread-3", threads }), { kind: "thread", id: "thread-3" });
assert.deepEqual(m.choosePlace({ stored: "start", threads }), { kind: "start" });
// the conversation was deleted or hidden: the start page
assert.deepEqual(m.choosePlace({ stored: "thread-2", threads }), { kind: "start" });
// nothing stored (first use): the caller's default
assert.deepEqual(m.choosePlace({ stored: null, threads }), { kind: "default" });
assert.deepEqual(m.choosePlace({ stored: 42, threads }), { kind: "default" });
// the address wins, when it names a conversation that exists
assert.deepEqual(m.choosePlace({ requested: "thread-1", stored: "start", threads }), { kind: "thread", id: "thread-1" });
assert.deepEqual(m.choosePlace({ requested: "thread-9", stored: "thread-3", threads }), { kind: "thread", id: "thread-3" });
assert.equal(m.placeOf(null), "start");
assert.equal(m.placeOf("thread-3"), "thread-3");
assert.notEqual(m.placeKey("a"), m.placeKey("b")); // per project
assert.equal(m.cleanPlace(""), null);
"""


@pytest.mark.skipif(NODE is None, reason="node is not installed")
def test_the_place_rule_under_node(tmp_path: Path) -> None:
    script = tmp_path / "check.mjs"
    script.write_text(CHECK.replace("__MODEL__", (JS_DIR / "place_model.js").as_uri()), "utf-8")
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


def test_the_place_is_saved_at_every_switch_and_restored_once() -> None:
    app = (JS_DIR / "app.js").read_text(encoding="utf-8")
    assert "savePlace()" in app and "restorePlace()" in app and "placeRestored" in app
    switch = app[app.index("async function switchThread") :]
    assert "savePlace()" in switch[:300]
    start = app[app.index("async function openStartPage") :]
    assert "savePlace()" in start[:120]
