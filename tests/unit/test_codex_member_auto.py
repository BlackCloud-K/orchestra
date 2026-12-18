"""T-161: an ``auto`` Codex member works in ``workspace-write`` with ``on-request`` approvals.

Live probe (2026-12-15, codex member in auto, user config without sandbox or approval keys):
``mkdir`` in the working directory still asked, because a member thread sent neither key and
Codex fell back to its read-only default. The grant now brings the delegate's pair, still
under the user's explicit ``read-only`` sandbox or strict approval policy.
"""

from pathlib import Path

from orchestra.drivers.base import SessionSpec
from orchestra.drivers.codex.protocol import thread_params
from orchestra.drivers.preauth import (
    CodexUserLimits,
    JsonObject,
    codex_thread_grant,
    member_grant,
)
from orchestra.schemas.config import DelegatePermissionsConfig
from orchestra.schemas.console import ApprovalMode


def spec(tmp_path: Path) -> SessionSpec:
    return SessionSpec(task="C-0001.m1", worktree=tmp_path / "work", model="gpt-x")


def params(tmp_path: Path, mode: ApprovalMode, limits: CodexUserLimits) -> JsonObject:
    grant = member_grant(
        mode,
        DelegatePermissionsConfig(),
        home=tmp_path / "home",
        cwd=tmp_path / "work",
        uploads_dir=tmp_path / "uploads",
    )
    thread = codex_thread_grant(grant, limits, injected=("orchestra",))
    return thread_params(spec(tmp_path), kernel=None, disabled=(), grant=thread, member=True)


def test_auto_member_gets_workspace_write_and_on_request(tmp_path: Path) -> None:
    p = params(tmp_path, "auto", CodexUserLimits())
    assert p["sandbox"] == "workspace-write"
    assert p["approvalPolicy"] == "on-request"
    assert p["approvalsReviewer"] == "user"


def test_auto_member_keeps_the_users_read_only_sandbox_and_strict_policy(tmp_path: Path) -> None:
    p = params(
        tmp_path, "auto", CodexUserLimits(sandbox_mode="read-only", approval_policy="untrusted")
    )
    assert p["sandbox"] == "read-only"
    assert "approvalPolicy" not in p


def test_manual_member_keeps_the_users_own_settings(tmp_path: Path) -> None:
    p = params(tmp_path, "manual", CodexUserLimits())
    assert "sandbox" not in p
    assert "approvalPolicy" not in p
