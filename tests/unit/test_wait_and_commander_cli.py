"""Unit tests for ``orchestra wait``, ``orchestra mcp``, and commander CLI commands."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli import common as cli_common
from orchestra.cli.main import app
from orchestra.client import KernelClient
from orchestra.schemas.api import PendingSummary, StatusView, WaitEstimate
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType

runner = CliRunner()

_ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
_CRED = "test-api-cred"


def _receipt(seq: int = 1, etype: EventType = EventType.MISSION_UPDATED) -> dict[str, Any]:
    return {"seq": seq, "id": _ULID, "type": etype.value}


def _patch_client(
    monkeypatch: pytest.MonkeyPatch,
    handler: Any,
) -> None:
    def _open(_config_dir: Path | None) -> KernelClient:
        http = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(handler)
        )
        return KernelClient(http, token=_CRED, entry="cli", owns_client=True)

    monkeypatch.setattr(cli_common, "open_client", _open)


def test_wait_with_events_and_default_after(monkeypatch: pytest.MonkeyPatch) -> None:
    seen_wait_params: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/status":
            return httpx.Response(200, json=StatusView(seq=7).model_dump(mode="json"))
        if request.url.path == "/api/v1/events/wait":
            seen_wait_params.append(dict(request.url.params))
            return httpx.Response(
                200,
                json=PendingSummary(
                    after=7,
                    latest_seq=10,
                    count=2,
                    urgent=True,
                    lines=("T-0001 failed", "T-0002 verified"),
                ).model_dump(mode="json"),
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_client(monkeypatch, handler)
    result = runner.invoke(app, ["wait", "--mission", "M-0001", "--timeout", "15"])

    assert result.exit_code == 0
    assert seen_wait_params == [{"after": "7", "mission": "M-0001", "timeout": "15"}]
    assert "T-0001 failed" in result.stdout
    assert "orchestra wait --after 10 --timeout auto" in result.stdout.splitlines()[-1]


def test_wait_timeout_prints_progress_and_next_after(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/events/wait-estimate":
            return httpx.Response(
                200,
                json=WaitEstimate(
                    seconds=600,
                    running=2,
                    queued=0,
                    minutes_left=10,
                    text="2 张在跑, 预计还要 10 分钟",
                ).model_dump(mode="json"),
            )
        if request.url.path == "/api/v1/events/wait":
            return httpx.Response(
                200,
                json=PendingSummary(
                    after=4,
                    latest_seq=4,
                    count=0,
                    urgent=False,
                    lines=(),
                ).model_dump(mode="json"),
            )
        raise AssertionError(f"unexpected path {request.url.path}")

    _patch_client(monkeypatch, handler)
    result = runner.invoke(app, ["wait", "--after", "4", "--timeout", "1"])

    assert result.exit_code == 2
    assert "2 张在跑, 预计还要 10 分钟" in result.stdout
    assert result.stdout.strip().splitlines()[-1].endswith("--after 4 --timeout auto")


def test_mcp_cli_invokes_serve_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[tuple[Vendor, Path | None]] = []

    def fake_serve_stdio(harness: Vendor, *, config_dir: Path | None = None) -> None:
        called.append((harness, config_dir))

    monkeypatch.setattr("orchestra.cli.main.serve_stdio", fake_serve_stdio)
    result = runner.invoke(app, ["mcp", "--harness", "agy"])
    assert result.exit_code == 0
    assert called == [(Vendor.AGY, None)]


def test_commander_cli_commands(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        path = request.url.path
        if path.endswith("/seat:claim"):
            return httpx.Response(200, json={"receipt": _receipt(), "token": "secret-tok"})
        if path.endswith("/diff"):
            return httpx.Response(200, json={"task": "T-0001", "patch": "diff --git a/f b/f\n"})
        if path.endswith(("/decisions", ":supersede")):
            return httpx.Response(
                201,
                json={"receipt": _receipt(2), "decision": {"id": "D-0001", "version": 1}},
            )
        if path.endswith("/approvals"):
            return httpx.Response(201, json={"receipt": _receipt(3), "approval": "A-0001"})
        return httpx.Response(200, json=_receipt())

    _patch_client(monkeypatch, handler)

    draft_file = tmp_path / "draft.json"
    draft_file.write_text(
        json.dumps(
            {
                "level": "L1",
                "title": "Choice",
                "rationale": "Simple",
                "resolution": "commander",
            }
        ),
        encoding="utf-8",
    )
    sup_file = tmp_path / "sup.json"
    sup_file.write_text(
        json.dumps(
            {
                "draft": {
                    "level": "L1",
                    "title": "Choice v2",
                    "rationale": "Better",
                    "resolution": "commander",
                }
            }
        ),
        encoding="utf-8",
    )

    commands = [
        ["seat", "claim", "M-0001"],
        ["seat", "release", "M-0001", "--reason", "done"],
        ["decision", "record", "M-0001", str(draft_file)],
        ["decision", "supersede", "D-0001", str(sup_file)],
        ["approval", "request", "M-0001", "--kind", "external_op", "--question", "Proceed?"],
        ["approval", "resolve", "A-0001", "--approved"],
        ["task", "answer", "T-0001", "--answer", "42"],
        ["task", "steer", "T-0001", "--text", "check edge case"],
        ["task", "diff", "T-0001"],
        ["branch", "create", "M-0001", "--id", "B-02", "--title", "UI"],
        ["branch", "handover", "M-0001", "B-01", "--user-quote", "take over"],
        ["relay", "M-0001", "--branch", "B-01", "--text", "please verify"],
        ["knowledge", "write", "M-0001", "--title", "Rule", "--body", "Always check"],
        ["plan", "update", "M-0001", "--branch", "B-01", "--text", "# Plan"],
    ]

    for cmd in commands:
        res = runner.invoke(app, cmd)
        assert res.exit_code == 0, f"{cmd} failed: {res.stdout}\n{res.stderr}"
        assert "secret-tok" not in res.stdout

    assert ("POST", "/api/v1/missions/M-0001/seat:claim") in calls
    assert ("GET", "/api/v1/tasks/T-0001/diff") in calls
    assert ("POST", "/api/v1/missions/M-0001/plans") in calls
