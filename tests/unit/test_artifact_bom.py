"""Delivery files written with a UTF-8 BOM (PowerShell's default) are still read."""

import json
from pathlib import Path

from orchestra.kernel.effects.artifacts import artifact, read_report, read_review

BOM = b"\xef\xbb\xbf"


def _write(worktree: Path, name: str, data: object) -> None:
    path = artifact(worktree, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(BOM + json.dumps(data).encode("utf-8"))


def test_a_report_with_a_bom_is_read(tmp_path: Path) -> None:
    _write(
        tmp_path,
        "report.json",
        {
            "task": "T-0001",
            "summary": "done",
            "self_check": {"passed": True},
            "confidence": "high",
        },
    )
    assert read_report(tmp_path, "T-0001").task == "T-0001"


def test_a_review_with_a_bom_is_read(tmp_path: Path) -> None:
    _write(tmp_path, "review.json", {"verdict": "approve", "findings": []})
    assert read_review(tmp_path).verdict == "approve"
