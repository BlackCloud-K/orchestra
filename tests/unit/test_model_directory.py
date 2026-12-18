"""The model lists read from the CLIs (T-076).

The sample outputs are built by hand from the formats the brief describes (``codex debug models``
prints JSON, ``agy models`` prints ``<id><TAB><name>`` lines); no real CLI is started.
"""

import asyncio
import sys
from pathlib import Path

import pytest

from effects_support import load_policy
from orchestra.kernel.config import load_configs
from orchestra.kernel.console.titles import choose_title_model, title_choices
from orchestra.kernel.model_catalog import model_catalog
from orchestra.kernel.model_directory import (
    ModelDirectory,
    ModelListError,
    _list_command,  # pyright: ignore[reportPrivateUsage] - pure and worth a test of its own
    cli_runner,
    is_cautious,
    parse_agy_models,
    parse_codex_models,
    sort_efforts,
)
from orchestra.schemas.common import Vendor

from support import write_default_configs

SAMPLES = Path(__file__).resolve().parents[1] / "replay" / "models"
CODEX_TEXT = (SAMPLES / "codex_debug_models.json").read_text(encoding="utf-8")
AGY_TEXT = (SAMPLES / "agy_models.txt").read_text(encoding="utf-8")


def runner_of(outputs: dict[Vendor, str | Exception]):
    calls: list[Vendor] = []

    async def run(vendor: Vendor) -> str:
        calls.append(vendor)
        out = outputs[vendor]
        if isinstance(out, Exception):
            raise out
        return out

    run.calls = calls  # type: ignore[attr-defined]  # pyright: ignore[reportFunctionMemberAccess]
    return run


# ---------------------------------------------------------------------------- parsing


def test_codex_lists_the_visible_models_with_their_efforts() -> None:
    found = parse_codex_models(CODEX_TEXT)
    assert [m.id for m in found] == ["gpt-6.2-sol", "gpt-6-luna", "gpt-6.2-astra", "gpt-6-astra"]
    assert found[0].name == "GPT-6.2 Sol" and found[0].efforts == ("low", "medium", "high")
    assert found[2].efforts == ("medium", "high", "xhigh")  # Astra is listed, not hidden by us


@pytest.mark.parametrize(
    ("text", "word"),
    [
        ("not json at all", "did not print JSON"),
        ('{"models": 3}', "no 'models' list"),
        ("[1, 2]", "no 'models' list"),
        ('{"models": [{"slug": "x", "visibility": "hide"}]}', "no visible model"),
    ],
)
def test_a_codex_output_of_another_shape_is_an_error_with_a_next_step(text: str, word: str) -> None:
    with pytest.raises(ModelListError, match=word) as info:
        parse_codex_models(text)
    assert "the configured list is shown" in str(info.value)


def test_agy_lines_with_the_effort_in_the_id_become_one_model_with_its_efforts() -> None:
    found = parse_agy_models(AGY_TEXT)
    assert [m.id for m in found] == ["gemini-4-hydrogen", "gemini-4-neon"]
    assert found[0].name == "Gemini 4 Hydrogen" and found[0].efforts == ("low", "medium", "high")
    assert found[1].name == "Gemini 4 Neon" and found[1].efforts == ("medium", "xhigh")


def test_agy_ignores_lines_it_cannot_read_and_keeps_a_model_without_an_effort() -> None:
    found = parse_agy_models("\nheader line without a tab\nplain-model\tPlain\nbad id\tx\n")
    assert [(m.id, m.name, m.efforts) for m in found] == [("plain-model", "Plain", ())]


def test_an_agy_output_with_no_model_line_is_an_error() -> None:
    with pytest.raises(ModelListError, match="no '<id><TAB><name>' line"):
        parse_agy_models("Usage: agy models\n")


# ---------------------------------------------------------------------------- the directory


async def test_the_lists_are_read_from_the_clis_and_matched_to_configured_models(
    tmp_path: Path,
) -> None:
    configs = load_policy(tmp_path)
    directory = ModelDirectory(
        configs.global_config, runner_of({Vendor.CODEX: CODEX_TEXT, Vendor.AGY: AGY_TEXT})
    )
    await directory.refresh()

    codex = directory.listing(Vendor.CODEX)
    assert codex.source == "cli" and codex.error is None
    by_key = {m.key: m for m in codex.models}
    assert set(by_key) == {"sol", "luna", "gpt-6.2-astra", "gpt-6-astra"}
    assert by_key["sol"].tier == 3 and by_key["sol"].id == "gpt-6.2-sol"  # configured: tier known
    assert by_key["gpt-6.2-astra"].tier is None  # new to the configuration: tier unknown
    assert [k for k, m in by_key.items() if m.cautious] == ["gpt-6.2-astra", "gpt-6-astra"]

    agy = directory.listing(Vendor.AGY)
    assert [m.key for m in agy.models] == ["hydrogen", "gemini-4-neon"]
    assert agy.models[1].efforts == ("medium", "xhigh") and agy.models[1].tier is None
    # Claude Code has no listing command: the configured aliases, Fable among them.
    claude = directory.listing(Vendor.CLAUDE)
    assert claude.source == "config" and claude.error is None
    assert [m.key for m in claude.models] == ["opus", "sonnet", "haiku", "fable"]
    assert [m.key for m in claude.models if m.cautious] == ["fable"]


async def test_a_failed_read_falls_back_to_the_configuration_and_says_why(
    tmp_path: Path,
) -> None:
    configs = load_policy(tmp_path)
    runner = runner_of(
        {Vendor.CODEX: ModelListError("`codex` is not installed"), Vendor.AGY: "garbage\n"}
    )
    directory = ModelDirectory(configs.global_config, runner)
    await directory.refresh()

    codex = directory.listing(Vendor.CODEX)
    assert codex.source == "config" and codex.error == "`codex` is not installed"
    assert {m.key for m in codex.models} == {"sol", "luna"}
    agy = directory.listing(Vendor.AGY)
    assert agy.source == "config" and agy.error is not None and "agy models" in agy.error
    assert [m.key for m in agy.models] == ["hydrogen"]


async def test_an_unexpected_failure_of_the_runner_is_kept_as_the_reason(tmp_path: Path) -> None:
    configs = load_policy(tmp_path)
    directory = ModelDirectory(
        configs.global_config, runner_of({Vendor.CODEX: RuntimeError("boom"), Vendor.AGY: AGY_TEXT})
    )
    await directory.refresh()
    assert "boom" in (directory.listing(Vendor.CODEX).error or "")
    assert directory.listing(Vendor.AGY).source == "cli"


async def test_a_directory_without_a_runner_never_starts_a_cli(tmp_path: Path) -> None:
    configs = load_policy(tmp_path)
    directory = ModelDirectory(configs.global_config)
    directory.start()
    await directory.refresh()
    await directory.aclose()
    codex = directory.listing(Vendor.CODEX)
    assert codex.source == "config" and "does not read" in (codex.error or "")


async def test_a_second_read_replaces_the_first_and_a_later_failure_does_not_keep_stale_models(
    tmp_path: Path,
) -> None:
    configs = load_policy(tmp_path)
    box: dict[Vendor, str | Exception] = {Vendor.CODEX: CODEX_TEXT, Vendor.AGY: AGY_TEXT}
    directory = ModelDirectory(configs.global_config, runner_of(box))
    await directory.refresh()
    assert directory.listing(Vendor.CODEX).source == "cli"
    box[Vendor.CODEX] = ModelListError("timed out")
    await directory.refresh()
    assert directory.listing(Vendor.CODEX).error == "timed out"
    assert directory.listing(Vendor.CODEX).source == "config"


async def test_the_start_reads_in_the_background(tmp_path: Path) -> None:
    configs = load_policy(tmp_path)
    runner = runner_of({Vendor.CODEX: CODEX_TEXT, Vendor.AGY: AGY_TEXT})
    directory = ModelDirectory(configs.global_config, runner)
    directory.start()
    directory.start()  # once
    await asyncio.wait_for(directory._starting, 5)  # type: ignore[arg-type]  # pyright: ignore[reportPrivateUsage, reportArgumentType]
    await directory.aclose()
    assert sorted(runner.calls) == [Vendor.AGY, Vendor.CODEX]  # type: ignore[attr-defined]  # pyright: ignore[reportFunctionMemberAccess]


async def test_an_option_stays_findable_by_its_configured_alias_when_the_cli_stops_listing_it(
    tmp_path: Path,
) -> None:
    """A default or an earlier choice ('hydrogen') keeps working after Neon replaces it."""
    configs = load_policy(tmp_path)
    neon_only = "gemini-4-neon-medium\tGemini 4 Neon (Medium)\n"
    directory = ModelDirectory(
        configs.global_config, runner_of({Vendor.CODEX: CODEX_TEXT, Vendor.AGY: neon_only})
    )
    await directory.refresh()
    assert [m.key for m in directory.listing(Vendor.AGY).models] == ["gemini-4-neon"]
    kept = directory.option(Vendor.AGY, "hydrogen")
    assert kept is not None and kept.id == "gemini-4-hydrogen" and kept.source == "config"
    assert directory.option(Vendor.AGY, "nonesuch") is None
    assert directory.efforts(Vendor.AGY, "gemini-4-neon") == ("medium",)
    assert directory.efforts(Vendor.AGY, "nonesuch") == ("low", "medium", "high")


async def test_the_catalog_carries_the_source_the_reason_and_the_cautious_marks(
    tmp_path: Path,
) -> None:
    configs = load_policy(tmp_path)
    directory = ModelDirectory(
        configs.global_config,
        runner_of({Vendor.CODEX: CODEX_TEXT, Vendor.AGY: ModelListError("agy is missing")}),
    )
    await directory.refresh()
    catalog = model_catalog(configs, directory)
    by_vendor = {v.vendor: v for v in catalog.vendors}
    assert by_vendor[Vendor.CODEX].source == "cli" and by_vendor[Vendor.CODEX].error is None
    assert by_vendor[Vendor.AGY].source == "config"
    assert by_vendor[Vendor.AGY].error == "agy is missing"
    astra = next(m for m in by_vendor[Vendor.CODEX].models if m.id == "gpt-6.2-astra")
    assert astra.cautious and astra.tier is None and astra.efforts == ("medium", "high", "xhigh")
    assert catalog.cautious == ("astra", "fable")


def test_cautious_names_match_any_part_of_an_alias_an_id_or_a_display_name() -> None:
    assert is_cautious(("astra", "fable"), "gpt-6.2-astra")
    assert is_cautious(("astra",), "x", "GPT Astra Max")
    assert is_cautious(("FABLE",), "fable")
    assert not is_cautious(("astra", "fable"), "gpt-6.2-sol", "GPT-6.2 Sol")
    assert not is_cautious((" ", ""), "anything")  # blank patterns match nothing


# ---------------------------------------------------------------------------- the CLI runner


def test_the_list_command_of_each_vendor(tmp_path: Path) -> None:
    fake = tmp_path / "codex.exe"
    fake.write_text("", encoding="utf-8")
    assert _list_command(Vendor.CODEX, str(fake))[-2:] == ("debug", "models")
    assert _list_command(Vendor.AGY, "C:/tools/agy.exe") == ("C:/tools/agy.exe", "models")
    with pytest.raises(ValueError, match="no command that lists models"):
        _list_command(Vendor.CLAUDE, None)


async def test_a_missing_cli_is_a_failure_with_its_reason(tmp_path: Path) -> None:
    run = cli_runner({Vendor.CODEX: str(tmp_path / "nonesuch.exe")})
    with pytest.raises(ModelListError, match="does not exist"):
        await run(Vendor.CODEX)
    with pytest.raises(ModelListError, match="could not start"):
        await cli_runner({Vendor.AGY: str(tmp_path / "nonesuch.exe")})(Vendor.AGY)


async def test_a_cli_that_exits_with_an_error_is_a_failure(tmp_path: Path) -> None:
    # The Python interpreter stands in for the CLI: ``python models`` is not a script, so it
    # exits non-zero. No vendor CLI is started.
    run = cli_runner({Vendor.AGY: sys.executable})
    with pytest.raises(ModelListError, match="exited with code"):
        await run(Vendor.AGY)


# ---------------------------------------------------------------------------- the API and the text


async def test_the_refresh_route_reads_again_and_answers_with_the_catalog(tmp_path: Path) -> None:
    import httpx  # noqa: PLC0415

    from orchestra.kernel.api import create_app  # noqa: PLC0415
    from orchestra.kernel.clock import ManualClock  # noqa: PLC0415
    from orchestra.kernel.core import Kernel  # noqa: PLC0415

    configs = load_policy(tmp_path / "config")
    box: dict[Vendor, str | Exception] = {
        Vendor.CODEX: ModelListError("codex is busy"),
        Vendor.AGY: AGY_TEXT,
    }
    directory = ModelDirectory(configs.global_config, runner_of(box))
    token = "t" * 32
    async with Kernel.open(tmp_path / "p", clock=ManualClock()) as kernel:
        app = create_app(kernel, token, 1, configs=configs, models=directory)
        headers = {"Authorization": f"Bearer {token}"}
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:1/api/v1", headers=headers
        ) as client:
            first = (await client.get("/project/models")).json()
            codex = next(v for v in first["vendors"] if v["vendor"] == "codex")
            assert codex["source"] == "config" and "not read yet" in codex["error"]
            box[Vendor.CODEX] = CODEX_TEXT  # the vendor works again
            refreshed = await client.post("/project/models:refresh")
            assert refreshed.status_code == 200, refreshed.text
            vendors = {v["vendor"]: v for v in refreshed.json()["vendors"]}
            assert vendors["codex"]["source"] == "cli" and vendors["codex"]["error"] is None
            assert {m["alias"] for m in vendors["codex"]["models"]} >= {"gpt-6.2-astra", "sol"}
            assert vendors["agy"]["source"] == "cli"
            assert refreshed.json()["cautious"] == ["astra", "fable"]


def test_the_commander_reads_the_source_the_reason_and_the_cautious_marks(tmp_path: Path) -> None:
    from orchestra.mcp.tools import format_model_catalog  # noqa: PLC0415

    configs = load_policy(tmp_path)
    text = format_model_catalog(model_catalog(configs))
    assert "fable=fable(tier 3) CAUTIOUS" in text
    assert "list: this run does not read the CLIs' model lists" in text
    assert "cautious models (names): astra, fable" in text


# ---------------------------------------------------------------------------- T-174: effort order


def test_efforts_run_from_the_lowest_to_the_highest() -> None:
    assert sort_efforts(["high", "xhigh", "medium", "low"]) == ("low", "medium", "high", "xhigh")
    assert sort_efforts(["max", "minimal", "high", "low", "none"]) == (
        "none",
        "minimal",
        "low",
        "high",
        "max",
    )
    # unknown efforts come after the known ones, in their original order; duplicates drop
    assert sort_efforts(["zeta", "high", "alpha", "low", "high"]) == (
        "low",
        "high",
        "zeta",
        "alpha",
    )
    assert sort_efforts([]) == ()


def test_parsed_lists_are_sorted_for_every_vendor() -> None:
    agy = parse_agy_models(
        "gemini-4-hydrogen-high\tH (high)\ngemini-4-hydrogen-xhigh\tH (xhigh)\n"
        "gemini-4-hydrogen-medium\tH (medium)\ngemini-4-hydrogen-low\tH (low)\n"
    )
    assert agy[0].efforts == ("low", "medium", "high", "xhigh")
    codex = parse_codex_models(
        '{"models": [{"slug": "m", "visibility": "list", "supported_reasoning_levels": '
        '[{"effort": "high"}, {"effort": "low"}, {"effort": "medium"}], '
        '"default_reasoning_level": "high"}]}'
    )
    assert codex[0].efforts == ("low", "medium", "high")
    assert codex[0].default_effort == "high"


async def test_the_directory_lists_sorted_efforts_and_titles_use_the_lowest(
    tmp_path: Path,
) -> None:
    cfg = tmp_path / "cfg"
    write_default_configs(cfg)
    config = load_configs(cfg).global_config
    scrambled = config.model_copy(
        update={
            "vendors": {
                v: c.model_copy(update={"efforts": ("high", "low", "medium")})
                for v, c in config.vendors.items()
            }
        }
    )
    directory = ModelDirectory(scrambled)
    haiku = next(m for m in directory.listing(Vendor.CLAUDE).models if m.key == "haiku")
    assert haiku.efforts == ("low", "medium", "high")
    assert directory.efforts(Vendor.CLAUDE, "haiku") == ("low", "medium", "high")
    pick = choose_title_model(directory, lambda v: v is Vendor.CLAUDE)
    assert pick is not None and pick.effort == "low"

    async def runner(vendor: Vendor) -> str:
        if vendor is Vendor.AGY:
            return (
                "gemini-4-hydrogen-high\tH (high)\ngemini-4-hydrogen-xhigh\tH (xhigh)\n"
                "gemini-4-hydrogen-medium\tH (medium)\ngemini-4-hydrogen-low\tH (low)\n"
            )
        raise ModelListError("not read in this test")

    read = ModelDirectory(config, runner)
    await read.refresh()
    hydrogen = next(m for m in read.listing(Vendor.AGY).models if m.key == "hydrogen")
    assert hydrogen.efforts == ("low", "medium", "high", "xhigh")
    (first, *_rest) = title_choices(read, lambda v: v is Vendor.AGY)
    assert (first.key, first.effort) == ("hydrogen", "low")
