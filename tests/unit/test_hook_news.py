"""T-084 (B6): the ``UserPromptSubmit`` hook of a native Claude tells the model what is new."""

import json
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli.hook_notice import cursor_path
from orchestra.cli.main import app
from orchestra.client import KernelClient

runner = CliRunner()
CRED = "test-api-cred"
ULID = "01ARZ3NDEKTSV4RRFFQ69G5FAV"
STAMP = "2026-12-12T10:00:00+00:00"


def event(seq: int, type_: str, **payload: object) -> dict[str, Any]:
    return {
        "seq": seq,
        "id": ULID,
        "ts": STAMP,
        "type": type_,
        "actor": {"kind": "kernel"},
        "payload": payload,
    }


def approval(number: int) -> dict[str, Any]:
    return {"id": f"A-{number:04d}", "kind": "tool_permission", "question": "ok?"}


class Kernel:
    """A scripted kernel API: what ``/status`` and ``/events`` answer, how many calls came."""

    def __init__(self, *, ignored: bool = False) -> None:
        self.ignored = ignored
        self.seq = 10
        self.approvals: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.calls: list[str] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append(request.method + " " + request.url.path)
        path = request.url.path
        if path.endswith("/utterances"):
            if self.ignored:
                return httpx.Response(200, json={"ignored": True, "reason": "a hosted brain"})
            return httpx.Response(201, json={"seq": 11, "id": ULID, "type": "user.utterance"})
        if path.endswith("/status"):
            return httpx.Response(200, json={"seq": self.seq, "pending_approvals": self.approvals})
        if path.endswith("/events"):
            after = int(request.url.params["after"])
            return httpx.Response(200, json=[e for e in self.events if e["seq"] > after])
        return httpx.Response(404)


def run_hook(
    monkeypatch: pytest.MonkeyPatch,
    kernel: Kernel,
    config_dir: Path,
    *,
    harness: str = "claude",
    session: str = "sess-1",
) -> str:
    def open_hook(_dir: Path | None, *, entry: str, timeout: float = 2.0) -> KernelClient:
        http = httpx.Client(
            base_url="http://127.0.0.1:9000", transport=httpx.MockTransport(kernel.handle)
        )
        return KernelClient(http, token=CRED, entry=entry, owns_client=True)

    monkeypatch.setattr("orchestra.cli.hook.open_hook_client", open_hook)
    result = runner.invoke(
        app,
        ["hook", "user-prompt", "--harness", harness, "--config-dir", str(config_dir)],
        input=json.dumps({"session_id": session, "prompt": "hello"}),
    )
    assert result.exit_code == 0
    return result.stdout


def test_the_first_prompt_mentions_only_the_waiting_approvals(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kernel = Kernel()
    kernel.approvals = [approval(1), approval(2)]
    kernel.events = [event(5, "task.failed", task="T-0001", reason="x")]  # old: not mentioned
    out = run_hook(monkeypatch, kernel, tmp_path)
    lines = out.strip().splitlines()
    assert len(lines) == 1 and "2 项审批" in lines[0]
    assert "T-0001" not in out


def test_no_news_prints_nothing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    kernel = Kernel()
    assert run_hook(monkeypatch, kernel, tmp_path) == ""
    kernel.events = [event(11, "task.progress", task="T-0001")]
    assert run_hook(monkeypatch, kernel, tmp_path) == ""


def test_the_same_news_is_not_repeated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    kernel = Kernel()
    kernel.approvals = [approval(1)]
    assert run_hook(monkeypatch, kernel, tmp_path) != ""
    assert run_hook(monkeypatch, kernel, tmp_path) == ""  # the approval was said once
    kernel.events = [
        event(11, "task.verified", task="T-0001"),
        event(12, "task.failed", task="T-0002", reason="x"),
        event(13, "task.blocked", task="T-0003", questions=["which?"]),
        event(14, "unattended.started", approval="A-0001"),
    ]
    out = run_hook(monkeypatch, kernel, tmp_path)
    assert "T-0001 完成" in out and "T-0002 失败" in out and "T-0003 提出了问题" in out
    assert "无人值守运行已开始" in out
    assert run_hook(monkeypatch, kernel, tmp_path) == ""


def test_the_output_is_never_more_than_three_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kernel = Kernel()
    run_hook(monkeypatch, kernel, tmp_path)
    kernel.approvals = [approval(n) for n in range(1, 6)]
    kernel.events = [
        event(11, "task.verified", task="T-0001"),
        event(12, "unattended.started", approval="A-0001"),
        event(13, "unattended.ended", approval="A-0001", reason="done"),
    ]
    out = run_hook(monkeypatch, kernel, tmp_path)
    assert 1 <= len(out.strip().splitlines()) <= 3
    assert "已结束" in out and "已开始" not in out  # only how the run stands now


def test_a_hosted_brains_prompt_prints_nothing_and_asks_nothing_more(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kernel = Kernel(ignored=True)
    kernel.approvals = [approval(1)]
    assert run_hook(monkeypatch, kernel, tmp_path) == ""
    assert kernel.calls == ["POST /api/v1/utterances"]
    assert not cursor_path(tmp_path, "sess-1").exists()


def test_a_codex_hook_stays_silent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    kernel = Kernel()
    kernel.approvals = [approval(1)]
    assert run_hook(monkeypatch, kernel, tmp_path, harness="codex") == ""
    assert kernel.calls == ["POST /api/v1/utterances"]


def test_a_kernel_that_fails_after_the_utterance_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Broken(Kernel):
        def handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/status"):
                raise httpx.ReadTimeout("slow")
            return super().handle(request)

    assert run_hook(monkeypatch, Broken(), tmp_path) == ""
    assert not cursor_path(tmp_path, "sess-1").exists()


def test_each_session_has_a_cursor_of_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    kernel = Kernel()
    kernel.approvals = [approval(1)]
    assert run_hook(monkeypatch, kernel, tmp_path, session="a") != ""
    assert run_hook(monkeypatch, kernel, tmp_path, session="b") != ""
    assert run_hook(monkeypatch, kernel, tmp_path, session="a") == ""


def test_a_slow_kernel_cannot_hold_the_hook_up(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    release = threading.Event()

    class Slow(Kernel):
        def handle(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/status"):
                release.wait(5)
            return super().handle(request)

    monkeypatch.setattr("orchestra.cli.hook.NEWS_BUDGET_SECONDS", 0.05)
    kernel = Slow()
    kernel.approvals = [approval(1)]
    try:
        assert run_hook(monkeypatch, kernel, tmp_path) == ""
    finally:
        release.set()
