"""T-121: ``python -m orchestra.hooknotify`` (a notify hook of Codex, agy and Claude), with a fake
hook input and a fake service; and, in a child process, its imports and its real HTTP call."""

import io
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from orchestra import hooknotify
from orchestra.cli.guard import is_delegated
from orchestra.drivers.delegate_env import DELEGATED_ENV
from orchestra.kernel import config
from orchestra.kernel.personal_asks_api import ASK_ROUTES
from orchestra.schemas.api import API_PREFIX, HEADER_ENTRY, HEADER_SESSION, HEADER_VENDOR

NOTICE = "[Orchestra] Q-001 finished"
FIELD = {"codex": "session_id", "claude": "session_id", "agy": "conversationId"}


@dataclass
class FakeClaim:
    """Stands in for the service: records each claim and answers ``text``."""

    text: str | None = NOTICE
    error: Exception | None = None
    calls: list[tuple[str, str, str, float]] = field(
        default_factory=list[tuple[str, str, str, float]]
    )

    def __call__(self, harness: str, session: str, phase: str, timeout: float) -> str | None:
        self.calls.append((harness, session, phase, timeout))
        if self.error is not None:
            raise self.error
        return self.text


def hook_input(harness: str, session: str | None = "s-1", **extra: object) -> bytes:
    payload: dict[str, object] = dict(extra)
    if session is not None:
        payload[FIELD[harness]] = session
    return json.dumps(payload).encode("utf-8")


def call(
    harness: str,
    event: str,
    stdin: bytes | None = None,
    *,
    claim: FakeClaim | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    return hooknotify.run(
        ["--harness", harness, "--event", event],
        hook_input(harness) if stdin is None else stdin,
        {} if env is None else env,
        claim=claim if claim is not None else FakeClaim(),
    )


# ---------------------------------------------------------------------------- formats


@pytest.mark.parametrize("harness", ["codex", "claude"])
@pytest.mark.parametrize("event", ["UserPromptSubmit", "PostToolUse"])
def test_codex_and_claude_get_additional_context_while_working(harness: str, event: str) -> None:
    claim = FakeClaim()
    line = call(harness, event, claim=claim)
    assert line is not None
    assert json.loads(line) == {
        "hookSpecificOutput": {"hookEventName": event, "additionalContext": NOTICE}
    }
    assert [c[:3] for c in claim.calls] == [(harness, "s-1", "working")]
    assert 0 < claim.calls[0][3] <= hooknotify.BUDGET_SECONDS


@pytest.mark.parametrize("harness", ["codex", "claude"])
def test_codex_and_claude_stop_blocks_with_the_results(harness: str) -> None:
    claim = FakeClaim()
    stdin = hook_input(harness, stop_hook_active=True)
    line = call(harness, "Stop", stdin, claim=claim)
    assert line is not None
    assert json.loads(line) == {"decision": "block", "reason": NOTICE}
    assert [c[:3] for c in claim.calls] == [(harness, "s-1", "turn_end")]


def test_agy_pre_invocation_injects_a_system_message() -> None:
    claim = FakeClaim()
    line = call("agy", "PreInvocation", hook_input("agy", invocationNum=0), claim=claim)
    assert line is not None
    assert json.loads(line) == {"injectSteps": [{"systemMessage": {"systemMessage": NOTICE}}]}
    assert [c[:3] for c in claim.calls] == [("agy", "s-1", "working")]


def test_agy_stop_continues_with_the_results() -> None:
    claim = FakeClaim()
    stdin = hook_input("agy", fullyIdle=True, continuationActive=False)
    line = call("agy", "Stop", stdin, claim=claim)
    assert line is not None
    assert json.loads(line) == {"decision": "continue", "reason": NOTICE}
    assert [c[:3] for c in claim.calls] == [("agy", "s-1", "turn_end")]


def test_agy_does_not_continue_a_continuation_again() -> None:
    claim = FakeClaim()
    stdin = hook_input("agy", continuationActive=True)
    assert call("agy", "Stop", stdin, claim=claim) is None
    assert claim.calls == []


def test_the_output_is_ascii_json_whatever_the_notice() -> None:
    notice = "\u7ed3\u679c done"
    line = call("codex", "Stop", claim=FakeClaim(notice))
    assert line is not None
    assert line.isascii()
    assert json.loads(line)["reason"] == notice


@pytest.mark.parametrize(
    ("harness", "event"),
    [
        ("codex", "PreInvocation"),
        ("codex", "SessionStart"),
        ("claude", "PreToolUse"),
        ("agy", "PostToolUse"),
        ("agy", "UserPromptSubmit"),
        ("gemini", "Stop"),
    ],
)
def test_an_event_without_a_notice_claims_nothing(harness: str, event: str) -> None:
    claim = FakeClaim()
    stdin = json.dumps({"session_id": "s-1", "conversationId": "s-1"}).encode()
    assert call(harness, event, stdin, claim=claim) is None
    assert claim.calls == []


# ---------------------------------------------------------------------------- silent ends


@pytest.mark.parametrize("event", ["PostToolUse", "Stop"])
def test_nothing_new_prints_nothing_and_stop_lets_the_turn_end(event: str) -> None:
    assert call("codex", event, claim=FakeClaim("")) is None
    assert call("codex", event, claim=FakeClaim(None)) is None


@pytest.mark.parametrize("value", ["1", "true", "yes"])
def test_a_delegate_never_claims(value: str) -> None:
    claim = FakeClaim()
    assert call("codex", "Stop", claim=claim, env={DELEGATED_ENV: value}) is None
    assert claim.calls == []


@pytest.mark.parametrize("value", ["", "0", "false", "no", "1", " TRUE ", "x"])
def test_the_delegate_rule_is_the_guards(value: str) -> None:
    assert hooknotify.DELEGATED_ENV == DELEGATED_ENV
    env = {DELEGATED_ENV: value}
    assert hooknotify.is_delegated(env) is is_delegated(env)


@pytest.mark.parametrize("harness", ["codex", "claude", "agy"])
@pytest.mark.parametrize("session", [None, "", "   "])
def test_no_session_id_claims_nothing(harness: str, session: str | None) -> None:
    claim = FakeClaim()
    assert call(harness, "Stop", hook_input(harness, session), claim=claim) is None
    assert claim.calls == []


def test_codex_input_naming_only_an_agy_conversation_has_no_session() -> None:
    claim = FakeClaim()
    assert call("codex", "Stop", hook_input("agy"), claim=claim) is None
    assert claim.calls == []


@pytest.mark.parametrize("stdin", [b"", b"not json", b"[1, 2]", b'"s-1"', b"\xff\xfe{"])
def test_input_that_is_not_a_json_object_claims_nothing(stdin: bytes) -> None:
    claim = FakeClaim()
    assert call("codex", "Stop", stdin, claim=claim) is None
    assert claim.calls == []


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--harness", "codex"],
        ["--harness", "codex", "--event"],
        ["--harness", "codex", "--event", "Stop", "--extra", "x"],
        ["--harness", "codex", "--harness", "agy"],
    ],
)
def test_bad_arguments_end_silently(argv: list[str]) -> None:
    claim = FakeClaim()
    assert hooknotify.run(argv, hook_input("codex"), {}, claim=claim) is None
    assert claim.calls == []


@pytest.mark.parametrize(
    "error", [ConnectionRefusedError(), TimeoutError(), ValueError("bad json")]
)
def test_a_service_that_fails_or_times_out_ends_silently(error: Exception) -> None:
    assert call("codex", "Stop", claim=FakeClaim(error=error)) is None


def test_an_answer_past_the_budget_is_dropped() -> None:
    ticks = iter([0.0, 0.1, 1.6])
    line = hooknotify.run(
        ["--harness", "codex", "--event", "Stop"],
        hook_input("codex"),
        {},
        claim=FakeClaim(),
        clock=lambda: next(ticks),
    )
    assert line is None


def test_a_budget_spent_before_the_call_claims_nothing() -> None:
    ticks = iter([0.0, 2.0])
    claim = FakeClaim()
    line = hooknotify.run(
        ["--harness", "codex", "--event", "Stop"],
        hook_input("codex"),
        {},
        claim=claim,
        clock=lambda: next(ticks),
    )
    assert line is None
    assert claim.calls == []


def test_no_registered_service_ends_silently(tmp_path: Path) -> None:
    argv = ["--harness", "codex", "--event", "Stop"]
    assert hooknotify.run(argv, hook_input("codex"), {}, state_dir=tmp_path) is None


def test_main_prints_one_line_and_always_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    def printed(*_a: object, **_k: object) -> str:
        return '{"a": 1}'

    monkeypatch.setattr(hooknotify, "run", printed)
    out = io.BytesIO()
    assert hooknotify.main([], io.BytesIO(b"{}"), out) == 0
    assert out.getvalue() == b'{"a": 1}\n'

    def broken(*_a: object, **_k: object) -> str:
        raise RuntimeError

    monkeypatch.setattr(hooknotify, "run", broken)
    out = io.BytesIO()
    assert hooknotify.main([], io.BytesIO(b"{}"), out) == 0
    assert out.getvalue() == b""


# ---------------------------------------------------------------------------- the service


def register(state_dir: Path, port: int, *, pid: int | None = None, token: str = "t") -> None:  # noqa: S107 - a test token
    state_dir.mkdir(parents=True, exist_ok=True)
    info = {"port": port, "pid": os.getpid() if pid is None else pid, "project": "x"}
    (state_dir / "kernel.json").write_text(json.dumps(info), encoding="utf-8")
    (state_dir / "token").write_text(token + "\n", encoding="utf-8")


def test_the_state_directory_is_the_personal_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert hooknotify.personal_state_dir(os.environ) == config.personal_state_dir()
    for windows in (True, False):
        bare = hooknotify.default_config_dir({}, windows=windows)
        assert bare.is_relative_to(Path.home())


def test_a_registration_is_used_only_with_a_live_process_and_a_token(tmp_path: Path) -> None:
    assert hooknotify.find_service(tmp_path) is None
    register(tmp_path, 4321)
    assert hooknotify.find_service(tmp_path) == (4321, "t")
    assert hooknotify.find_service(tmp_path, alive=lambda _pid: False) is None
    register(tmp_path, 4321, token="")
    assert hooknotify.find_service(tmp_path) is None
    for bad in ("[]", "{", '{"port": "1", "pid": 1}', '{"port": 70000, "pid": 1}'):
        (tmp_path / "kernel.json").write_text(bad, encoding="utf-8")
        assert hooknotify.find_service(tmp_path) is None


def test_a_process_that_ended_is_not_alive() -> None:
    assert hooknotify.pid_alive(os.getpid())
    assert not hooknotify.pid_alive(0)
    child = _python("import os; print(os.getpid())")
    assert not hooknotify.pid_alive(int(child))


def test_the_claim_path_and_headers_are_the_services() -> None:
    assert ("POST", hooknotify.CLAIM_PATH.removeprefix(API_PREFIX)) in ASK_ROUTES
    assert (HEADER_ENTRY, HEADER_VENDOR, HEADER_SESSION) == (
        "X-Orchestra-Entry",
        "X-Orchestra-Vendor",
        "X-Orchestra-Session",
    )


def _python(code: str) -> str:
    """What ``python -c code`` prints, in a child process of this interpreter."""
    done = subprocess.run(  # noqa: S603 - this interpreter, fixed code
        [sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60
    )
    return done.stdout


@dataclass
class FakeService:
    """A stdlib HTTP server answering the claim route with ``answers`` (one per call)."""

    answers: list[tuple[int, bytes]]
    seen: list[tuple[str, dict[str, str], bytes]] = field(
        default_factory=list[tuple[str, dict[str, str], bytes]]
    )
    port: int = 0


@pytest.fixture
def service() -> Iterator[FakeService]:
    fake = FakeService(answers=[])

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            fake.seen.append((self.path, dict(self.headers.items()), body))
            status, answer = fake.answers.pop(0) if fake.answers else (200, b'{"ids":[],"text":""}')
            self.send_response(status)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - base signature
            del format, args

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


def test_the_http_claim_names_the_session_and_reads_the_notice(service: FakeService) -> None:
    service.answers.append((200, json.dumps({"ids": ["Q-001"], "text": NOTICE}).encode()))
    claim = hooknotify.http_claim(service.port, "secret")
    assert claim("agy", "conv-1", "turn_end", 5.0) == NOTICE
    path, headers, body = service.seen[0]
    assert path == "/api/v1/asks:claim"
    assert headers["Authorization"] == "Bearer secret"
    assert headers[HEADER_ENTRY] == "mcp"
    assert headers[HEADER_VENDOR] == "agy"
    assert headers[HEADER_SESSION] == "conv-1"
    assert json.loads(body) == {"phase": "turn_end"}
    service.answers.append((401, b'{"code":"unauthorized"}'))
    assert claim("agy", "conv-1", "working", 5.0) is None
    service.answers.append((200, b"[]"))
    assert claim("agy", "conv-1", "working", 5.0) is None


# ---------------------------------------------------------------------------- child process


def _child_env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != DELEGATED_ENV}
    env["LOCALAPPDATA"] = str(tmp_path / "local")
    env["XDG_CONFIG_HOME"] = str(tmp_path / "local")
    return env


def _hook(
    tmp_path: Path, stdin: bytes, *argv: str
) -> tuple[subprocess.CompletedProcess[bytes], float]:
    started = time.monotonic()
    done = subprocess.run(  # noqa: S603 - this interpreter, fixed module
        [sys.executable, "-m", "orchestra.hooknotify", *argv],
        input=stdin,
        capture_output=True,
        env=_child_env(tmp_path),
        timeout=60,
        check=False,
    )
    return done, time.monotonic() - started


def test_the_hook_imports_the_standard_library_only() -> None:
    code = "import json, sys; import orchestra.hooknotify; print(json.dumps(sorted(sys.modules)))"
    modules: list[str] = json.loads(_python(code))
    ours = {m for m in modules if m.split(".")[0] == "orchestra"}
    assert ours == {"orchestra", "orchestra.hooknotify"}
    foreign = {
        m.split(".")[0]
        for m in modules
        if m.split(".")[0] not in sys.stdlib_module_names and m.split(".")[0] != "orchestra"
    }
    assert not {"pydantic", "httpx", "typer", "fastapi", "yaml"} & foreign
    assert foreign <= {"__main__", "_virtualenv", "sitecustomize", "usercustomize"}


def test_the_installed_command_hands_over_results(tmp_path: Path, service: FakeService) -> None:
    register(tmp_path / "local" / "Orchestra" / "personal", service.port)
    register(tmp_path / "local" / "orchestra" / "personal", service.port)
    service.answers.append((200, json.dumps({"ids": ["Q-001"], "text": NOTICE}).encode()))
    stdin = json.dumps({"session_id": "s-9", "hook_event_name": "Stop"}).encode()
    done, _ = _hook(tmp_path, stdin, "--harness", "codex", "--event", "Stop")
    assert done.returncode == 0
    assert json.loads(done.stdout) == {"decision": "block", "reason": NOTICE}
    assert service.seen[0][1][HEADER_SESSION] == "s-9"
    again, _ = _hook(tmp_path, stdin, "--harness", "codex", "--event", "Stop")
    assert (again.returncode, again.stdout, again.stderr) == (0, b"", b"")


def test_the_installed_command_is_silent_without_a_service(tmp_path: Path) -> None:
    stdin = json.dumps({"session_id": "s-9"}).encode()
    done, seconds = _hook(tmp_path, stdin, "--harness", "codex", "--event", "PostToolUse")
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    assert seconds < 30  # generous: the measured figure is in the T-121 report


def test_the_installed_command_is_silent_in_a_delegate(
    tmp_path: Path, service: FakeService
) -> None:
    register(tmp_path / "local" / "Orchestra" / "personal", service.port)
    register(tmp_path / "local" / "orchestra" / "personal", service.port)
    env = {**_child_env(tmp_path), DELEGATED_ENV: "1"}
    done = subprocess.run(
        [sys.executable, "-m", "orchestra.hooknotify", "--harness", "codex", "--event", "Stop"],
        input=b'{"session_id": "s-9"}',
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    assert service.seen == []
