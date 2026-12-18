"""The three-layer capability directory and the compact ``ask_models`` (T-172)."""

import asyncio
import json
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_personal_proxy import PID, FakeService, call, proxy, register

from orchestra.drivers.delegate_caps import KEY_CAPABILITIES, delegate_capabilities
from orchestra.kernel.api import personal_model_directory
from orchestra.kernel.config import load_configs
from orchestra.kernel.model_directory import (
    ModelDirectory,
    current_capabilities,
    model_capabilities,
    usable_now,
)
from orchestra.kernel.reducers.state import KernelState, VendorState
from orchestra.mcp.personal import (
    ASK_DESCRIPTION,
    ASK_MODELS_DESCRIPTION,
    PERSONAL_TOOLS_BY_NAME,
    compact_directory,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import GlobalConfig, QuotaConfig
from orchestra.schemas.models import ModelOption, ModelSource
from orchestra.schemas.payloads import QuotaWindowReading
from orchestra.schemas.personal import AskDefaults, ModelDirectoryView, PoolState

from support import write_default_configs

NOW = datetime(2026, 12, 15, 10, 0, tzinfo=UTC)


def config_of(tmp_path: Path, **patch: Any) -> GlobalConfig:
    write_default_configs(tmp_path / "cfg")
    config = load_configs(tmp_path / "cfg").global_config
    return config.model_copy(update=patch) if patch else config


def view_of(
    config: GlobalConfig, state: KernelState | None = None, only: Vendor | None = None
) -> ModelDirectoryView:
    return personal_model_directory(
        ModelDirectory(config),
        state or KernelState(),
        QuotaConfig(read_interval_minutes=10),
        AskDefaults(),
        now=NOW,
        only=only,
    )


# ---------------------------------------------------------------------------- layer 2


@pytest.mark.parametrize("vendor", list(Vendor))
def test_every_delegate_capability_has_a_value_a_source_and_a_basis(vendor: Vendor) -> None:
    items = delegate_capabilities(vendor)
    assert {i.name for i in items} >= set(KEY_CAPABILITIES)
    assert len({i.name for i in items}) == len(items)
    for item in items:
        assert item.layer == "delegate"
        assert item.note, f"{item.name} names no basis"
        if item.value == "unknown":
            assert item.source == "unknown"  # no basis, no claim
        else:
            assert item.source in ("measured", "vendor_declared")
        if item.source == "measured":
            assert "2026-" in item.note or "docs/" in item.note  # names a dated repo source


def test_measured_values_cite_their_probe_and_unprobed_ones_stay_unknown() -> None:
    claude = {i.name: i for i in delegate_capabilities(Vendor.CLAUDE)}
    codex = {i.name: i for i in delegate_capabilities(Vendor.CODEX)}
    agy = {i.name: i for i in delegate_capabilities(Vendor.AGY)}
    for vendor_items in (claude, codex, agy):
        for name in ("web_search", "native_subagents", "image_input"):
            assert vendor_items[name].source == "measured"  # T-177 probe
            assert "notes/r5-capability-probe.md" in (vendor_items[name].note or "")
    assert claude["web_fetch"].source == codex["web_fetch"].source == "measured"
    assert agy["web_fetch"].value == "yes"  # R6: downloaded through the shell
    assert "notes/r6-delegate-followups.md" in (agy["web_fetch"].note or "")
    assert "no network" in (codex["shell"].note or "")
    assert all(v["session_resume"].source == "measured" for v in (claude, codex, agy))


# ---------------------------------------------------------------------------- layer 1


def option(model_id: str, efforts: tuple[str, ...], source: ModelSource) -> ModelOption:
    return ModelOption(
        key=model_id,
        id=model_id,
        name=model_id,
        efforts=efforts,
        source=source,
    )


def test_vision_is_declared_for_claude_and_unknown_elsewhere() -> None:
    claude = {i.name: i for i in model_capabilities(option("claude-opus-5-5", (), "config"))}
    assert (claude["vision"].value, claude["vision"].source) == ("yes", "vendor_declared")
    other = {i.name: i for i in model_capabilities(option("gpt-6.2-sol", (), "config"))}
    assert (other["vision"].value, other["vision"].source) == ("unknown", "unknown")


def test_efforts_count_as_declared_only_when_the_cli_listed_them() -> None:
    listed = {i.name: i for i in model_capabilities(option("m", ("low", "high"), "cli"))}
    assert listed["reasoning_effort"].source == "vendor_declared"
    assert "low, high" in (listed["reasoning_effort"].note or "")
    configured = {i.name: i for i in model_capabilities(option("m", ("low",), "config"))}
    assert configured["reasoning_effort"].value == "unknown"


# ---------------------------------------------------------------------------- layer 3


def test_current_follows_the_configuration(tmp_path: Path) -> None:
    config = config_of(tmp_path)
    items = {i.name: i for i in current_capabilities(config, Vendor.CODEX, "fresh", None)}
    assert items["vendor_enabled"].value == "yes"
    assert items["calls_orchestra"].value == "no"
    assert items["shell"].value == "yes"  # the default level is extended
    assert all(i.layer == "current" and i.source == "config" for i in items.values())

    perms = config.delegates.permissions.model_copy(
        update={"level": "basic", "extra_dirs": (tmp_path.resolve(),)}
    )
    basic = config.model_copy(
        update={
            "delegates": config.delegates.model_copy(update={"permissions": perms}),
            "concurrency": config.concurrency.model_copy(update={"agy": 0}),
        }
    )
    got = {i.name: i for i in current_capabilities(basic, Vendor.AGY, "paused", "12-16T00:00")}
    assert got["shell"].value == "no" and got["file_write"].value == "yes"
    assert got["vendor_enabled"].value == "no" and got["vendor_paused"].value == "yes"
    assert str(tmp_path.resolve()) in (got["allowed_dirs"].note or "")


@pytest.mark.parametrize(
    ("state", "expected"),
    [("fresh", "yes"), ("unknown", "yes"), ("stale", "yes"), ("exhausted", "no"), ("paused", "no")],
)
def test_usable_now_by_pool_state(tmp_path: Path, state: PoolState, expected: str) -> None:
    value, why = usable_now(config_of(tmp_path), Vendor.CLAUDE, state, "12-16")
    assert value == expected
    assert (why is not None) == (state != "fresh")


# ---------------------------------------------------------------------------- the directory


def test_the_directory_carries_all_three_layers_and_the_old_fields(tmp_path: Path) -> None:
    view = view_of(config_of(tmp_path))
    for vendor in view.vendors:
        assert vendor.delegate_capabilities and vendor.current
        for model in vendor.models:
            assert model.capability_items
            assert "shell" in model.capabilities or vendor.vendor is not Vendor.CLAUDE
            assert model.usable_now == "yes"
    claude = next(v for v in view.vendors if v.vendor is Vendor.CLAUDE)
    assert "vision" in claude.models[0].capabilities
    ModelDirectoryView.model_validate_json(view.model_dump_json())  # old clients still parse


def test_a_paused_vendor_is_not_usable(tmp_path: Path) -> None:
    state = KernelState(vendors={Vendor.CODEX: VendorState(paused_until=NOW + timedelta(hours=2))})
    view = view_of(config_of(tmp_path), state)
    codex = next(v for v in view.vendors if v.vendor is Vendor.CODEX)
    assert {m.usable_now for m in codex.models} == {"no"}
    assert "paused" in (codex.models[0].usable_reason or "")


def test_querying_never_reads_quota_or_starts_a_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*_a: object, **_k: object) -> None:
        raise AssertionError("the directory query started a process")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", refuse)
    view = view_of(config_of(tmp_path))
    compact_directory(view)
    assert {p.state for p in view.pools} == {"unknown"}  # nothing was read


async def test_the_models_route_triggers_no_quota_read(tmp_path: Path) -> None:
    import httpx  # noqa: PLC0415 - only this test needs it

    from orchestra.kernel.api import create_app  # noqa: PLC0415
    from orchestra.kernel.clock import ManualClock  # noqa: PLC0415
    from orchestra.kernel.core import Kernel  # noqa: PLC0415

    reads: list[str] = []

    async def refresh() -> None:
        reads.append("read")

    write_default_configs(tmp_path / "cfg")
    configs = load_configs(tmp_path / "cfg")
    async with Kernel.open(tmp_path / "state", clock=ManualClock(NOW)) as kernel:
        app = create_app(
            kernel,
            "tok",
            1,
            configs=configs,
            models=ModelDirectory(configs.global_config),
            quota_config=QuotaConfig(read_interval_minutes=10),
            refresh_quota=refresh,
            personal=True,
        )
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://127.0.0.1:1",
            headers={"Authorization": "Bearer tok"},
        ) as client:
            resp = await client.get("/api/v1/models")
    assert resp.status_code == 200
    assert reads == []


# ---------------------------------------------------------------------------- compact / detail


def test_compact_is_one_line_per_model_and_one_quota_line_per_vendor(tmp_path: Path) -> None:
    state = KernelState(
        vendors={
            Vendor.CLAUDE: VendorState(
                windows=(
                    QuotaWindowReading(
                        name="five_hour", used_percent=40, resets_at=NOW + timedelta(hours=3)
                    ),
                ),
                read_at=NOW,
            )
        }
    )
    config = config_of(tmp_path)
    view = view_of(config, state)
    text = compact_directory(view)
    models = sum(len(v.models) for v in view.vendors)
    lines = [ln for ln in text.splitlines() if ln.startswith("  ") and " | " in ln]
    assert len(lines) == models
    opus = next(ln for ln in lines if ln.strip().startswith("opus"))
    assert "efforts low/medium/high" in opus
    assert "usable now" in opus
    assert "quota" not in opus  # the pool is shown once per vendor, not per model
    quota = [ln for ln in text.splitlines() if ln.strip().startswith("quota ")]
    assert len(quota) == len(view.vendors)
    claude = next(ln for ln in quota if "claude models" in ln)
    assert "five_hour 60% left" in claude and "resets 2026-12-15T13:00" in claude
    assert "vision yes" in opus
    assert "[cautious]" in next(ln for ln in lines if ln.strip().startswith("fable"))
    assert "yes:" in text
    # A vendor line names its unknown capabilities only when it has some.
    has_unknown = any(
        item.value == "unknown" for vendor in Vendor for item in delegate_capabilities(vendor)
    )
    assert ("unknown:" in text) == has_unknown
    assert len(text) < len(view.model_dump_json(exclude_none=True, indent=1)) / 2


def test_ask_models_is_compact_by_default_and_detailed_on_request(tmp_path: Path) -> None:
    state = tmp_path / "state"
    register(state, pid=PID)
    service = FakeService(state)
    server = proxy(state, service)
    failed, text = call(server, "ask_models", {})
    assert not failed
    assert text.startswith("Capabilities are for background delegates")
    failed, text = call(server, "ask_models", {"detail": True})
    assert not failed and json.loads(text)["generated_at"]
    failed, text = call(server, "ask_models", {"detail": "yes"})
    assert failed and "true or false" in text
    assert all(method == "GET" for method, _ in service.paths())


# ---------------------------------------------------------------------------- hints


def test_tool_descriptions_carry_a_few_short_hints() -> None:
    ask = PERSONAL_TOOLS_BY_NAME["ask"].description
    assert ask == ASK_DESCRIPTION
    for word in ("AGENTS.md", "local file", "Git diff", "worktree", "extra_dirs"):
        assert word in ask
    hints = ask[ask.index("Hints, not rules") :]
    assert len(hints) < 500
    assert "detail" in ASK_MODELS_DESCRIPTION
    assert "detail" in PERSONAL_TOOLS_BY_NAME["ask_models"].input_schema["properties"]
