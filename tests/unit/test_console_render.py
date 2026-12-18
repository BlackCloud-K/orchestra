"""Unit tests for vendored frontend assets, SHA-256 manifest, and render module (WP4.3)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static"
VENDOR_DIR = STATIC_DIR / "vendor"
VERSIONS_MD = VENDOR_DIR / "VERSIONS.md"

_MANIFEST_ROW_RE = re.compile(r"^\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*`([0-9a-f]{64})`\s*\|$")


def _parse_manifest() -> dict[str, tuple[str, str]]:
    entries: dict[str, tuple[str, str]] = {}
    for line in VERSIONS_MD.read_text(encoding="utf-8").splitlines():
        match = _MANIFEST_ROW_RE.match(line.strip())
        if match:
            rel_path, url, digest = match.groups()
            entries[rel_path] = (url, digest)
    return entries


def test_vendor_versions_md_matches_all_files_and_sha256() -> None:
    assert VERSIONS_MD.is_file()
    manifest = _parse_manifest()
    assert len(manifest) >= 10

    actual_files = {
        p.relative_to(VENDOR_DIR).as_posix()
        for p in VENDOR_DIR.rglob("*")
        if p.is_file() and p.name != "VERSIONS.md"
    }
    assert set(manifest.keys()) == actual_files

    for rel_path, (url, expected_sha) in manifest.items():
        assert url.startswith("https://cdn.jsdelivr.net/npm/")
        actual_sha = hashlib.sha256((VENDOR_DIR / rel_path).read_bytes()).hexdigest()
        assert actual_sha == expected_sha, f"SHA-256 mismatch for {rel_path}"


def test_vendor_includes_required_libraries_and_licenses() -> None:
    required = [
        "markdown-it.min.js",
        "markdown-it.LICENSE",
        "highlight/highlight.min.js",
        "highlight/github.min.css",
        "highlight/LICENSE",
        "katex/katex.min.js",
        "katex/katex.min.css",
        "katex/LICENSE",
        "texmath.js",
        "texmath.css",
        "markdown-it-texmath.LICENSE",
        "purify.min.js",
        "dompurify.LICENSE",
    ]
    for rel_path in required:
        assert (VENDOR_DIR / rel_path).is_file(), f"Missing vendored file: {rel_path}"


def test_render_module_and_dev_test_page_contract() -> None:
    render_js = (STATIC_DIR / "render.js").read_text(encoding="utf-8")
    assert "export function renderMarkdown" in render_js
    assert "export async function hydrateImages" in render_js
    assert "html: false" in render_js
    assert "purify.sanitize" in render_js
    assert "data-orchestra-src" in render_js
    assert 'rel", "noopener noreferrer"' in render_js

    render_css = (STATIC_DIR / "render.css").read_text(encoding="utf-8")
    assert "var(--" in render_css

    test_page = (STATIC_DIR / "dev" / "render-test.html").read_text(encoding="utf-8")
    assert "/vendor/markdown-it.min.js" in test_page
    assert "/vendor/highlight/highlight.min.js" in test_page
    assert "/vendor/katex/katex.min.js" in test_page
    assert "/vendor/texmath.js" in test_page
    assert "/vendor/purify.min.js" in test_page
    assert 'from "../render.js"' in test_page
