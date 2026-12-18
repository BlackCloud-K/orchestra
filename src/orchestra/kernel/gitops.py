"""Worktree lifecycle and scope checks for execution tasks (architecture 3.13)."""

import asyncio
import hashlib
import os
import shutil
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from functools import cache
from pathlib import Path

from orchestra.drivers.process import NO_WINDOW
from orchestra.schemas.common import MissionId, TaskId
from orchestra.schemas.payloads import RepoInitProposal

MAX_WORKTREE_PATH = 128

_TASK_DIR = ".orchestra-task"
_EXCLUDE = f"/{_TASK_DIR}/"
_CACHE_EXCLUDES = ("__pycache__/", "*.pyc", ".pytest_cache/", ".mypy_cache/", ".ruff_cache/")
"""Files tools generate on their own. A project without a ``.gitignore`` would see them as the
worker's changes (out of scope) and commit them, so the kernel ignores them in task checkouts."""
WORKER_SKILL = "orchestra-worker"
_BLOCKED_PUSH_URL = "orchestra-disabled::push"

KERNEL_NAME = "Orchestra"
KERNEL_EMAIL = "orchestra@localhost"
_KERNEL_GIT_ENV = {
    # The kernel commits and merges as itself, whatever the user's Git configuration says. The
    # configuration is never read or changed: these variables apply to this one process.
    "GIT_AUTHOR_NAME": KERNEL_NAME,
    "GIT_AUTHOR_EMAIL": KERNEL_EMAIL,
    "GIT_COMMITTER_NAME": KERNEL_NAME,
    "GIT_COMMITTER_EMAIL": KERNEL_EMAIL,
    "GIT_CONFIG_COUNT": "1",
    "GIT_CONFIG_KEY_0": "commit.gpgsign",
    "GIT_CONFIG_VALUE_0": "false",
}
_MARKERS = (b"<<<<<<< ", b">>>>>>> ")


class GitOpsError(RuntimeError):
    """A Git operation could not safely complete."""


PROTECTED_BRANCHES = frozenset({"main", "master", "trunk", "develop", "HEAD"})
"""Branches the kernel never merges into: merging into the user's mainline is a red line
(DEC-03) that only the user crosses."""
MAX_DIFF_BYTES = 256 * 1024
"""A task diff longer than this is cut, with a note, so one answer stays readable (MCP-07)."""

DEFAULT_REPO_INIT_MESSAGE = "chore: initialize repository for Orchestra"
MAX_REPO_INIT_PREVIEW = 20
MAX_REPO_INIT_FILE_BYTES = 10 * 1024 * 1024
_ORCHESTRA_RUNTIME_FILES = frozenset(
    {"events.jsonl", "snapshot.json", "console-prefs.json", "console-prefs.json.tmp"}
)
_ORCHESTRA_RUNTIME_DIRS = frozenset({"runs", "brains"})
_CREDENTIAL_EXACT_NAMES = frozenset(
    {".env", "auth.json", ".credentials.json", "credentials.json", "id_rsa", "id_ed25519"}
)
_CREDENTIAL_SUFFIXES = (".pem", ".key")
_ENV_EXAMPLE_NAMES = frozenset({".env.example", ".env.sample", ".env.template"})
_WALK_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__"})


class RepoStatus(StrEnum):
    """Whether ``project`` is a Git repository with at least one commit."""

    READY = "ready"
    NOT_GIT_REPO = "not_git_repo"
    NO_COMMITS = "no_commits"


def check_repo_ready(project: Path) -> RepoStatus:
    """Detect whether ``project`` is a Git repo with a commit, without parsing git errors."""
    resolved = project.resolve()
    top = _git(resolved, "rev-parse", "--show-toplevel", accepted=(0, 128))
    if top.returncode != 0:
        return RepoStatus.NOT_GIT_REPO
    top_path = Path(os.fsdecode(top.stdout.rstrip(b"\r\n"))).resolve()
    if top_path != resolved:
        return RepoStatus.NOT_GIT_REPO
    head = _git(resolved, "rev-parse", "--verify", "--quiet", "HEAD", accepted=(0, 1))
    if head.returncode != 0:
        return RepoStatus.NO_COMMITS
    return RepoStatus.READY


def repo_not_ready_detail(status: RepoStatus) -> str:
    """Chinese explanation and next step when a project repo is not ready for worktrees."""
    match status:
        case RepoStatus.NOT_GIT_REPO:
            return (
                "项目目录还不是 Git 仓库, 工单需要从 Git 提交建立工作目录. "
                "请让总指挥发起 'repo_init_request' (初始化仓库) 审批, "
                "或自己执行 git init 并做一次提交."
            )
        case RepoStatus.NO_COMMITS:
            return (
                "项目还没有任何 Git 提交, 工单需要从一个提交建立工作目录. "
                "请让总指挥发起 'repo_init_request' (初始化仓库) 审批, 或自己做一次提交."
            )
        case RepoStatus.READY:
            return ""


def _is_orchestra_runtime(rel: str) -> bool:
    parts = rel.split("/")
    if parts[0] != ".orchestra" or len(parts) < 2:
        return False
    if parts[1] in _ORCHESTRA_RUNTIME_DIRS:
        return True
    return len(parts) == 2 and (parts[1] in _ORCHESTRA_RUNTIME_FILES or parts[1].endswith(".lock"))


def _is_credential_file(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1].casefold()
    if name in _ENV_EXAMPLE_NAMES:
        return False
    if name in _CREDENTIAL_EXACT_NAMES or name.startswith(".env."):
        return True
    return any(name.endswith(suffix) for suffix in _CREDENTIAL_SUFFIXES)


def _walk_project_files(project: Path) -> list[str]:
    found: list[str] = []
    for root, dirs, files in os.walk(project):
        dirs[:] = sorted(d for d in dirs if d not in _WALK_SKIP_DIRS)
        rel_root = Path(root).relative_to(project)
        if rel_root.parts and rel_root.parts[0] == ".orchestra":
            dirs[:] = [d for d in dirs if d not in _ORCHESTRA_RUNTIME_DIRS]
        for filename in sorted(files):
            rel = (rel_root / filename).as_posix()
            if not _is_orchestra_runtime(rel):
                found.append(rel)
    return found


def _collect_repo_init_files(
    project: Path, *, use_git: bool
) -> tuple[list[str], list[str], list[str]]:
    if use_git:
        candidates = sorted(
            _paths(
                _git(project, "ls-files", "--cached", "--others", "--exclude-standard", "-z").stdout
            )
        )
    else:
        candidates = _walk_project_files(project)

    commit_files: list[str] = []
    excluded_credentials: list[str] = []
    excluded_large: list[str] = []
    for rel in candidates:
        if _is_orchestra_runtime(rel):
            continue
        if _is_credential_file(rel):
            excluded_credentials.append(rel)
            continue
        try:
            size = (project / rel).stat().st_size
        except OSError:
            continue
        if size > MAX_REPO_INIT_FILE_BYTES:
            excluded_large.append(rel)
            continue
        commit_files.append(rel)
    return commit_files, excluded_credentials, excluded_large


def plan_repo_init(project: Path, *, commit_message: str | None = None) -> RepoInitProposal:
    """Inspect ``project`` and build a preview of the initial commit for user approval."""
    resolved = project.resolve()
    status = check_repo_ready(resolved)
    if status is RepoStatus.READY:
        raise GitOpsError("项目仓库已就绪 (已有 Git 提交), 无需初始化仓库.")
    will_init = status is RepoStatus.NOT_GIT_REPO
    commit_files, excluded_creds, excluded_large = _collect_repo_init_files(
        resolved, use_git=not will_init
    )
    warnings: list[str] = []
    if excluded_creds:
        listed = ", ".join(excluded_creds[:5]) + (" 等" if len(excluded_creds) > 5 else "")
        warnings.append(f"已自动排除敏感凭据文件 ({len(excluded_creds)} 个): {listed}")
    if excluded_large:
        listed = ", ".join(excluded_large[:5]) + (" 等" if len(excluded_large) > 5 else "")
        warnings.append(f"已自动排除超过 10MB 的大文件 ({len(excluded_large)} 个): {listed}")
    message = (commit_message or "").strip() or DEFAULT_REPO_INIT_MESSAGE
    return RepoInitProposal(
        will_init=will_init,
        commit_message=message,
        files=tuple(commit_files[:MAX_REPO_INIT_PREVIEW]),
        total_files=len(commit_files),
        warnings=tuple(warnings),
    )


def execute_repo_init(project: Path, plan: RepoInitProposal) -> str | None:
    """Initialize Git if needed and create the first commit, skipping excluded files."""
    resolved = project.resolve()
    status = check_repo_ready(resolved)
    if status is RepoStatus.READY:
        return None
    if status is RepoStatus.NOT_GIT_REPO:
        _git(resolved, "init")
    commit_files, _, _ = _collect_repo_init_files(resolved, use_git=True)
    batch_size = 100
    for start in range(0, len(commit_files), batch_size):
        _git(resolved, "add", "--", *commit_files[start : start + batch_size])
    has_staged = _git(resolved, "diff", "--cached", "--quiet", accepted=(0, 1)).returncode == 1
    if has_staged:
        _git(resolved, "commit", "-m", plan.commit_message, env=_KERNEL_GIT_ENV)
    else:
        _git(resolved, "commit", "--allow-empty", "-m", plan.commit_message, env=_KERNEL_GIT_ENV)
    return _git(resolved, "rev-parse", "HEAD").stdout.decode("ascii").strip()


def integration_branch(mission: MissionId) -> str:
    """The branch the kernel merges verified work into.

    It is always ``orchestra/<mission>/integration``. The kernel has no other merge target, so
    "merge into main" (DEC-03) cannot happen; this check keeps it that way if the naming ever
    changes.
    """
    branch = f"orchestra/{mission}/integration"
    if branch in PROTECTED_BRANCHES or not branch.startswith("orchestra/"):
        raise GitOpsError(
            f"Refusing to merge into {branch}: merging into the project's mainline is a red "
            "line. Merge the integration branch yourself after reviewing it."
        )
    return branch


@dataclass(frozen=True, slots=True)
class MergeResult:
    commit: str | None
    conflicts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MainlineMerge:
    """How a merge into the project's mainline ended (T-069)."""

    mainline: str
    """The branch checked out in the project directory."""
    branch: str
    """The integration branch that was merged."""
    commit: str | None = None
    """The mainline tip after the merge; ``None`` when it was not done."""
    fast_forward: bool = False
    already_merged: bool = False
    conflicts: tuple[str, ...] = ()
    reason: str = ""
    """Why it was not done, when it was not."""
    skills_committed: tuple[str, ...] = ()
    """Orchestra skill files the kernel committed on the mainline first (T-078)."""


class MainlineRefusedError(GitOpsError):
    """The mainline cannot take the merge now. The checkout is untouched; ``hint`` says what the
    user can do about it (NFR-20)."""

    def __init__(self, reason: str, hint: str) -> None:
        super().__init__(f"{reason}. {hint}")
        self.reason = reason
        self.hint = hint


_INTERRUPTED_MARKERS = (
    "MERGE_HEAD",
    "CHERRY_PICK_HEAD",
    "REVERT_HEAD",
    "rebase-merge",
    "rebase-apply",
)


def _path_parts(path: str) -> tuple[str, ...]:
    return tuple(part for part in path.replace("\\", "/").split("/") if part not in ("", "."))


def _matches(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    @cache
    def match(i: int, j: int) -> bool:
        if j == len(pattern):
            return i == len(parts)
        if pattern[j] == "**":
            return match(i, j + 1) or (i < len(parts) and match(i + 1, j))
        return i < len(parts) and fnmatchcase(parts[i], pattern[j]) and match(i + 1, j + 1)

    return match(0, 0)


def normalize_paths(paths: Iterable[str]) -> tuple[str, ...]:
    """Return sorted, unique paths with slash separators and no ``.`` segments."""
    return tuple(sorted({"/".join(_path_parts(path)) for path in paths} - {""}))


def _scope_pattern(pattern: str) -> tuple[str, ...]:
    """A ``paths_allowed`` entry as glob segments. One ending in a separator names a directory
    and covers every file under it: ``sim/`` is ``sim/**`` (T-066). Any other entry is matched
    as it is, so a bare ``sim`` names only a file or directory entry called ``sim``."""
    parts = _path_parts(pattern)
    return (*parts, "**") if parts and pattern.endswith(("/", "\\")) else parts


def out_of_scope(paths: Iterable[str], paths_allowed: Iterable[str]) -> tuple[str, ...]:
    """Return sorted, unique out-of-scope paths, with slash separators."""
    patterns = tuple(_scope_pattern(pattern) for pattern in paths_allowed)
    normalized = {"/".join(_path_parts(path)) for path in paths}
    return tuple(
        path
        for path in sorted(normalized)
        if not any(_matches(tuple(path.split("/")), pattern) for pattern in patterns)
    )


def _git(
    cwd: Path,
    *args: str,
    accepted: Sequence[int] = (0,),
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    executable = shutil.which("git")
    if executable is None:
        raise GitOpsError("Git is missing from PATH. Install Git or correct PATH, then retry.")
    try:
        result = subprocess.run(  # noqa: S603
            (executable, "--literal-pathspecs", *args),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
            env=None if env is None else {**os.environ, **env},
            creationflags=NO_WINDOW,
        )
    except OSError as exc:
        raise GitOpsError(f"Cannot start Git in {cwd}: {exc}. Check Git and the worktree.") from exc
    if result.returncode not in accepted:
        detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
        raise GitOpsError(
            f"Git {args[0]} in {cwd} failed ({result.returncode}): {detail}. "
            "Inspect the Git state and permissions, then retry."
        )
    return result


def _new_file_patch(file: Path, name: str) -> str:
    """A unified diff that adds ``file`` (``git diff`` does not show untracked files)."""
    try:
        content = file.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError):
        return f"diff --git a/{name} b/{name}\nnew file\nBinary or unreadable file {name}\n"
    lines = content.splitlines()
    body = "".join(f"+{line}\n" for line in lines)
    return (
        f"diff --git a/{name} b/{name}\nnew file mode 100644\n--- /dev/null\n+++ b/{name}\n"
        f"@@ -0,0 +1,{len(lines)} @@\n{body}"
    )


def _status_paths(output: bytes) -> list[str]:
    """The paths of ``git status --porcelain=v1 -z``: ``XY path``, and a rename's origin."""
    entries = output.split(b"\0")
    paths: list[str] = []
    index = 0
    while index < len(entries):
        entry = entries[index]
        index += 1
        if len(entry) < 4:
            continue
        paths.append(os.fsdecode(entry[3:]).replace("\\", "/"))
        if entry[:1] in (b"R", b"C") or entry[1:2] in (b"R", b"C"):
            index += 1  # the origin of a rename follows as its own entry
    return paths


def _paths(output: bytes) -> set[str]:
    return {os.fsdecode(path) for path in output.split(b"\0") if path}


def _metadata(path: str) -> bool:
    return path.partition("/")[0].casefold() == _TASK_DIR


def _worker_skill(path: str) -> bool:
    """An installed ``<vendor dir>/skills/orchestra-worker/...`` file (kernel-owned)."""
    parts = _path_parts(path)
    return len(parts) > 3 and parts[1] == "skills" and parts[2] == WORKER_SKILL


def _has_markers(path: Path) -> bool:
    try:
        lines = path.read_bytes().splitlines()
    except OSError:
        return False
    return all(any(line.startswith(marker) for line in lines) for marker in _MARKERS)


def _append_git_rule(path: Path, rule: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    existing = path.read_bytes() if path.exists() else b""
    encoded = rule.encode("utf-8")
    if encoded not in existing.splitlines():
        with path.open("ab") as stream:
            stream.write(b"\n" if existing and not existing.endswith(b"\n") else b"")
            stream.write(encoded + b"\n")


def merge_mainline(project: Path, mission: MissionId) -> MainlineMerge:
    """Merge ``mission``'s integration branch into the branch checked out in the project
    directory (T-069), the one thing the kernel does to the user's own branch.

    It fast-forwards when it can and makes a merge commit when it cannot. It refuses to touch
    a checkout with uncommitted changes to tracked files or one in the middle of another
    operation, and a merge with conflicts is aborted so the checkout is as it was. It never
    pushes and never deletes a branch.
    """
    return _merge_mainline(project, mission)


def _shipped_skill_files() -> dict[str, str]:
    """Project-relative path to shipped text of every skill file ``plugin install`` writes."""
    from orchestra.cli.plugin import shipped_skill_files  # noqa: PLC0415 - cli imports kernel

    return shipped_skill_files()


def _mainline_target(project: Path, mission: MissionId) -> tuple[str, str, tuple[str, ...]]:
    branch = integration_branch(mission)
    found = _git(
        project, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", accepted=(0, 1)
    )
    if found.returncode:
        raise MainlineRefusedError(
            f"mission {mission} has no integration branch ({branch}) yet",
            "Only work merged into the integration branch can go to the mainline: merge a "
            "verified task of that mission with integration_request first",
        )
    head = _git(project, "symbolic-ref", "-q", "HEAD", accepted=(0, 1)).stdout
    ref = os.fsdecode(head).strip()
    if not ref.startswith("refs/heads/"):
        raise MainlineRefusedError(
            f"the project directory {project} has no branch checked out (detached HEAD)",
            "Check out your mainline branch there (git switch <branch>), then ask again",
        )
    mainline = ref.removeprefix("refs/heads/")
    if mainline.startswith("orchestra/"):
        raise MainlineRefusedError(
            f"the project directory has the Orchestra branch {mainline} checked out, "
            "not your mainline",
            "Check out your mainline branch there (git switch <branch>), then ask again",
        )
    for marker in _INTERRUPTED_MARKERS:
        raw = _git(project, "rev-parse", "--git-path", marker).stdout
        if (project / os.fsdecode(raw.rstrip(b"\r\n"))).exists():
            raise MainlineRefusedError(
                f"the project directory is in the middle of a Git operation ({marker})",
                "Finish or abort it (git merge --abort, git rebase --abort, ...), then ask again",
            )
    dirty = sorted(
        path
        for path in _status_paths(
            _git(project, "status", "--porcelain=v1", "--untracked-files=no", "-z").stdout
        )
        if not _is_orchestra_runtime(path)
    )
    skills: tuple[str, ...] = ()
    if dirty and _only_shipped_skills(project, dirty):
        skills, dirty = tuple(dirty), []
    if dirty:
        listed = ", ".join(dirty[:5]) + (f" and {len(dirty) - 5} more" if len(dirty) > 5 else "")
        raise MainlineRefusedError(
            f"{mainline} has uncommitted changes to tracked files ({listed})",
            "Commit or stash them (git stash), then ask again; the merge changes the files "
            "in your working tree and is not done over unsaved work",
        )
    return mainline, branch, skills


def _only_shipped_skills(project: Path, dirty: Sequence[str]) -> bool:
    """Every dirty path is an Orchestra skill file whose content is the shipped text (T-078)."""
    shipped = _shipped_skill_files()
    for path in dirty:
        wanted = shipped.get(path)
        if wanted is None:
            return False
        try:
            current = (project / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            return False
        if current != wanted:
            return False
    return True


def _commit_skills(project: Path, paths: tuple[str, ...]) -> None:
    _git(project, "add", "--", *paths)
    _git(
        project,
        "commit",
        "-m",
        "chore: refresh Orchestra skills",
        "--only",
        "--",
        *paths,
        env=_KERNEL_GIT_ENV,
    )


def _merge_mainline(project: Path, mission: MissionId) -> MainlineMerge:
    mainline, branch, skills = _mainline_target(project, mission)
    if skills:
        _commit_skills(project, skills)
    tip = _git(project, "rev-parse", "HEAD").stdout.decode("ascii").strip()
    source = f"refs/heads/{branch}"
    contained = _git(project, "merge-base", "--is-ancestor", source, "HEAD", accepted=(0, 1))
    if contained.returncode == 0:
        return MainlineMerge(mainline, branch, tip, already_merged=True, skills_committed=skills)
    fast = (
        _git(project, "merge-base", "--is-ancestor", "HEAD", source, accepted=(0, 1)).returncode
        == 0
    )
    result = _git(
        project, "merge", "--ff", "--no-edit", source, accepted=(0, 1), env=_KERNEL_GIT_ENV
    )
    if result.returncode == 0:
        commit = _git(project, "rev-parse", "HEAD").stdout.decode("ascii").strip()
        return MainlineMerge(mainline, branch, commit, fast_forward=fast, skills_committed=skills)
    merging = _git(project, "rev-parse", "-q", "--verify", "MERGE_HEAD", accepted=(0, 1))
    conflicts: set[str] = set()
    if merging.returncode == 0:
        conflicts = _paths(_git(project, "diff", "--name-only", "--diff-filter=U", "-z").stdout)
        _git(project, "merge", "--abort")
    after = _git(project, "rev-parse", "HEAD").stdout.decode("ascii").strip()
    left = _status_paths(
        _git(project, "status", "--porcelain=v1", "--untracked-files=no", "-z").stdout
    )
    if after != tip or [p for p in left if not _is_orchestra_runtime(p)]:
        raise GitOpsError(
            f"The merge into {mainline} could not be undone cleanly. Inspect {project} with "
            "git status before doing anything else."
        )
    if conflicts:
        return MainlineMerge(
            mainline,
            branch,
            conflicts=tuple(sorted(conflicts)),
            reason=f"{branch} conflicts with {mainline} in {', '.join(sorted(conflicts))}",
        )
    detail = (result.stderr or result.stdout).decode("utf-8", errors="replace").strip()
    return MainlineMerge(mainline, branch, reason=f"Git refused the merge: {detail}")


class GitOps:
    """Operate on one project. Share this instance among the kernel's effect handlers."""

    def __init__(self, project: Path, worktree_root: Path) -> None:
        self._project = project
        self._root = worktree_root
        self._lock = asyncio.Lock()

    async def _run[T](self, operation: Callable[[], T]) -> T:
        async with self._lock:
            worker = asyncio.create_task(asyncio.to_thread(operation))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                await worker
                raise

    def _location(self, name: str) -> Path:
        if not name or name in {".", ".."} or any(char in name for char in "/\\:"):
            raise GitOpsError(f"Invalid worktree name {name!r}. Supply a single identifier.")
        identity = os.path.normcase(str(self._project.resolve()))
        key = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:8]
        return self._root.resolve() / key / name

    def _ensure_branch(self, branch: str, start: str) -> None:
        ref = f"refs/heads/{branch}"
        _git(self._project, "check-ref-format", ref)
        exists = _git(self._project, "show-ref", "--verify", "--quiet", ref, accepted=(0, 1))
        if exists.returncode == 1:
            _git(self._project, "branch", "--", branch, start)

    async def create_integration(self, mission: MissionId, baseline: str) -> str:
        """Create the integration branch once, preserving its tip on retries."""
        branch = integration_branch(mission)
        await self._run(lambda: self._ensure_branch(branch, baseline))
        return branch

    def _common_dir(self, path: Path) -> Path:
        raw = _git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout
        return Path(os.fsdecode(raw.rstrip(b"\r\n"))).resolve()

    def _check_checkout(self, path: Path, branch: str, *, allow_detached: bool = False) -> None:
        top = _git(path, "rev-parse", "--show-toplevel").stdout
        head = _git(path, "symbolic-ref", "-q", "HEAD", accepted=(0, 1)).stdout
        if (
            Path(os.fsdecode(top.rstrip(b"\r\n"))).resolve() != path
            or self._common_dir(path) != self._common_dir(self._project)
            or (head.strip() != f"refs/heads/{branch}".encode() and (head or not allow_detached))
        ):
            raise GitOpsError(f"{path} is not the expected checkout of {branch}. Inspect it first.")

    @staticmethod
    def _check_path_length(path: Path) -> None:
        if len(str(path)) > MAX_WORKTREE_PATH:
            raise GitOpsError(
                f"Worktree path {path} exceeds the {MAX_WORKTREE_PATH}-character limit. "
                "Use a shorter Orchestra worktree root and retry."
            )

    def _ensure_checkout(self, path: Path, branch: str) -> None:
        if not path.exists():
            self._check_path_length(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            _git(self._project, "worktree", "add", "--", str(path), branch)
        self._check_checkout(path, branch)

    def _configure_task(self, path: Path) -> None:
        info = self._common_dir(path) / "info"
        _append_git_rule(info / "exclude", _EXCLUDE)
        for rule in _CACHE_EXCLUDES:
            _append_git_rule(info / "exclude", rule)
        # Git reads info/attributes from the common Git directory. The filter is required
        # only in task worktrees, so forcing a file into the task index is refused there.
        _append_git_rule(info / "attributes", f"/{_TASK_DIR}/** filter=orchestra-task-metadata")
        _git(self._project, "config", "--local", "extensions.worktreeConfig", "true")
        _git(
            path,
            "config",
            "--worktree",
            "filter.orchestra-task-metadata.clean",
            "echo 'Task metadata cannot be staged. Remove it from the Git pathspec.' >&2; exit 1",
        )
        _git(path, "config", "--worktree", "filter.orchestra-task-metadata.required", "true")
        local_git_dir = _git(path, "rev-parse", "--absolute-git-dir").stdout
        hooks = Path(os.fsdecode(local_git_dir.rstrip(b"\r\n"))) / "orchestra-hooks"
        hooks.mkdir(exist_ok=True)
        hook = hooks / "pre-push"
        hook.write_text(
            "#!/bin/sh\n"
            "echo 'Orchestra task worktrees cannot push. Ask the conductor to integrate.' >&2\n"
            "exit 1\n",
            encoding="utf-8",
            newline="\n",
        )
        hook.chmod(0o755)
        _git(path, "config", "--worktree", "core.hooksPath", str(hooks))
        for remote in _git(path, "remote").stdout.decode("utf-8").splitlines():
            _git(
                path,
                "config",
                "--worktree",
                "--replace-all",
                f"remote.{remote}.pushurl",
                _BLOCKED_PUSH_URL,
            )

    async def create_task(
        self, mission: MissionId, task: TaskId, *, start: str | None = None
    ) -> Path:
        """Create or reuse a task checkout, applying push and metadata configuration."""

        def create() -> Path:
            path = self._location(task)
            if not path.exists():
                self._check_path_length(path)
            branch = f"orchestra/{mission}/{task}"
            self._ensure_branch(branch, start or f"refs/heads/orchestra/{mission}/integration")
            self._ensure_checkout(path, branch)
            self._configure_task(path)
            return path

        return await self._run(create)

    async def task_worktree(self, mission: MissionId, task: TaskId) -> Path:
        """Locate an existing task checkout without creating or reconfiguring it."""

        def locate() -> Path:
            path = self._location(task)
            self._check_checkout(path, f"orchestra/{mission}/{task}")
            return path

        return await self._run(locate)

    async def changed_files(self, worktree: Path, base: str) -> tuple[str, ...]:
        """Collect committed, staged, working-tree and untracked paths against a base ref."""

        def collect() -> tuple[str, ...]:
            fork = _git(worktree, "merge-base", "--", base, "HEAD").stdout.decode("ascii").strip()
            args = ("diff", "--name-only", "--no-renames", "-z")
            paths = _paths(_git(worktree, *args, fork, "HEAD", "--").stdout)
            paths |= _paths(_git(worktree, *args, "--cached", "--").stdout)
            paths |= _paths(_git(worktree, *args, "--").stdout)
            paths |= _paths(
                _git(worktree, "ls-files", "--others", "--exclude-standard", "-z").stdout
            )
            return tuple(sorted(path for path in paths if not _metadata(path)))

        return await self._run(collect)

    async def task_diff(self, mission: MissionId, task: TaskId) -> str:
        """The task's change against the commit its branch forked from the integration branch.

        Committed work, staged and unstaged edits and untracked files all count, so the diff of
        a task that is still running shows what its worktree holds right now (MCP-07). Kernel
        metadata is left out, and an output over :data:`MAX_DIFF_BYTES` is cut with a note.
        """

        def collect() -> str:
            path = self._location(task)
            self._check_checkout(path, f"orchestra/{mission}/{task}", allow_detached=True)
            base = (
                _git(path, "merge-base", "--", integration_branch(mission), "HEAD")
                .stdout.decode("ascii")
                .strip()
            )
            exclude = f":(exclude,top){_TASK_DIR}"
            patch = _git(
                path, "diff", "--no-color", "--no-renames", base, "--", ".", exclude
            ).stdout.decode("utf-8", errors="replace")
            untracked = sorted(
                name
                for name in _paths(
                    _git(path, "ls-files", "--others", "--exclude-standard", "-z").stdout
                )
                if not _metadata(name) and not _worker_skill(name)
            )
            parts = [patch]
            for name in untracked:
                parts.append(_new_file_patch(path / name, name))
            text = "".join(parts)
            if len(text.encode("utf-8")) > MAX_DIFF_BYTES:
                cut = text.encode("utf-8")[:MAX_DIFF_BYTES].decode("utf-8", errors="ignore")
                text = (
                    cut + f"\n... diff cut at {MAX_DIFF_BYTES} bytes; read the files for the rest\n"
                )
            return text

        return await self._run(collect)

    async def exclude_path(self, worktree: Path, relative: str) -> None:
        """Keep a kernel-installed directory out of status, commits and changed files."""

        def exclude() -> None:
            rule = "/" + "/".join(_path_parts(relative)) + "/"
            _append_git_rule(self._common_dir(worktree) / "info" / "exclude", rule)

        await self._run(exclude)

    async def is_ignored(self, worktree: Path, relative: str) -> bool:
        """Whether Git ignores the path (a tracked file is never ignored)."""

        def check() -> bool:
            # check-ignore rejects the literal-pathspec mode every call here uses.
            args = ("ls-files", "--others", "--ignored", "--exclude-standard", "-z")
            listed = _git(worktree, *args, "--", relative).stdout
            return bool(listed)

        return await self._run(check)

    async def task_ref(self, mission: MissionId, task: TaskId) -> str | None:
        """The full ref of a task's branch, or ``None`` if the task never had a checkout."""

        def find() -> str | None:
            ref = f"refs/heads/orchestra/{mission}/{task}"
            found = _git(self._project, "show-ref", "--verify", "--quiet", ref, accepted=(0, 1))
            return ref if found.returncode == 0 else None

        return await self._run(find)

    async def discard_stray_untracked(
        self, worktree: Path, paths_allowed: Sequence[str]
    ) -> tuple[str, ...]:
        """Delete the untracked files outside ``paths_allowed`` and return their paths (T-072).

        They are the by-products of the executor's own commands (a CSV written to check a
        README). Only files git lists as untracked and not ignored go, never a tracked file,
        kernel metadata or the worker skill; a path that leaves the worktree is left alone.
        """
        return await self._run(lambda: self._discard_stray(worktree, paths_allowed))

    def _discard_stray(self, worktree: Path, paths_allowed: Sequence[str]) -> tuple[str, ...]:
        listed = _paths(_git(worktree, "ls-files", "--others", "--exclude-standard", "-z").stdout)
        candidates = [p for p in listed if not _metadata(p) and not _worker_skill(p)]
        root = worktree.resolve()
        removed: list[str] = []
        for path in out_of_scope(candidates, paths_allowed):
            target = worktree / path
            tracked = _git(worktree, "ls-files", "--error-unmatch", "--", path, accepted=(0, 1))
            if tracked.returncode == 0 or not target.parent.resolve().is_relative_to(root):
                continue
            try:
                target.unlink()
            except OSError as exc:
                raise GitOpsError(
                    f"Cannot remove the stray file {path} from {worktree}: {exc}. "
                    "Close whatever holds it, or delete it by hand, then deliver again."
                ) from exc
            removed.append(path)
            parent = target.parent
            while parent != worktree and not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
        return tuple(removed)

    async def commit_delivery(self, worktree: Path, message: str) -> str | None:
        """Commit what the worker changed on the task branch; return the commit, or ``None``.

        Kernel metadata and the installed worker skill are never committed. Nothing changed means
        no commit. A merge in progress (a conflict task) is completed, and it fails while a
        conflict marker is left in a file that was in conflict.
        """
        return await self._run(lambda: self._commit_delivery(worktree, message))

    def _commit_delivery(self, worktree: Path, message: str) -> str | None:
        merging = _git(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD", accepted=(0, 1))
        merging_now = merging.returncode == 0
        if merging_now:
            unresolved = _paths(
                _git(worktree, "diff", "--name-only", "--diff-filter=U", "-z").stdout
            )
            marked = sorted(path for path in unresolved if _has_markers(worktree / path))
            if marked:
                raise GitOpsError(
                    f"Conflict markers are still in {', '.join(marked)}. Resolve every conflict "
                    "in these files, remove the markers, and deliver again."
                )
        _git(worktree, "add", "-A")
        staged = _paths(_git(worktree, "diff", "--cached", "--name-only", "-z").stdout)
        hidden = sorted(path for path in staged if _metadata(path) or _worker_skill(path))
        if hidden:
            _git(worktree, "reset", "-q", "--", *hidden)
        if not merging_now and staged <= set(hidden):
            return None
        _git(worktree, "commit", "-q", "-m", message, env=_KERNEL_GIT_ENV)
        return _git(worktree, "rev-parse", "HEAD").stdout.decode("ascii").strip()

    async def begin_merge(self, worktree: Path, mission: MissionId, source: TaskId) -> bool:
        """Start merging ``source`` into the task checkout without committing.

        Conflicts stay in the files for the worker to resolve. Return ``False`` if the branch
        is already part of the checkout or a merge is already in progress.
        """
        return await self._run(lambda: self._begin_merge(worktree, mission, source))

    def _begin_merge(self, worktree: Path, mission: MissionId, source: TaskId) -> bool:
        ref = f"refs/heads/orchestra/{mission}/{source}"
        if (
            _git(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD", accepted=(0, 1)).returncode
            == 0
        ):
            return False
        if (
            _git(worktree, "merge-base", "--is-ancestor", ref, "HEAD", accepted=(0, 1)).returncode
            == 0
        ):
            return False
        _git(worktree, "merge", "--no-ff", "--no-commit", ref, accepted=(0, 1), env=_KERNEL_GIT_ENV)
        merging = _git(worktree, "rev-parse", "-q", "--verify", "MERGE_HEAD", accepted=(0, 1))
        if merging.returncode:
            raise GitOpsError(
                f"Could not start merging {ref} into {worktree}. Inspect the Git state there."
            )
        return True

    async def merge_task(self, mission: MissionId, task: TaskId) -> MergeResult:
        """Merge into the integration checkout or abort and report conflicting paths."""
        return await self._run(lambda: self._merge_task(mission, task))

    def _merge_task(self, mission: MissionId, task: TaskId) -> MergeResult:
        path = self._location(f"integration-{mission}")
        self._ensure_checkout(path, integration_branch(mission))
        self._require_clean(path)
        source = f"refs/heads/orchestra/{mission}/{task}"
        metadata_commits = _git(
            path,
            "log",
            "--full-history",
            "-1",
            "--format=%H",
            f"HEAD..{source}",
            "--",
            _TASK_DIR,
        ).stdout
        if metadata_commits or _git(path, "ls-tree", "-z", source, "--", _TASK_DIR).stdout:
            raise GitOpsError(
                f"{source} includes {_TASK_DIR}. Provide a branch without task metadata history."
            )
        if (
            _git(path, "merge-base", "--is-ancestor", source, "HEAD", accepted=(0, 1)).returncode
            == 0
        ):
            return MergeResult(_git(path, "rev-parse", "HEAD").stdout.decode("ascii").strip())
        result = _git(
            path, "merge", "--no-ff", "--no-edit", source, accepted=(0, 1), env=_KERNEL_GIT_ENV
        )
        if result.returncode:
            conflicts = _paths(_git(path, "diff", "--name-only", "--diff-filter=U", "-z").stdout)
            _git(path, "merge", "--abort")
            self._require_clean(path)
            if conflicts:
                return MergeResult(None, tuple(sorted(conflicts)))
            detail = result.stderr.decode("utf-8", errors="replace").strip()
            raise GitOpsError(f"Merge failed: {detail}. Inspect {path}, then retry.")
        return MergeResult(_git(path, "rev-parse", "HEAD").stdout.decode("ascii").strip())

    def _require_clean(self, path: Path) -> None:
        status = _git(path, "status", "--porcelain=v1", "--untracked-files=all", "-z").stdout
        if status:
            raise GitOpsError(f"{path} has uncommitted changes. Preserve them before retrying.")

    async def remove_task(self, mission: MissionId, task: TaskId) -> None:
        """Remove a clean task checkout after verifying its branch keeps HEAD."""

        def remove() -> None:
            path = self._location(task)
            if not path.exists():
                return
            branch = f"orchestra/{mission}/{task}"
            self._check_checkout(path, branch, allow_detached=True)
            self._require_clean(path)
            ignored = _paths(
                _git(path, "ls-files", "--others", "--ignored", "--exclude-standard", "-z").stdout
            )
            if any(not (_metadata(name) or _worker_skill(name)) for name in ignored):
                raise GitOpsError(f"{path} has ignored files. Preserve them before cleanup.")
            tip = _git(
                path,
                "merge-base",
                "--is-ancestor",
                "HEAD",
                f"refs/heads/{branch}",
                accepted=(0, 1),
            )
            if tip.returncode:
                raise GitOpsError(f"HEAD is not on {branch}. Save the commit before cleanup.")
            _git(self._project, "worktree", "remove", "--", str(path))

        await self._run(remove)

    async def repo_status(self) -> RepoStatus:
        """Check whether the project is a Git repository with at least one commit."""
        return await self._run(lambda: check_repo_ready(self._project))
