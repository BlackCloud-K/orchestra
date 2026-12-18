"""Files passed between the kernel and a worker in its task worktree."""

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from itertools import count
from pathlib import Path
from typing import cast

from orchestra.kernel.context import render_context, render_contract
from orchestra.kernel.gitops import normalize_paths
from orchestra.kernel.reducers.state import AttemptRecord, JobState
from orchestra.schemas.common import JobId, TaskId
from orchestra.schemas.payloads import TaskDispatched
from orchestra.schemas.report import DeliveryAudit, WorkerReport
from orchestra.schemas.review import ReviewReport
from orchestra.schemas.spec import TaskSpec

logger = logging.getLogger(__name__)

ATTEMPT_NOTE_LIMIT = 2000
"""Characters of ``attempt.md`` kept in the event log and the state."""


def artifact(worktree: Path, name: str) -> Path:
    """Resolve a kernel-owned path without following a link out of its location."""
    path = worktree.resolve(strict=True) / ".orchestra-task" / name
    if path.resolve() != path:
        raise ValueError(f"{path} uses a link. Restore an ordinary task artifact path.")
    return path


def prepare(
    worktree: Path,
    spec: TaskSpec,
    route: TaskDispatched,
    upstream: Mapping[TaskId, WorkerReport],
    audits: Mapping[TaskId, DeliveryAudit] | None = None,
    *,
    history: Sequence[tuple[TaskId, AttemptRecord]] = (),
    answer: str | None = None,
    retry: str | None = None,
    jobs: Sequence[tuple[JobId, JobState]] = (),
) -> tuple[str, str]:
    """Write the inputs and preserve any previous report before sending a new turn.

    ``history`` and ``answer`` go into ``context.md`` of a session that starts fresh; ``retry``
    goes into it whether or not the session is a new one. ``jobs`` are the background jobs whose
    end released the task; the contract names their output.
    """
    context = render_context(spec, upstream, audits, history, answer, retry=retry)
    contract = render_contract(spec, route, jobs)
    artifact(worktree, "report.json").parent.mkdir(parents=True, exist_ok=True)
    for stem, suffix in (("report", ".json"), ("attempt", ".md")):
        current = artifact(worktree, stem + suffix)
        if current.exists():
            for index in count(1):
                archived = artifact(worktree, f"{stem}.previous-{index}{suffix}")
                if not archived.exists():
                    current.rename(archived)
                    break

    for name, content in (
        ("spec.json", spec.model_dump_json(indent=2) + "\n"),
        ("context.md", context),
        ("contract.md", contract),
    ):
        artifact(worktree, name).write_text(content, encoding="utf-8", newline="\n")
    return context, contract


def read_attempt_note(worktree: Path) -> str | None:
    """An excerpt of ``attempt.md``, or ``None`` if there is no readable, non-empty one."""
    try:
        text = artifact(worktree, "attempt.md").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    return text[:ATTEMPT_NOTE_LIMIT] if text.strip() else None


def _json_bytes(path: Path) -> bytes:
    """A JSON file's bytes without a leading UTF-8 BOM (PowerShell writes one by default)."""
    return path.read_bytes().removeprefix(b"\xef\xbb\xbf")


def read_report(worktree: Path, task: TaskId) -> WorkerReport:
    path = artifact(worktree, "report.json")
    report = WorkerReport.model_validate_json(_json_bytes(path))
    if report.task != task:
        raise ValueError(
            f"{path} names {report.task}, expected {task}. Correct the report task ID."
        )
    return report


def normalize_review(data: object) -> tuple[object, tuple[str, ...]]:
    """Repair small, safely fixable slips in a parsed ``review.json``; return it and the repairs.

    A finding's ``line`` below 1 means no line; an empty or blank optional ``file`` means no file
    (a ``line`` then goes too, as it cannot stand without one). Anything else, such as a missing
    verdict, is left for ``ReviewReport`` to reject: its contract is not relaxed.
    """
    if not isinstance(data, dict):
        return data, ()
    top = cast("dict[str, object]", data)
    items = top.get("findings")
    if not isinstance(items, list):
        return top, ()
    notes: list[str] = []
    findings: list[object] = []
    for index, item in enumerate(cast("list[object]", items)):
        if not isinstance(item, dict):
            findings.append(item)
            continue
        fixed = dict(cast("dict[str, object]", item))
        label = f"finding {index + 1}"
        file = fixed.get("file")
        if isinstance(file, str) and not file.strip():
            fixed["file"] = None
            notes.append(f"{label}: empty 'file' treated as no file")
        line = fixed.get("line")
        if isinstance(line, int) and not isinstance(line, bool) and line < 1:
            fixed["line"] = None
            notes.append(f"{label}: 'line' {line} treated as no line")
        elif line is not None and "file" in fixed and fixed["file"] is None:
            fixed["line"] = None
            notes.append(f"{label}: 'line' dropped because 'file' is empty")
        if "suggestion" in fixed and fixed["suggestion"] is None:
            del fixed["suggestion"]
            notes.append(f"{label}: null 'suggestion' treated as empty")
        findings.append(fixed)
    return {**top, "findings": findings}, tuple(notes)


def read_review(worktree: Path) -> ReviewReport:
    """Read and validate a reviewer's ``review.json``; ``OSError`` or ``ValueError`` if unusable.

    Small slips are normalized first (``normalize_review``) and logged; the contract itself is
    unchanged, so a structural error such as a missing verdict still fails.
    """
    path = artifact(worktree, "review.json")
    data, notes = normalize_review(json.loads(_json_bytes(path)))
    if notes:
        logger.warning("Normalized %s: %s", path, "; ".join(notes))
    return ReviewReport.model_validate(data)


def check_attempt_log(worktree: Path) -> None:
    """Raise ``ValueError`` unless the worker left a non-empty ``attempt.md``."""
    path = artifact(worktree, "attempt.md")
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ValueError(
            f"{path} is missing. Write it with what was tried, the result, "
            "failure causes and next steps, then deliver again."
        ) from None
    if not text.strip():
        raise ValueError(f"{path} is empty. Fill in the four sections, then deliver again.")


def audit_delivery(report: WorkerReport, changed: Iterable[str]) -> DeliveryAudit:
    """Set the report's claimed files against the files git shows as changed."""
    claimed = set(normalize_paths(report.files_changed))
    actual = set(normalize_paths(changed))
    return DeliveryAudit(
        actual_files=tuple(sorted(actual)),
        unreported=tuple(sorted(actual - claimed)),
        not_changed=tuple(sorted(claimed - actual)),
    )
