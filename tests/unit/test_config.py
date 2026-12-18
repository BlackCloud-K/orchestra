from pathlib import Path

import pytest

from orchestra.kernel.config import (
    ConfigError,
    default_config_dir,
    ensure_default_configs,
    load_configs,
    validate_configs,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import LadderRung, ModelRef

from support import dump_yaml, write_default_configs


def test_default_configs_pass_validation(tmp_path: Path) -> None:
    created = ensure_default_configs(tmp_path)
    assert {p.name for p in created} == {"config.yaml", "routing.yaml"}

    loaded = load_configs(tmp_path)
    assert loaded.global_config.concurrency.total == 4
    assert loaded.routing.roles.execute.primary == "codex/sol"
    assert validate_configs(loaded.global_config, loaded.routing) == []


def test_ensure_default_configs_never_overwrites_existing(tmp_path: Path) -> None:
    custom = b"custom: true\n"
    (tmp_path / "config.yaml").write_bytes(custom)

    created = ensure_default_configs(tmp_path)
    assert [p.name for p in created] == ["routing.yaml"]
    assert (tmp_path / "config.yaml").read_bytes() == custom


@pytest.mark.parametrize("model_id", ["gpt-6-astra", "GPT-6.2-ASTRA"])
def test_an_astra_model_in_the_configuration_is_accepted_and_cautious(
    tmp_path: Path, model_id: str
) -> None:
    """12-11: the kernel bans no model; Astra is a cautious one, the router never picks it."""
    global_data, _ = write_default_configs(tmp_path)
    global_data["vendors"]["codex"]["models"]["astra"] = {"id": model_id, "tier": 2}
    dump_yaml(tmp_path / "config.yaml", global_data)

    loaded = load_configs(tmp_path)

    assert "astra" in loaded.global_config.vendors[Vendor.CODEX].models
    assert "astra" in loaded.global_config.cautious_models


def test_rule1_custom_deny_pattern_rejected(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["vendors"]["claude"]["deny"] = ["claude-experimental-*"]
    global_data["vendors"]["claude"]["models"]["haiku"]["id"] = "claude-experimental-1"
    dump_yaml(tmp_path / "config.yaml", global_data)

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    assert any(i.path == "vendors.claude.models.haiku.id" for i in exc_info.value.issues)


def test_agy_models_are_not_limited_to_hydrogen(tmp_path: Path) -> None:
    """The Gemini member runs whatever Gemini model the CLI lists (T-076)."""
    global_data, _ = write_default_configs(tmp_path)
    global_data["vendors"]["agy"]["models"]["neon"] = {"id": "gemini-4-neon", "tier": 3}
    global_data["vendors"]["agy"].pop("allow_only", None)
    global_data["vendors"]["agy"]["models"]["hydrogen"]["id"] = "gemini-4-ultra"
    dump_yaml(tmp_path / "config.yaml", global_data)

    loaded = load_configs(tmp_path)

    assert set(loaded.global_config.vendors[Vendor.AGY].models) == {"hydrogen", "neon"}


def test_the_default_cautious_models_are_astra_and_fable(tmp_path: Path) -> None:
    ensure_default_configs(tmp_path)
    loaded = load_configs(tmp_path)
    assert loaded.global_config.cautious_models == ("astra", "fable")
    assert "fable" in loaded.global_config.vendors[Vendor.CLAUDE].models


def test_a_configuration_written_before_the_rename_still_loads(tmp_path: Path) -> None:
    """T-076: ``chat.hydrogen`` is read as ``chat.gemini``, "hydrogen" as the member."""
    global_data, _ = write_default_configs(tmp_path)
    chat = global_data["chat"]
    chat["hydrogen"] = chat.pop("gemini")
    chat["sequential_order"] = ["hydrogen", "claude"]
    chat["default_member"] = "hydrogen"
    dump_yaml(tmp_path / "config.yaml", global_data)

    loaded = load_configs(tmp_path).global_config.chat

    assert loaded.gemini.model == "hydrogen"  # the model alias keeps its name
    assert [m.value for m in loaded.sequential_order] == ["gemini", "claude"]
    assert loaded.default_member.value == "gemini"


def test_a_chat_block_with_both_names_is_refused(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["chat"]["hydrogen"] = dict(global_data["chat"]["gemini"])
    dump_yaml(tmp_path / "config.yaml", global_data)

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    assert any("keep only 'gemini'" in i.reason for i in exc_info.value.issues)


def test_rule3_ceiling_and_tier_enforced(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["vendors"]["claude"]["ceiling"] = "sonnet"
    dump_yaml(tmp_path / "config.yaml", global_data)

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    assert any(i.path == "vendors.claude.models.opus.tier" for i in exc_info.value.issues)


def test_rule3_unknown_ceiling_rejected(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["vendors"]["codex"]["ceiling"] = "nonexistent"
    dump_yaml(tmp_path / "config.yaml", global_data)

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    assert any(i.path == "vendors.codex.ceiling" for i in exc_info.value.issues)


def test_rule4_routing_unknown_model_and_non_monotonic_ladder_rejected(tmp_path: Path) -> None:
    _, routing_data = write_default_configs(tmp_path)
    routing_data["roles"]["plan"]["primary"] = "claude/missing"
    routing_data["ladders"]["codex"] = ["sol/high", "luna/low"]
    dump_yaml(tmp_path / "routing.yaml", routing_data)

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    paths = [i.path for i in exc_info.value.issues]
    assert "roles.plan.primary" in paths
    assert "ladders.codex[1]" in paths


def test_rule4_routing_invalid_effort_in_ladder_rejected(tmp_path: Path) -> None:
    _, routing_data = write_default_configs(tmp_path)
    routing_data["ladders"]["agy"] = ["hydrogen/xhigh"]
    dump_yaml(tmp_path / "routing.yaml", routing_data)

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    assert any(i.path == "ladders.agy[0]" for i in exc_info.value.issues)


def test_rule5_concurrency_and_reserve_pct_enforced(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["concurrency"]["codex"] = 10
    global_data["reserve_pct"]["weekly"] = 120
    global_data["reserve_pct"]["five_hour"] = -5
    dump_yaml(tmp_path / "config.yaml", global_data)

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    paths = {i.path for i in exc_info.value.issues}
    assert {"concurrency.codex", "reserve_pct.weekly", "reserve_pct.five_hour"} <= paths


def test_multiple_errors_reported_together(tmp_path: Path) -> None:
    global_data, routing_data = write_default_configs(tmp_path)
    global_data["vendors"]["codex"]["models"]["bad"] = {"id": "gpt-6-huge", "tier": 9}
    global_data["concurrency"]["claude"] = 99
    routing_data["exploration_pct"] = 150
    dump_yaml(tmp_path / "config.yaml", global_data)
    dump_yaml(tmp_path / "routing.yaml", routing_data)

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    issues = exc_info.value.issues
    assert len(issues) >= 3
    for issue in issues:
        assert issue.file
        assert issue.path
        assert issue.reason
        assert issue.suggestion
    by_file = {(i.file, i.path) for i in issues}
    assert ("config.yaml", "vendors.codex.models.bad.tier") in by_file
    assert ("config.yaml", "concurrency.claude") in by_file
    assert ("routing.yaml", "exploration_pct") in by_file


def test_yaml_syntax_error_reports_file_and_line(tmp_path: Path) -> None:
    write_default_configs(tmp_path)
    (tmp_path / "config.yaml").write_text("vendors:\n  claude: [\n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    issue = exc_info.value.issues[0]
    assert issue.file == "config.yaml"
    assert issue.line is not None and issue.line >= 2
    assert f"config.yaml:{issue.line}" in issue.format_line()


def test_unknown_field_rejected_by_frozen_model(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["unknown_extra_key"] = 123
    dump_yaml(tmp_path / "config.yaml", global_data)

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    assert any(i.path == "unknown_extra_key" for i in exc_info.value.issues)


def test_missing_files_reported_together(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    files = {i.file for i in exc_info.value.issues}
    assert files == {"config.yaml", "routing.yaml"}


def test_non_mapping_yaml_root_rejected(tmp_path: Path) -> None:
    write_default_configs(tmp_path)
    (tmp_path / "routing.yaml").write_text("- just\n- a\n- list\n", encoding="utf-8")

    with pytest.raises(ConfigError) as exc_info:
        load_configs(tmp_path)

    assert any(i.file == "routing.yaml" and i.path == "<root>" for i in exc_info.value.issues)


def test_model_ref_and_ladder_rung_parsers() -> None:
    ref = ModelRef.parse("codex/sol")
    assert ref.vendor is Vendor.CODEX
    assert ref.model == "sol"
    with pytest.raises(ValueError):
        ModelRef.parse("badformat")

    rung = LadderRung.parse("sol/medium")
    assert rung.model == "sol"
    assert rung.effort == "medium"
    with pytest.raises(ValueError):
        LadderRung.parse("a/b/c")


def test_default_config_dir_uses_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = default_config_dir()
    assert path.parent == tmp_path
