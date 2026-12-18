import json
from pathlib import Path

from typer.testing import CliRunner

from orchestra.cli.main import app
from orchestra.drivers.caps import capabilities_for
from orchestra.schemas.common import Vendor

runner = CliRunner()


def test_doctor_text_lists_capabilities_of_all_vendors(tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["doctor", "--config-dir", str(tmp_path / "cfg"), "--project", str(tmp_path)]
    )
    lines = [line for line in result.output.splitlines() if line.startswith("[通过] 能力表")]
    assert len(lines) == 1
    assert lines[0].startswith("[通过]")
    for vendor in Vendor:
        assert f"{vendor.value}:" in lines[0]
    assert "未实现 (将在 M2/M3 提供)" not in lines[0]


def test_doctor_json_contains_capability_table(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["doctor", "--json", "--config-dir", str(tmp_path / "cfg"), "--project", str(tmp_path)],
    )
    items = {item["name"]: item for item in json.loads(result.output)["items"]}
    item = items["能力表"]
    assert item["status"] == "pass"
    table = item["capabilities"]
    assert set(table) == {v.value for v in Vendor}
    for vendor in Vendor:
        assert table[vendor.value]["steer"] == capabilities_for(vendor).steer
        assert table[vendor.value]["concurrency"] == capabilities_for(vendor).concurrency
    assert table["agy"]["steer"] is False
    assert table["codex"]["sandbox"] == "workspace-write"
