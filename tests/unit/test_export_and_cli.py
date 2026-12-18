import json
from pathlib import Path

from typer.testing import CliRunner

from orchestra.cli.main import app
from orchestra.schemas.config import GlobalConfig, RoutingConfig
from orchestra.schemas.export import SCHEMA_REGISTRY, export_schemas

from support import dump_yaml, write_default_configs

runner = CliRunner()


def test_schema_export_is_deterministic_and_validates_defaults(tmp_path: Path) -> None:
    dir_a = tmp_path / "a"
    dir_b = tmp_path / "b"

    written_a = export_schemas(dir_a)
    written_b = export_schemas(dir_b)

    assert {p.stem.removesuffix(".schema") for p in written_a} == set(SCHEMA_REGISTRY)
    for path_a, path_b in zip(written_a, written_b, strict=True):
        raw_a = path_a.read_bytes()
        assert raw_a == path_b.read_bytes()
        assert b"\r\n" not in raw_a
        assert raw_a.endswith(b"\n")
        parsed = json.loads(raw_a.decode("utf-8"))
        assert "$defs" in parsed or "properties" in parsed

    # Round-trip default configs against registered models.
    cfg_dir = tmp_path / "cfg"
    global_data, routing_data = write_default_configs(cfg_dir)
    global_model = GlobalConfig.model_validate(global_data)
    routing_model = RoutingConfig.model_validate(routing_data)
    assert global_model.model_dump(mode="json")
    assert routing_model.model_dump(mode="json")


def test_cli_init_command_twice(tmp_path: Path) -> None:
    res1 = runner.invoke(app, ["init", str(tmp_path)])
    assert res1.exit_code == 0
    assert "初始化完成" in res1.output

    # Remove one subdir to verify missing-item recovery output on second run.
    (tmp_path / ".orchestra" / "uploads").rmdir()
    res2 = runner.invoke(app, ["init", str(tmp_path)])
    assert res2.exit_code == 0
    assert "已初始化" in res2.output
    assert "补齐缺失项" in res2.output

    res3 = runner.invoke(app, ["init", str(tmp_path)])
    assert res3.exit_code == 0
    assert "已初始化" in res3.output
    assert "补齐缺失项" not in res3.output


def test_cli_config_check_pass_and_fail(tmp_path: Path) -> None:
    good_dir = tmp_path / "good"
    write_default_configs(good_dir)
    ok = runner.invoke(app, ["config", "check", "--dir", str(good_dir)])
    assert ok.exit_code == 0
    assert "通过" in ok.output

    bad_dir = tmp_path / "bad"
    global_data, _ = write_default_configs(bad_dir)
    global_data["concurrency"]["claude"] = 99
    dump_yaml(bad_dir / "config.yaml", global_data)

    fail = runner.invoke(app, ["config", "check", "--dir", str(bad_dir)])
    assert fail.exit_code != 0
    assert "concurrency.claude" in fail.output


def test_cli_schema_export(tmp_path: Path) -> None:
    out_dir = tmp_path / "schemas"
    res = runner.invoke(app, ["schema", "export", str(out_dir)])
    assert res.exit_code == 0
    assert (out_dir / "global_config.schema.json").is_file()
    assert (out_dir / "event.schema.json").is_file()
