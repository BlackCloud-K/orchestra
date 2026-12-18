"""Pick the tests related to a change, for the task and round levels of scripts/check.ps1.

Usage:
    uv run python scripts/select_tests.py --level task|round [--base REF] [FILE ...]

Without FILE arguments the changed files are those between ``git merge-base BASE HEAD`` and the
working tree (committed, staged, unstaged and untracked). Output, one per line:

    tests/unit/test_x.py ...   the selected test files
    ALL                        the change touches shared configuration: run everything
    (nothing)                  no test is related (for example a docs-only change)

With ``--cov-dirs`` it prints the folders of the changed source modules instead (for --cov).

Levels:
    task   changed test files, plus tests that import a changed module or a module that
           imports it (package re-exports and test helpers such as ``support.py`` are free).
    round  as task, but following imports transitively through ``src/orchestra``: a test is
           selected when anything it imports depends, at any depth, on a changed module.
"""

from __future__ import annotations

import argparse
import ast
import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
TESTS = ROOT / "tests"
PACKAGE = "orchestra"

# A change to any of these can affect every test.
EVERYTHING = frozenset({"pyproject.toml", "uv.lock", "tests/conftest.py"})

# How far a change travels up the source import graph before tests are picked.
LEVEL_HOPS: dict[str, int | None] = {"task": 1, "round": None}


# ---------------------------------------------------------------- module graph


def module_name(path: Path, base: Path) -> str:
    parts = list(path.relative_to(base).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def imported_names(path: Path, own: str, known: set[str]) -> set[str]:
    """Modules in ``known`` that ``path`` (module ``own``) imports."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    except (SyntaxError, UnicodeDecodeError):
        return set()
    is_package = path.name == "__init__.py"
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                found |= _resolve(alias.name, known)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = own.split(".") if is_package else own.split(".")[:-1]
                anchor = anchor[: len(anchor) - (node.level - 1)] if node.level > 1 else anchor
                base = ".".join([*anchor, base] if base else anchor)
            found |= _resolve(base, known)
            for alias in node.names:
                found |= _resolve(f"{base}.{alias.name}", known)
    found.discard(own)
    return found


def _resolve(name: str, known: set[str]) -> set[str]:
    """The longest known module that ``name`` refers to (``a.b.c`` may be attribute ``c``)."""
    parts = name.split(".")
    while parts:
        candidate = ".".join(parts)
        if candidate in known:
            return {candidate}
        parts.pop()
    return set()


class Graph:
    """Imports among source modules, test helpers and test files."""

    def __init__(self, root: Path = ROOT) -> None:
        src, tests = root / "src", root / "tests"
        self.root = root
        self.src_files = {module_name(p, src): p for p in (src / PACKAGE).rglob("*.py")}
        self.helper_files = {p.stem: p for p in tests.glob("*.py") if p.name != "conftest.py"}
        self.test_files = sorted(
            p for p in tests.rglob("test_*.py") if "live" not in p.relative_to(tests).parts
        )
        known = set(self.src_files) | set(self.helper_files)
        self.deps: dict[str, set[str]] = {}
        for name, path in self.src_files.items():
            self.deps[name] = imported_names(path, name, known)
        for name, path in self.helper_files.items():
            text = path.read_text(encoding="utf-8")
            # Helpers also name other helpers as files (fake CLIs are run by path).
            mentioned = {h for h in self.helper_files if h != name and f"{h}.py" in text}
            self.deps[name] = imported_names(path, name, known) | mentioned
        self.free = set(self.helper_files) | {
            n for n, p in self.src_files.items() if p.name == "__init__.py"
        }
        self.test_deps: dict[Path, set[str]] = {
            path: imported_names(path, module_name(path, tests), known) for path in self.test_files
        }

    def dependents(self, changed: set[str], *, hops: int | None) -> set[str]:
        """Modules that depend on ``changed`` within ``hops`` source-import steps (``None``: any
        depth). Package ``__init__`` re-exports and test helpers never count as a step."""
        hit = changed | self._free_closure(changed)
        frontier = set(hit)
        step = 0
        while frontier and (hops is None or step < hops):
            step += 1
            reached = {n for n, deps in self.deps.items() if n not in hit and deps & frontier}
            reached |= self._free_closure(hit | reached)
            hit |= reached
            frontier = reached
        return hit

    def _free_closure(self, hit: set[str]) -> set[str]:
        """Helpers and package ``__init__`` modules that depend, through each other only, on
        anything in ``hit``."""
        found: set[str] = set()
        grew = True
        while grew:
            grew = False
            for name in self.free:
                if name not in hit and name not in found and self.deps[name] & (hit | found):
                    found.add(name)
                    grew = True
        return found

    def related_tests(self, changed: set[str], *, hops: int | None) -> list[Path]:
        hit = self.dependents(changed, hops=hops)
        return [path for path, deps in self.test_deps.items() if deps & hit]


# ---------------------------------------------------------------- selection


def select(files: Iterable[str], level: str, root: Path = ROOT) -> list[str] | None:
    """Test files (relative, POSIX) for the changed ``files``; ``None`` means run everything."""
    rels = sorted({f.replace("\\", "/") for f in files})
    if any(rel in EVERYTHING for rel in rels):
        return None
    graph = Graph(root)
    by_path = {p.relative_to(root).as_posix(): n for n, p in graph.src_files.items()}
    helper_paths = {p.relative_to(root).as_posix(): n for n, p in graph.helper_files.items()}
    changed: set[str] = set()
    chosen: set[Path] = set()
    for rel in rels:
        path = root / rel
        if rel in by_path:
            changed.add(by_path[rel])
        elif rel in helper_paths:
            changed.add(helper_paths[rel])
        elif rel.startswith(f"src/{PACKAGE}/"):
            # Data files (skills, default configs) belong to the modules of their package.
            changed |= _package_modules(graph, path, root)
        elif rel.startswith("tests/") and path.name.startswith("test_") and path.exists():
            chosen.add(path)
        elif rel.startswith("scripts/") and rel.endswith(".py"):
            chosen |= {p for p in graph.test_files if path.name in p.read_text(encoding="utf-8")}
    chosen |= set(graph.related_tests(changed, hops=LEVEL_HOPS[level]))
    return sorted(p.relative_to(root).as_posix() for p in chosen)


def _package_modules(graph: Graph, path: Path, root: Path) -> set[str]:
    """Owners of data file ``path``: modules of its package that name its top-level entry (for
    ``defaults/skills/x/SKILL.md`` that is ``"skills"``), plus modules elsewhere that name both
    the package and that entry."""
    src = root / "src"
    folder = path.parent
    while folder != src and not (folder / "__init__.py").exists():
        folder = folder.parent
    if folder == src:
        return set()
    dotted = module_name(folder / "__init__.py", src)
    entry = f'"{path.relative_to(folder).parts[0]}"'
    owners: set[str] = set()
    for name, file in graph.src_files.items():
        text = file.read_text(encoding="utf-8")
        if entry in text and (file.parent == folder or f'"{dotted}"' in text):
            owners.add(name)
    return owners


def changed_packages(files: Iterable[str], root: Path = ROOT) -> list[str]:
    """Folders (relative, POSIX) of the changed source modules, for ``--cov``."""
    src = root / "src" / PACKAGE
    folders = {
        (root / rel).parent.relative_to(root).as_posix()
        for rel in (f.replace("\\", "/") for f in files)
        if rel.endswith(".py") and (root / rel).resolve().is_relative_to(src.resolve())
    }
    return sorted(folders)


# ---------------------------------------------------------------- git


def git(*args: str, root: Path = ROOT) -> str:
    exe = shutil.which("git")
    if exe is None:
        raise SystemExit("git was not found on PATH. Install Git or pass the files explicitly.")
    done = subprocess.run(  # noqa: S603 - the local Git with fixed arguments
        [exe, *args], cwd=root, capture_output=True, text=True, encoding="utf-8", check=False
    )
    if done.returncode != 0:
        raise SystemExit(
            f"git {' '.join(args)} failed: {done.stderr.strip()}. "
            "Pass --base with an existing ref, or list the files explicitly."
        )
    return done.stdout


def changed_files(base: str, root: Path = ROOT) -> list[str]:
    fork = git("merge-base", base, "HEAD", root=root).strip()
    names = git("diff", "--name-only", fork, root=root).split()
    names += git("ls-files", "--others", "--exclude-standard", root=root).split()
    return sorted(set(names))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pick the tests related to a change.")
    parser.add_argument("--level", choices=("task", "round"), default="task")
    parser.add_argument("--base", default="main", help="ref the change is measured from")
    parser.add_argument("--cov-dirs", action="store_true", help="print changed folders")
    parser.add_argument("files", nargs="*", help="changed files (default: from git)")
    args = parser.parse_args(argv)
    files: list[str] = args.files or changed_files(args.base)
    if args.cov_dirs:
        lines = changed_packages(files)
    else:
        picked = select(files, args.level)
        lines = ["ALL"] if picked is None else picked
    sys.stdout.write("".join(f"{line}\n" for line in lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
