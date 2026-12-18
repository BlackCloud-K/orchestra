"""``orchestra models``: directory and per-vendor defaults (T-092, COOP-19/20, ACC-10)."""

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from orchestra.cli.main import app
from orchestra.cli.models import ModelsDeps
from orchestra.client import KernelClient, PersonalConnection, PersonalServiceNotRunningError
from orchestra.kernel.config import load_ask_defaults
from orchestra.schemas.api import KernelInfo
from orchestra.schemas.common import Vendor
from orchestra.schemas.personal import (
    DirectoryModel,
    ModelDirectoryView,
    QuotaPool,
    ServiceInfo,
    VendorDirectory,
)

from support import write_default_configs

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
TOKEN = "m" * 32


def not_running(_state: Path) -> PersonalConnection:
    raise PersonalServiceNotRunningError("没有运行")


@pytest.fixture
def cfg(tmp_path: Path) -> Path:
    write_default_configs(tmp_path / "cfg")
    return tmp_path / "cfg"


def run(cfg: Path, *args: str, deps: ModelsDeps | None = None) -> tuple[int, str]:
    used = deps or ModelsDeps(connect=not_running, now=lambda: NOW)
    result = CliRunner().invoke(app, ["models", *args, "--config-dir", str(cfg)], obj=used)
    return result.exit_code, result.output


def state_of(cfg: Path) -> Path:
    return cfg / "personal"


def test_listing_without_the_service_uses_the_configuration(cfg: Path) -> None:
    code, output = run(cfg)
    assert code == 0, output
    assert "个人服务未运行" in output
    assert "opus" in output
    assert "[谨慎]" in output  # fable
    code, output = run(cfg, "--json")
    view = ModelDirectoryView.model_validate_json(output)
    assert [p.state for p in view.pools] == ["unknown", "unknown", "unknown"]
    assert len(view.pools) == len(view.vendors) == 3


def test_listing_one_vendor(cfg: Path) -> None:
    code, output = run(cfg, "--vendor", "gemini", "--json")
    assert code == 0, output
    view = ModelDirectoryView.model_validate_json(output)
    assert [v.vendor for v in view.vendors] == [Vendor.AGY]
    code, output = run(cfg, "--vendor", "llama")
    assert code == 1
    assert "gemini" in output


def test_each_vendor_default_is_independent(cfg: Path) -> None:
    config_before = (cfg / "config.yaml").read_bytes()
    routing_before = (cfg / "routing.yaml").read_bytes()
    code, output = run(cfg, "set-default", "claude", "sonnet")
    assert code == 0, output
    code, output = run(cfg, "set-default", "codex", "gpt-6-luna")  # by id
    assert code == 0, output
    code, output = run(cfg, "set-default", "gemini", "hydrogen")
    assert code == 0, output
    saved = load_ask_defaults(state_of(cfg)).default_models
    assert {v: c.model for v, c in saved.items()} == {
        Vendor.CLAUDE: "sonnet",
        Vendor.CODEX: "luna",
        Vendor.AGY: "hydrogen",
    }

    run(cfg, "set-default", "claude", "haiku")
    saved = load_ask_defaults(state_of(cfg)).default_models
    assert saved[Vendor.CLAUDE].model == "haiku"
    assert saved[Vendor.CODEX].model == "luna"

    code, output = run(cfg, "reset-default", "codex")
    assert code == 0
    saved = load_ask_defaults(state_of(cfg)).default_models
    assert set(saved) == {Vendor.CLAUDE, Vendor.AGY}
    code, output = run(cfg, "reset-default", "codex")
    assert "无需改动" in output

    # the group chat's choices and the routing are untouched
    assert (cfg / "config.yaml").read_bytes() == config_before
    assert (cfg / "routing.yaml").read_bytes() == routing_before

    code, output = run(cfg, "--json")
    view = ModelDirectoryView.model_validate_json(output)
    defaults = {v.vendor: v.default_model for v in view.vendors}
    assert defaults == {Vendor.CLAUDE: "haiku", Vendor.CODEX: None, Vendor.AGY: "hydrogen"}


def test_an_unknown_model_is_refused(cfg: Path) -> None:
    code, output = run(cfg, "set-default", "codex", "nope")
    assert code == 1
    assert "sol" in output
    assert load_ask_defaults(state_of(cfg)).default_models == {}


def test_a_cautious_default_needs_confirmation(cfg: Path) -> None:
    code, output = run(cfg, "set-default", "claude", "fable")
    assert code == 1
    assert "--confirm-cautious" in output
    assert load_ask_defaults(state_of(cfg)).default_models == {}
    code, output = run(cfg, "set-default", "claude", "fable", "--confirm-cautious")
    assert code == 0, output
    choice = load_ask_defaults(state_of(cfg)).default_models[Vendor.CLAUDE]
    assert choice.model == "fable"
    assert choice.cautious_confirmed
    assert choice.set_at == NOW


def test_a_broken_defaults_file_is_explained(cfg: Path) -> None:
    state_of(cfg).mkdir(parents=True)
    (state_of(cfg) / "ask-defaults.json").write_text("{", encoding="utf-8")
    code, output = run(cfg, "set-default", "claude", "opus")
    assert code == 1
    assert "删除该文件" in output


def test_listing_from_the_running_service(cfg: Path) -> None:
    view = ModelDirectoryView(
        generated_at=NOW,
        vendors=(
            VendorDirectory(
                vendor=Vendor.CODEX,
                pool="codex",
                list_source="cli",
                models=(
                    DirectoryModel(
                        key="sol",
                        id="gpt-6.2-sol",
                        name="Sol",
                        availability="fresh",
                        pool="codex",
                        source="cli",
                    ),
                ),
            ),
        ),
        pools=(QuotaPool(id="codex", vendor=Vendor.CODEX, state="fresh", source="vendor"),),
    )
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return httpx.Response(200, content=view.model_dump_json())

    def connect(state: Path) -> PersonalConnection:
        http = httpx.Client(base_url="http://127.0.0.1:9", transport=httpx.MockTransport(handler))
        return PersonalConnection(
            client=KernelClient(http, token=TOKEN, owns_client=True),
            registration=KernelInfo(port=9, pid=1, project=str(state), started_at=NOW),
            info=ServiceInfo(pid=1, state_dir=str(state), version="t"),
        )

    deps = ModelsDeps(connect=connect, now=lambda: NOW)
    code, output = run(cfg, deps=deps)
    assert code == 0, output
    assert "个人服务未运行" not in output
    assert "额度池 codex: fresh" in output
    assert seen == ["/api/v1/models"]
    code, output = run(cfg, "set-default", "codex", "sol", deps=deps)
    assert code == 0, output
    code, output = run(cfg, "set-default", "codex", "luna", deps=deps)
    assert code == 1  # the running service does not list it


def test_a_default_effort_is_set_with_the_model_and_cleared_by_leaving_it_out(cfg: Path) -> None:
    code, output = run(cfg, "set-default", "claude", "sonnet", "--effort", "low")
    assert code == 0, output
    assert "low" in output
    assert load_ask_defaults(state_of(cfg)).default_models[Vendor.CLAUDE].effort == "low"
    code, output = run(cfg, "--vendor", "claude")
    assert "sonnet · low" in output
    code, output = run(cfg, "set-default", "claude", "sonnet", "--effort", "ultra")
    assert code == 1
    assert "low" in output  # lists the efforts the model has
    assert load_ask_defaults(state_of(cfg)).default_models[Vendor.CLAUDE].effort == "low"
    code, output = run(cfg, "set-default", "claude", "sonnet")
    assert code == 0, output
    assert load_ask_defaults(state_of(cfg)).default_models[Vendor.CLAUDE].effort is None


def test_an_old_defaults_file_without_effort_still_loads(cfg: Path) -> None:
    state_of(cfg).mkdir(parents=True)
    (state_of(cfg) / "ask-defaults.json").write_text(
        '{"version": 1, "default_models": {"claude": {"model": "haiku", '
        '"cautious_confirmed": false, "set_at": "2026-12-01T09:00:00+00:00"}}}',
        encoding="utf-8",
    )
    assert load_ask_defaults(state_of(cfg)).default_models[Vendor.CLAUDE].effort is None
