"""agy ACP command lines, executable lookup and gemini_dir naming (EXE-04, EXE-08)."""

from pathlib import Path

import pytest

from agy_support import make_spec
from orchestra.drivers.agy import (
    AgyDriverError,
    AgyNotFoundError,
    KernelMcpServer,
    build_argv,
    default_gemini_root,
    gemini_dir_for,
    locate_agy,
    mcp_servers_config,
    model_name,
)
from orchestra.drivers.agy.launch import quota_argv


def test_locate_prefers_path(tmp_path: Path) -> None:
    command = locate_agy(lambda _name: "C:/tools/agy.exe", tmp_path)
    assert command.argv == ("C:/tools/agy.exe",)


def test_locate_falls_back_to_the_installer_location(tmp_path: Path) -> None:
    native = tmp_path / "agy" / "bin" / "agy.exe"
    native.parent.mkdir(parents=True)
    native.write_bytes(b"")
    assert locate_agy(lambda _name: None, tmp_path).argv == (str(native),)


def test_locate_failure_gives_cause_and_next_step(tmp_path: Path) -> None:
    with pytest.raises(AgyNotFoundError, match=r"agy --version.*AgyCommand"):
        locate_agy(lambda _name: None, tmp_path)


def test_default_root_is_under_local_app_data(tmp_path: Path) -> None:
    assert default_gemini_root(tmp_path) == tmp_path / "Orchestra" / "agy"


def test_default_root_reads_the_environment_when_not_given(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", "X:/appdata")
    assert default_gemini_root() == Path("X:/appdata") / "Orchestra" / "agy"
    monkeypatch.delenv("LOCALAPPDATA")
    assert default_gemini_root().name == "agy"


def test_gemini_dir_is_named_after_the_task_and_stays_inside_the_root(tmp_path: Path) -> None:
    assert gemini_dir_for(tmp_path, "T-0007") == tmp_path / "T-0007"
    odd = gemini_dir_for(tmp_path, "../x/y")
    assert odd.parent == tmp_path and "/" not in odd.name and "\\" not in odd.name
    assert gemini_dir_for(tmp_path, "").parent == tmp_path


@pytest.mark.parametrize(
    ("model", "effort", "expected"),
    [
        ("gemini-4-hydrogen", "low", "gemini-4-hydrogen-low"),
        ("gemini-4-hydrogen", "medium", "gemini-4-hydrogen-medium"),
        ("gemini-4-hydrogen-low", "high", "gemini-4-hydrogen-high"),
        ("gemini-4-hydrogen-high", None, "gemini-4-hydrogen-high"),
    ],
)
def test_model_name_follows_the_effort(
    tmp_path: Path, model: str, effort: str | None, expected: str
) -> None:
    assert model_name(make_spec(tmp_path, model=model, effort=effort)) == expected


def test_model_name_refuses_unknown_effort(tmp_path: Path) -> None:
    with pytest.raises(AgyDriverError, match="xhigh"):
        model_name(make_spec(tmp_path, effort="max"))


def test_build_argv_orders_acp_flags(tmp_path: Path) -> None:
    assert build_argv(("agy",), gemini_dir=tmp_path / "g", skip_permissions=True) == [
        "agy",
        "acp",
        "--gemini_dir",
        str(tmp_path / "g"),
        "--dangerously-skip-permissions",
    ]
    assert build_argv(("agy",), gemini_dir=tmp_path / "g", skip_permissions=False) == [
        "agy",
        "acp",
        "--gemini_dir",
        str(tmp_path / "g"),
    ]


def test_mcp_servers_config_formats_kernel_server() -> None:
    assert mcp_servers_config(None) == []
    server = KernelMcpServer(
        name="orchestra",
        command="python",
        args=("-m", "orc"),
        env={"ORCHESTRA_TOKEN": "tok"},
    )
    assert mcp_servers_config(server) == [
        {
            "name": "orchestra",
            "command": "python",
            "args": ["-m", "orc"],
            "env": [{"name": "ORCHESTRA_TOKEN", "value": "tok"}],
        }
    ]


def test_quota_argv_is_the_usage_command() -> None:
    assert quota_argv(("agy",), None) == ["agy", "-p", "/usage", "--output-format", "json"]
