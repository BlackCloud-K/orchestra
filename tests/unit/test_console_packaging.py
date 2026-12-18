"""Offline packaging & artifact checks for Console V2 (W10, ACC-30)."""

from __future__ import annotations

import re
import tomllib
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
STATIC_DIR = ROOT / "src" / "orchestra" / "console" / "static"
V2_DIR = STATIC_DIR / "v2"
FRONTEND_DIR = ROOT / "frontend" / "console"
BUILD_SCRIPT = ROOT / "scripts" / "build-console.ps1"

_REF_RE = re.compile(r'(?:src|href)\s*=\s*"([^"]+)"')


def _verify_v2_bundle(v2_dir: Path) -> list[Path]:
    """Validate that ``v2_dir/app.html`` exists and references only existing local files."""
    entry = v2_dir / "app.html"
    if not entry.is_file():
        raise FileNotFoundError(
            f"Missing Console V2 entry '{entry}'. "
            "Run './scripts/build-console.ps1' to build frontend/console into "
            "src/orchestra/console/static/v2/."
        )

    html = entry.read_text(encoding="utf-8")
    refs = _REF_RE.findall(html)
    if not refs:
        raise ValueError(f"Console V2 entry '{entry}' contains no asset references.")

    resolved_files: list[Path] = []
    local_built_count = 0
    for raw_ref in refs:
        ref = raw_ref.strip()
        if not ref or ref.startswith("#") or ref.lower().startswith("data:"):
            continue
        if re.match(r"^(?:https?:|//)", ref, re.IGNORECASE):
            raise ValueError(
                f"Console V2 entry '{entry}' references external URL '{ref}'; "
                "only local assets are allowed."
            )
        if ref.startswith("/"):
            raise ValueError(
                f"Console V2 entry '{entry}' uses root-absolute path '{ref}'; "
                "Vite base './' is required."
            )

        clean_ref = ref.split("?", 1)[0].split("#", 1)[0]
        target = (v2_dir / clean_ref).resolve()
        if not target.is_file():
            raise FileNotFoundError(
                f"Missing local asset '{clean_ref}' referenced by '{entry}' (expected '{target}')."
            )
        resolved_files.append(target)
        if clean_ref.startswith(("./", "assets/")):
            local_built_count += 1

    if local_built_count == 0:
        raise ValueError(
            f"Console V2 entry '{entry}' does not reference any built './' local assets."
        )
    return resolved_files


def test_pyproject_includes_v2_artifacts_in_wheel() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    wheel_cfg = pyproject["tool"]["hatch"]["build"]["targets"]["wheel"]
    assert wheel_cfg["packages"] == ["src/orchestra"]
    assert "src/orchestra/console/static/v2/**" in wheel_cfg["artifacts"]


def test_gitignore_excludes_v2_artifacts_and_node_modules() -> None:
    lines = {
        line.strip()
        for line in (ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    assert "src/orchestra/console/static/v2/" in lines
    assert "frontend/console/node_modules/" in lines


def test_frontend_vite_config_and_lockfile_match_w10_contract() -> None:
    assert (FRONTEND_DIR / "package-lock.json").is_file()
    assert (FRONTEND_DIR / "app.html").is_file()

    vite_cfg = (FRONTEND_DIR / "vite.config.ts").read_text(encoding="utf-8")
    assert 'base: "./"' in vite_cfg
    assert "../../src/orchestra/console/static/v2" in vite_cfg
    assert '"app.html"' in vite_cfg


def test_build_console_script_defines_lockfile_install_and_commands() -> None:
    assert BUILD_SCRIPT.is_file()
    script = BUILD_SCRIPT.read_text(encoding="utf-8")
    assert "package-lock.json" in script
    assert '"ci"' in script
    assert '"typecheck"' in script
    assert '"build"' in script
    assert "npm run dev" in script
    assert "-VerifyOnly" in script
    assert "-Wheel" in script
    assert "orchestra/console/static/v2/app.html" in script


def test_missing_entry_and_invalid_assets_are_rejected(tmp_path: Path) -> None:
    static = tmp_path / "static"
    v2 = static / "v2"
    v2.mkdir(parents=True)

    # 1. Missing v2/app.html
    with pytest.raises(FileNotFoundError, match=r"build-console\.ps1"):
        _verify_v2_bundle(v2)

    # 2. Missing local asset
    entry = v2 / "app.html"
    entry.write_text(
        "<!DOCTYPE html><html><head>"
        '<script type="module" src="./assets/missing.js"></script>'
        "</head></html>",
        encoding="utf-8",
    )
    with pytest.raises(FileNotFoundError, match=r"missing\.js"):
        _verify_v2_bundle(v2)

    # 3. External URL rejected
    entry.write_text(
        "<!DOCTYPE html><html><head>"
        '<script src="https://cdn.example.com/vue.js"></script>'
        "</head></html>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="external URL"):
        _verify_v2_bundle(v2)

    # 4. Root-absolute path rejected
    entry.write_text(
        "<!DOCTYPE html><html><head>"
        '<script type="module" src="/assets/app.js"></script>'
        "</head></html>",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="root-absolute"):
        _verify_v2_bundle(v2)

    # 5. Valid relative bundle passes
    (static / "render.css").write_text("body {}", encoding="utf-8")
    (v2 / "assets").mkdir()
    (v2 / "assets" / "app.js").write_text("console.log('ok');", encoding="utf-8")
    entry.write_text(
        "<!DOCTYPE html><html><head>"
        '<link rel="stylesheet" href="../render.css">'
        '<script type="module" src="./assets/app.js"></script>'
        "</head></html>",
        encoding="utf-8",
    )
    resolved = _verify_v2_bundle(v2)
    assert len(resolved) == 2


def test_built_v2_artifacts_and_wheel_cold_install_layout(tmp_path: Path) -> None:
    if not (V2_DIR / "app.html").is_file():
        pytest.skip("v2/app.html not built in this checkout; run ./scripts/build-console.ps1")

    resolved = _verify_v2_bundle(V2_DIR)
    assert any(p.parent.name == "assets" for p in resolved)

    wheels = sorted(
        (ROOT / "dist").glob("orchestra_agents-*.whl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not wheels:
        pytest.skip("no built wheel in dist/; run ./scripts/build-console.ps1 -Wheel")

    with zipfile.ZipFile(wheels[0]) as zf:
        names = set(zf.namelist())
        assert "orchestra/console/static/v2/app.html" in names
        assert not any(name.startswith("frontend/console/") for name in names)
        assert not any("node_modules/" in name for name in names)

        # Simulate offline cold install extraction without Node
        zf.extractall(tmp_path)

    extracted_v2 = tmp_path / "orchestra" / "console" / "static" / "v2"
    extracted_static = tmp_path / "orchestra" / "console" / "static"
    assert (extracted_static / "render.css").is_file()
    _verify_v2_bundle(extracted_v2)
