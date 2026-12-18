"""The personal console page (T-095): static checks of its files and its pure logic under node.

The page has no build step, so like the project console (test_console_page.py) it is checked by
scans: what it loads exists, it reaches only the personal service's own API, it never puts the
token in a URL or in persistent storage, and it does not use the project console's routes.
"""

# ruff: noqa: E501

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
PAGE = STATIC / "personal.html"
OWN = [JS_DIR / "personal.js", JS_DIR / "personal_api.js", JS_DIR / "personal_model.js"]
NODE = shutil.which("node")

PERSONAL_PATHS = {
    "/asks",
    "/asks/",
    "/models",
    "/models/defaults/",
    "/service/status",
    "/service:stop",
}


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_the_page_references_existing_local_files() -> None:
    html = read(PAGE)
    refs = re.findall(r'(?:src|href)="([^"#]+)"', html)
    assert "js/personal.js" in refs
    assert "console.css" in refs
    assert "personal.css" in refs
    for ref in refs:
        assert not re.match(r"^[a-z]+:|^//", ref), f"{ref} is not a local file"
        assert (STATIC / ref).is_file(), f"personal.html names {ref}, which does not exist"


def test_the_page_has_every_element_its_script_looks_up() -> None:
    html = read(PAGE)
    ids = set(re.findall(r'id="([^"]+)"', html))
    wanted = set(re.findall(r'\$\("([^"]+)"\)', read(JS_DIR / "personal.js")))
    for view in ("asks", "models", "service"):
        wanted |= {f"view-{view}", f"tab-{view}"}
    assert wanted <= ids, f"missing in personal.html: {sorted(wanted - ids)}"


def test_the_page_holds_no_secret_and_loads_nothing_remote() -> None:
    for path in [PAGE, STATIC / "personal.css", *OWN]:
        source = read(path)
        assert not re.search(r"https?://", source), f"{path.name} names an external URL"
        assert "localStorage" not in source, f"{path.name} must not use localStorage"
        assert "location.search" not in source
        assert "innerHTML" not in source, f"{path.name} assigns HTML; use textContent"
    for path in OWN:
        for line in read(path).splitlines():
            if "console." in line:
                assert "token" not in line.lower(), f"{path.name} may log the token: {line}"


def test_the_script_uses_only_the_personal_routes() -> None:
    source = read(JS_DIR / "personal_api.js")
    used = set(re.findall(r'"(/[a-z0-9/:{}_]+)', source)) | set(
        re.findall(r"`(/[a-z0-9/:_]+)", source)
    )
    used.discard("/api/v1")
    assert used, "personal_api.js should name its routes"
    for path in used:
        assert any(path.startswith(p) for p in PERSONAL_PATHS), f"{path} is not a personal route"
    for project_only in ("/chat", "/missions", "/tasks", "/approvals", "/stream", "/events"):
        for module in OWN:
            assert project_only not in read(module), f"{module.name} uses {project_only}"


def test_the_project_console_does_not_load_the_personal_page() -> None:
    assert "personal" not in read(STATIC / "index.html")
    assert "personal" not in read(JS_DIR / "app.js")


@pytest.mark.skipif(NODE is None, reason="node is not installed")
@pytest.mark.parametrize("module", OWN, ids=lambda p: p.name)
def test_modules_pass_a_node_syntax_check(module: Path) -> None:
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a repository file
        [NODE, "--check", str(module)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr


def run_node(tmp_path: Path, body: str) -> None:
    prelude = (
        'import assert from "node:assert/strict";\n'
        f'const m = await import("{(JS_DIR / "personal_model.js").as_uri()}");\n'
    )
    script = tmp_path / "check.mjs"
    script.write_text(prelude + body, encoding="utf-8")
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


pytestmark_node = pytest.mark.skipif(NODE is None, reason="node is not installed")


@pytestmark_node
def test_filters_sort_newest_first_and_count(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const items = [
  { id: "Q-001", status: "succeeded", accepted_at: "2026-12-13T08:00:00+00:00" },
  { id: "Q-003", status: "running", accepted_at: "2026-12-13T09:00:00+00:00" },
  { id: "Q-002", status: "queued", accepted_at: "2026-12-13T09:00:00+00:00" },
  { id: "Q-004", status: "interrupted", accepted_at: "2026-12-13T07:00:00+00:00" },
];
assert.deepEqual(m.filterAsks(items, "all").map((i) => i.id), ["Q-003", "Q-002", "Q-001", "Q-004"]);
assert.deepEqual(m.filterAsks(items, "active").map((i) => i.id), ["Q-003", "Q-002"]);
assert.deepEqual(m.filterAsks(items, "interrupted").map((i) => i.id), ["Q-004"]);
assert.deepEqual(m.filterAsks(null, "all"), []);
const counts = m.filterCounts(items);
assert.equal(counts.all, 4);
assert.equal(counts.active, 2);
assert.equal(counts.succeeded, 1);
assert.equal(m.STATUS_LABELS.interrupted, "已中断");
""",
    )


@pytestmark_node
def test_cancel_shows_requested_until_confirmed(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const running = m.statusView("running", false);
assert.equal(running.label, "运行中");
assert.equal(running.note, "");
const asked = m.statusView("running", true);
assert.equal(asked.label, "已请求停止");
assert.ok(asked.note.includes("不会被删除"));
assert.notEqual(asked.label, "已取消");
const done = m.statusView("cancelled", true);
assert.equal(done.label, "已取消");
assert.ok(done.note.includes("不会被删除"));
assert.ok(m.statusView("interrupted").note.includes("不会重新派发"));
assert.ok(m.canCancel("queued"));
assert.ok(m.canCancel("running", false));
assert.ok(!m.canCancel("running", true));
assert.ok(!m.canCancel("succeeded"));

// Stops: a detail that reports the stop adds it, a finished request drops it.
let stopped = new Set(["Q-009"]);
const items = [{ id: "Q-001", status: "running" }, { id: "Q-002", status: "cancelled" }];
stopped = m.reconcileStops(stopped, items, [
  { summary: { id: "Q-001" }, item: { status: "running" }, cancel_requested: true },
]);
assert.deepEqual([...stopped], ["Q-001"]);
stopped = m.reconcileStops(new Set(["Q-001", "Q-002"]), items);
assert.deepEqual([...stopped], ["Q-001"]);
stopped = m.reconcileStops(stopped, [{ id: "Q-001", status: "cancelled" }]);
assert.equal(stopped.size, 0);
""",
    )


@pytestmark_node
def test_models_quota_and_defaults(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
assert.deepEqual(m.modelRows({ requested: null, resolved: "sonnet", observed: null }), [
  ["请求的型号", "未指定"],
  ["配置解析的型号", "sonnet"],
  ["厂商报告的型号", "未知"],
]);
assert.equal(m.modelText({ requested: "a", resolved: "b", observed: "c" }), "c");
assert.equal(m.modelText({}), "厂商默认");

const pool = m.poolView({
  id: "claude", vendor: "claude", state: "stale", estimated: true, source: "reading",
  sampled_at: "2026-12-13T09:00:00+00:00",
  windows: [{ name: "weekly", used_percent: 85, remaining_percent: 15, resets_at: null },
            { name: "5h", used_percent: 100, remaining_percent: 0, resets_at: "2026-12-14T09:00:00+00:00" }],
});
assert.equal(pool.label, "已过期");
assert.equal(pool.windows[0].level, "low");
assert.equal(pool.windows[0].resets, "重置时间未知");
assert.equal(pool.windows[1].level, "empty");
assert.ok(pool.source.includes("估算"));
assert.ok(pool.sampled.startsWith("读取于"));
assert.equal(m.poolView(undefined).label, "未知");
assert.equal(m.poolView({ state: "unknown", windows: [], source: "x" }).sampled, "从未读取");

const plain = m.defaultRequest("claude", { key: "sonnet", cautious: false });
assert.equal(plain.confirm, null);
assert.deepEqual(plain.body, { model: "sonnet", confirm_cautious: false });
const costly = m.defaultRequest("claude", { key: "fable", cautious: true });
assert.ok(costly.confirm.includes("谨慎"));
assert.deepEqual(costly.body, { model: "fable", confirm_cautious: true });
""",
    )


@pytestmark_node
def test_service_stop_question_and_reconnect(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const none = m.stopQuestion([]);
assert.ok(none.includes("没有运行中的项"));
const some = m.stopQuestion([{ id: "Q-007", target: "codex", status: "running" }]);
assert.ok(some.includes("Q-007") && some.includes("Codex") && some.includes("已中断"));
assert.ok(m.sameRunning([{ id: "Q-1" }, { id: "Q-2" }], [{ id: "Q-2" }, { id: "Q-1" }]));
assert.ok(!m.sameRunning([{ id: "Q-1" }], []));

assert.equal(m.nextPollDelay(0), 3000);
assert.ok(m.nextPollDelay(1) > 3000);
assert.equal(m.nextPollDelay(50), 30000);
assert.equal(m.connectionView({ connected: true }).dot, "live");
assert.equal(m.connectionView({ connected: false, failures: 2 }).dot, "down");
assert.equal(m.connectionView({ connected: false, stopping: true }).text, "正在停止");

assert.equal(m.formatDuration(40), "40 秒");
assert.equal(m.formatDuration(360), "6 分钟");
assert.equal(m.formatDuration(3 * 3600 + 120), "3 小时 2 分钟");
assert.equal(m.formatDuration(2 * 86400 + 3600), "2 天 1 小时");
const now = new Date(2026, 11, 13, 10, 0);
assert.equal(m.formatTime(new Date(2026, 11, 13, 9, 5).toISOString(), now), "09:05");
assert.equal(m.formatTime(new Date(2026, 11, 12, 9, 5).toISOString(), now), "12-12 09:05");
assert.equal(m.formatTime(null, now), "");
assert.equal(m.entryLabel("cli"), "终端");
assert.equal(m.vendorLabel("agy"), "Gemini");
""",
    )
