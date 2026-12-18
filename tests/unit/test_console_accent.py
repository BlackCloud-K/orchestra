"""The accent colors and the three-beat logo of the console (T-081)."""

# ruff: noqa: E501

import re
import shutil
import subprocess
from pathlib import Path

import pytest

STATIC = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
JS_DIR = STATIC / "js"
NODE = shutil.which("node")

needs_node = pytest.mark.skipif(NODE is None, reason="node is not installed")

NAMES = ("ultramarine", "indigo", "navy", "violet", "ink")
# light accent, hover, soft, focus, dark accent, hover, soft, focus (docs: tasks/T-081)
VALUES = {
    "ultramarine": (
        "#3b4cc0",
        "#3443a9",
        "#e7e9f4",
        "rgb(59 76 192 / 35%)",
        "#7f9cf0",
        "#92abf2",
        "#272e41",
        "rgb(127 156 240 / 40%)",
    ),
    "indigo": (
        "#4f55c9",
        "#4147b5",
        "#ebeafa",
        "rgb(79 85 201 / 35%)",
        "#9096f3",
        "#a5aaf7",
        "#262948",
        "rgb(144 150 243 / 40%)",
    ),
    "navy": (
        "#24407a",
        "#20386b",
        "#e5e7ec",
        "rgb(36 64 122 / 35%)",
        "#8fa6d8",
        "#a0b3de",
        "#2a303d",
        "rgb(143 166 216 / 40%)",
    ),
    "violet": (
        "#6650c8",
        "#5a46b0",
        "#ede9f5",
        "rgb(102 80 200 / 35%)",
        "#a898f2",
        "#b5a7f4",
        "#2f2d42",
        "rgb(168 152 242 / 40%)",
    ),
    "ink": (
        "#24221e",
        "#3a3833",
        "#e5e4e0",
        "rgb(36 34 30 / 30%)",
        "#e8e6e1",
        "#ebeae6",
        "#3a3b3f",
        "rgb(232 230 225 / 35%)",
    ),
}
TOKENS = ("accent", "accent-hover", "accent-soft", "focus")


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


def block(css: str, selector: str, within: str | None = None) -> str:
    """The declarations of the rule whose selector is exactly ``selector``."""
    scope = css
    if within is not None:
        start = css.index(within)
        scope = css[start : css.index("\n}\n", start)]
    match = re.search(re.escape(selector) + r" \{(.*?)\n\s*\}", scope, re.S)
    assert match, f"no rule for {selector}"
    return match.group(1)


def assert_tokens(declarations: str, values: tuple[str, str, str, str]) -> None:
    for token, value in zip(TOKENS, values, strict=True):
        assert f"--{token}: {value};" in declarations, f"--{token} should be {value}"


@pytest.mark.parametrize("name", NAMES)
def test_every_accent_has_light_and_dark_values(name: str) -> None:
    css = read(STATIC / "console.css")
    light, dark = VALUES[name][:4], VALUES[name][4:]
    if name == "ultramarine":  # the default: the base blocks
        assert_tokens(block(css, ":root"), light)
        assert_tokens(
            block(css, ':root:not([data-theme="light"])', "@media (prefers-color-scheme: dark)"),
            dark,
        )
        assert_tokens(block(css, ':root[data-theme="dark"]'), dark)
    else:
        assert_tokens(block(css, f':root[data-accent="{name}"]'), light)
        assert_tokens(
            block(
                css,
                f':root[data-accent="{name}"]:not([data-theme="light"])',
                "@media (prefers-color-scheme: dark)",
            ),
            dark,
        )
        assert_tokens(block(css, f':root[data-theme="dark"][data-accent="{name}"]'), dark)


def test_the_accent_ink_and_user_color_follow_the_accent() -> None:
    css = read(STATIC / "console.css")
    assert "--accent-ink: #ffffff;" in block(css, ":root")
    assert "--accent-ink: #14161b;" in block(css, ':root[data-theme="dark"]')
    assert "--who-user: var(--accent);" in block(css, ":root")
    assert "--who-user" not in block(css, ':root[data-theme="dark"]')
    assert "one indigo accent" not in css


def test_status_colors_are_not_touched_by_the_accent_blocks() -> None:
    css = read(STATIC / "console.css")
    for name in NAMES[1:]:
        for selector in (
            f':root[data-accent="{name}"]',
            f':root[data-theme="dark"][data-accent="{name}"]',
        ):
            body = block(css, selector)
            assert set(re.findall(r"--([\w-]+):", body)) == set(TOKENS), selector


def test_the_light_accent_rules_come_before_the_dark_blocks() -> None:
    css = read(STATIC / "console.css")
    first_dark = css.index("@media (prefers-color-scheme: dark)")
    for name in NAMES[1:]:
        assert css.index(f':root[data-accent="{name}"] {{') < first_dark


def test_the_page_has_the_logo_the_picker_the_loader_and_the_tab_icon() -> None:
    html = read(STATIC / "index.html")
    path = "M41.5 14.3 C40.5 40.3 37.5 62.3 31.5 80.3 C45.5 66.3 61.5 60.3 77.5 62.3 C63.5 50.3 51.5 34.3 41.5 14.3Z"
    assert html.count(path) >= 3  # top bar, start page, loader template
    brand = html[html.index('<span class="brand"') : html.index('<span class="project"')]
    assert 'class="logo"' in brand and "<rect" not in brand, "the four bars are gone"
    start = html[html.index('id="start-page"') : html.index('id="chat-search"')]
    assert 'class="start-mark"' in start and "<rect" not in start
    for element_id in (
        "accent-picker",
        "accent-btn",
        "accent-pop",
        "connecting",
        "favicon",
        "beat-loader",
    ):
        assert f'id="{element_id}"' in html, element_id
    assert 'aria-label="主色"' in html
    assert "正在连接内核" in html
    for name in NAMES:
        assert (STATIC / "brand" / f"favicon-{name}.svg").is_file()


def test_the_logo_is_a_stroke_never_filled_or_rotated() -> None:
    css = read(STATIC / "console.css")
    for rule in re.findall(r"\.(?:topbar \.logo|start-mark)[^{]*\{[^}]*\}", css):
        assert "fill: var(--accent)" not in rule
        assert "rotate" not in rule
    assert ".topbar .logo, .start-mark { fill: none;" in css


def test_motion_is_still_when_the_system_asks_for_less() -> None:
    css = read(STATIC / "console.css")
    reduced = css[css.index("@media (prefers-reduced-motion: reduce)") :]
    reduced = reduced[: reduced.index("\n}\n")]
    assert ".beat-dot" in reduced and "display: none" in reduced
    assert ".start-mark path { animation: none; }" in reduced


def test_the_loader_colors_follow_the_member_and_the_running_state() -> None:
    css = read(STATIC / "console.css")
    assert re.search(r"\.typing-dots \{[^}]*color: var\(--who\)", css)
    assert re.search(r"\.thread-item \.sub\.gen \{[^}]*color: var\(--st-running\)", css)
    assert "typing-dots i" not in css
    chat = read(JS_DIR / "chat.js")
    threads = read(JS_DIR / "threads.js")
    assert 'beatLoader("sm")' in chat and 'beatLoader("sm")' in threads
    assert 'h("i")' not in chat


@needs_node
def test_accent_names_are_checked_and_default_to_ultramarine(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("accent_model.js");
assert.deepEqual(m.ACCENTS.map((a) => a.key), ["ultramarine", "indigo", "navy", "violet", "ink"]);
assert.deepEqual(m.ACCENTS.map((a) => a.label), ["群青", "靛蓝", "藏青", "蓝紫", "墨黑"]);
assert.equal(m.DEFAULT_ACCENT, "ultramarine");
for (const key of ["ultramarine", "indigo", "navy", "violet", "ink"]) {
  assert.equal(m.isAccent(key), true);
  assert.equal(m.normalizeAccent(key), key);
}
for (const bad of ["red", "", "Navy", null, undefined, 3, {}, "__proto__"]) {
  assert.equal(m.isAccent(bad), false);
  assert.equal(m.normalizeAccent(bad), "ultramarine");
}
assert.equal(m.accentLabel("navy"), "藏青");
assert.equal(m.accentLabel("nope"), "群青");
""",
    )


@needs_node
def test_each_accent_has_its_own_favicon_path(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("accent_model.js");
for (const a of m.ACCENTS) assert.equal(m.faviconFor(a.key), `brand/favicon-${a.key}.svg`);
assert.equal(m.faviconFor("unknown"), "brand/favicon-ultramarine.svg");
""",
    )
    for name in NAMES:
        assert (STATIC / "brand" / f"favicon-{name}.svg").is_file()


@needs_node
def test_the_desktop_is_told_only_inside_the_desktop_app(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("accent_model.js");
const calls = [];
assert.equal(m.notifyDesktopAccent({ set_accent: (n) => calls.push(n) }, "navy"), true);
assert.deepEqual(calls, ["navy"]);
// a stray value is sent as the default, never as itself
m.notifyDesktopAccent({ set_accent: (n) => calls.push(n) }, "weird");
assert.deepEqual(calls, ["navy", "ultramarine"]);
// not in the desktop app: no bridge, or a bridge without the method: nothing happens, no error
assert.equal(m.notifyDesktopAccent(undefined, "navy"), false);
assert.equal(m.notifyDesktopAccent(null, "navy"), false);
assert.equal(m.notifyDesktopAccent({}, "navy"), false);
// a bridge that throws or rejects never reaches the page
assert.equal(m.notifyDesktopAccent({ set_accent() { throw new Error("x"); } }, "ink"), false);
assert.equal(m.notifyDesktopAccent({ set_accent: () => Promise.reject(new Error("x")) }, "ink"), true);
await new Promise((r) => setTimeout(r, 5));
""",
    )


@needs_node
def test_arrow_keys_walk_the_picker_and_wrap(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("accent_model.js");
assert.equal(m.nextAccent("ultramarine", "ArrowDown"), "indigo");
assert.equal(m.nextAccent("ink", "ArrowRight"), "ultramarine");
assert.equal(m.nextAccent("ultramarine", "ArrowUp"), "ink");
assert.equal(m.nextAccent("navy", "ArrowLeft"), "indigo");
assert.equal(m.nextAccent("navy", "Enter"), null);
""",
    )


@needs_node
def test_the_connecting_loader_shows_only_before_the_first_connection(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
const m = await mod("accent_model.js");
assert.equal(m.connectingVisible({ everLive: false, failed: false }), true);
assert.equal(m.connectingVisible({ everLive: true, failed: false }), false);
assert.equal(m.connectingVisible({ everLive: false, failed: true }), false);
""",
    )


@needs_node
def test_the_beat_loader_falls_back_without_the_page(tmp_path: Path) -> None:
    run_node(
        tmp_path,
        """
globalThis.document = {
  getElementById: () => null,
  createElement: () => ({ classList: { add() {} }, setAttribute() {}, appendChild() {}, addEventListener() {} }),
  createTextNode: () => ({}),
};
const u = await mod("util.js");
assert.ok(u.beatLoader("sm"));
assert.ok(u.beatLoader("lg"));
""",
    )
