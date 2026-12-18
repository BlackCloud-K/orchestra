"""Unit tests for RawStreamWriter, structured JSON logging, and doctor failure isolation."""

import json
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from orchestra.cli.doctor import CommandOutput, ResolvedCommand, run_doctor
from orchestra.drivers.base import QuotaReading, QuotaWindow
from orchestra.drivers.process import RawStreamWriter, raw_stream_path
from orchestra.kernel.config import ensure_default_configs
from orchestra.kernel.server import JsonLogFormatter, configure_kernel_logging
from orchestra.project.init import init_project
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig


def test_raw_stream_writer_writes_jsonl_and_ignores_write_errors(tmp_path: Path) -> None:
    target = raw_stream_path(tmp_path, "T-0001", 1)
    writer = RawStreamWriter(
        target,
        now_fn=lambda: datetime(2026, 12, 8, 12, 0, 0, tzinfo=UTC),
    )
    writer.write_line("stdout", '{"type": "hello"}')
    writer.write_line("stderr", "warning line")
    writer.close()

    lines = target.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    first = json.loads(lines[0])
    second = json.loads(lines[1])
    assert first == {
        "ts": "2026-12-08T12:00:00+00:00",
        "stream": "stdout",
        "line": '{"type": "hello"}',
    }
    assert second["stream"] == "stderr"
    assert second["line"] == "warning line"

    # Writing to a path whose parent is a file must not raise.
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    failing_writer = RawStreamWriter(blocker / "stream.jsonl")
    failing_writer.write_line("stdout", "ignored")
    failing_writer.close()


def test_json_log_formatter_and_rotation(tmp_path: Path) -> None:
    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="orchestra.kernel.effects.runner",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Starting task %s",
        args=("T-0042",),
        exc_info=None,
    )
    parsed = json.loads(formatter.format(record))
    assert parsed["level"] == "INFO"
    assert parsed["module"] == "orchestra.kernel.effects.runner"
    assert parsed["message"] == "Starting task T-0042"
    assert parsed["task_id"] == "T-0042"
    assert "ts" in parsed

    handler = configure_kernel_logging(tmp_path, max_bytes=200, backup_count=2)
    logger = logging.getLogger("orchestra.test.rotation")
    try:
        for i in range(10):
            logger.info("log entry %d for T-0001 with enough text to rotate", i)
    finally:
        logging.getLogger("orchestra").removeHandler(handler)
        handler.close()

    log_file = tmp_path / "logs" / "kernel.log"
    assert log_file.is_file()
    rotated = tmp_path / "logs" / "kernel.log.1"
    assert rotated.is_file()
    for line in log_file.read_text(encoding="utf-8").splitlines():
        entry = json.loads(line)
        assert {"ts", "level", "module", "message"} <= entry.keys()


def test_doctor_isolates_quota_failure_and_accepts_vendor_command_config(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    proj_dir = tmp_path / "proj"
    ensure_default_configs(cfg_dir)
    init_project(proj_dir)

    custom_codex = tmp_path / "custom-codex.exe"
    custom_codex.write_bytes(b"")
    raw_cfg = (cfg_dir / "config.yaml").read_text(encoding="utf-8")
    assert GlobalConfig  # sanity import
    (cfg_dir / "config.yaml").write_text(
        raw_cfg.replace("ceiling: sol", f'ceiling: sol\n    command: "{custom_codex.as_posix()}"'),
        encoding="utf-8",
    )

    def _runner(args: Sequence[str], _timeout: float) -> CommandOutput:
        if args[0] == "git":
            return CommandOutput(returncode=0, stdout="git version 2.47.0\n", stderr="")
        return CommandOutput(returncode=0, stdout=f"{args[0]} 1.0.0\n", stderr="")

    def _quota_with_one_failure(
        vendor: Vendor, _cmd: ResolvedCommand | None, _timeout: float
    ) -> QuotaReading:
        if vendor is Vendor.CODEX:
            raise RuntimeError("not logged in")
        return QuotaReading(windows=(QuotaWindow(name="five_hour", used_percent=5.0),))

    report = run_doctor(
        config_dir=cfg_dir,
        project_dir=proj_dir,
        command_runner=_runner,
        quota_prober=_quota_with_one_failure,
        python_version=(3, 12, 11),
    )
    by_name = {item.name: item for item in report.items}
    assert by_name["全局配置"].status == "pass"
    assert by_name["登录状态"].status == "fail"
    assert "claude: 已登录" in by_name["登录状态"].detail
    assert "codex: 未登录或不可用" in by_name["登录状态"].detail
    assert by_name["额度接口"].status == "fail"
    assert "not logged in" in by_name["额度接口"].detail
    assert by_name["插件"].status == "pass"
