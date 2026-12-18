"""The brains' model choice follows the lists the CLIs offer (T-076): the dropdown holds the
listed models (cautious ones marked), a model's efforts come from its listing, the choice is not
limited by the executors' tier ceiling, and an old choice keeps working."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from brain_support import CLAUDE, GEMINI, BrainRig, fake_brain, make_rig
from orchestra.kernel.brains_api import register_brain_routes
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import load_configs
from orchestra.kernel.model_directory import ModelDirectory, ModelListError
from orchestra.schemas.brains import BrainChanged, BrainsView, BrainView
from orchestra.schemas.common import Vendor

from support import write_default_configs

BASE = "http://127.0.0.1:51234/api/v1"
AGY_TEXT = (
    "gemini-4-hydrogen-low\tGemini 4 Hydrogen (Low)\n"
    "gemini-4-hydrogen-medium\tGemini 4 Hydrogen (Medium)\n"
    "gemini-4-neon-medium\tGemini 4 Neon (Medium)\n"
    "gemini-4-neon-xhigh\tGemini 4 Neon (XHigh)\n"
)


class Outputs:
    """What the fake list commands print (never a real CLI)."""

    def __init__(self) -> None:
        self.agy: str | Exception = AGY_TEXT
        self.runs = 0

    async def __call__(self, vendor: Vendor) -> str:
        self.runs += 1
        if vendor is Vendor.AGY:
            if isinstance(self.agy, Exception):
                raise self.agy
            return self.agy
        raise ModelListError("codex is not part of this test")


@pytest.fixture
def outputs() -> Outputs:
    return Outputs()


@pytest.fixture
async def rig(tmp_path: Path, clock: ManualClock, outputs: Outputs) -> AsyncIterator[BrainRig]:
    write_default_configs(tmp_path / "config")
    config = load_configs(tmp_path / "config").global_config
    directory = ModelDirectory(config, outputs)
    await directory.refresh()
    made = await make_rig(
        tmp_path,
        clock,
        {CLAUDE: fake_brain(Vendor.CLAUDE), GEMINI: fake_brain(Vendor.AGY)},
        models=directory,
    )
    yield made
    await made.close()


@pytest.fixture
async def client(rig: BrainRig) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    register_brain_routes(app, rig.host)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE) as c:
        yield c


async def brains(client: httpx.AsyncClient) -> dict[str, BrainView]:
    view = BrainsView.model_validate((await client.get("/brains")).json())
    return {b.member.value: b for b in view.brains}


async def test_the_view_lists_what_the_cli_offers_with_efforts_per_model(
    client: httpx.AsyncClient,
) -> None:
    gemini = (await brains(client))["gemini"]
    assert gemini.models_source == "cli" and gemini.models_error is None
    assert gemini.models == ("hydrogen", "gemini-4-neon")
    neon = gemini.model_options[1]
    assert (neon.name, neon.efforts, neon.tier) == ("Gemini 4 Neon", ("medium", "xhigh"), None)
    claude = (await brains(client))["claude"]
    assert claude.models_source == "config"
    assert [o.key for o in claude.model_options if o.cautious] == ["fable"]


async def test_a_new_model_and_its_effort_can_be_chosen_and_run(
    client: httpx.AsyncClient, rig: BrainRig
) -> None:
    ok = await client.post("/brains/gemini", json={"model": "gemini-4-neon", "effort": "xhigh"})
    assert ok.status_code == 200, ok.text
    changed = BrainChanged.model_validate(ok.json())
    assert (changed.brain.model, changed.brain.effort) == ("gemini-4-neon", "xhigh")
    assert rig.host.choice(GEMINI).model == "gemini-4-neon"
    spec = rig.host._spec(GEMINI, rig.host.choice(GEMINI))  # pyright: ignore[reportPrivateUsage]
    assert (spec.model, spec.effort) == ("gemini-4-neon", "xhigh")  # the CLI's own id is used


async def test_an_effort_the_chosen_model_does_not_support_is_refused(
    client: httpx.AsyncClient,
) -> None:
    refused = await client.post("/brains/gemini", json={"model": "gemini-4-neon", "effort": "low"})
    assert refused.status_code == 422
    assert "effort 'low' is not offered for gemini-4-neon" in refused.json()["reason"]
    assert "medium" in refused.json()["hint"]


async def test_a_cautious_model_is_chosen_by_hand_without_a_confirmation(
    client: httpx.AsyncClient,
) -> None:
    """The user picks the brain's model with their own hand: that is the confirmation."""
    ok = await client.post("/brains/claude", json={"model": "fable", "effort": "high"})
    assert ok.status_code == 200, ok.text
    assert (await brains(client))["claude"].model == "fable"


async def test_the_tier_ceiling_does_not_limit_the_brains_choice(
    client: httpx.AsyncClient,
) -> None:
    # claude's ceiling is opus (tier 3); every configured claude model is on the list.
    shown = (await brains(client))["claude"].models
    assert {"opus", "sonnet", "haiku", "fable"} <= set(shown)


async def test_an_earlier_choice_keeps_working_after_the_cli_stops_listing_the_model(
    client: httpx.AsyncClient, rig: BrainRig, outputs: Outputs
) -> None:
    ok = await client.post("/brains/gemini", json={"model": "hydrogen", "effort": "low"})
    assert ok.status_code == 200, ok.text
    outputs.agy = "gemini-4-neon-medium\tGemini 4 Neon (Medium)\n"
    await rig.host.models.refresh()
    gemini = (await brains(client))["gemini"]
    assert gemini.model == "hydrogen"  # the choice in force is always on the list
    assert "hydrogen" in gemini.models
    assert rig.host._spec(GEMINI, rig.host.choice(GEMINI)).model == "gemini-4-hydrogen"  # pyright: ignore[reportPrivateUsage]


async def test_a_failed_read_leaves_the_configured_list_and_the_reason_in_the_view(
    client: httpx.AsyncClient, rig: BrainRig, outputs: Outputs
) -> None:
    outputs.agy = ModelListError("agy is not installed")
    await rig.host.models.refresh()
    gemini = (await brains(client))["gemini"]
    assert gemini.models_source == "config" and gemini.models_error == "agy is not installed"
    assert gemini.models == ("hydrogen",)


async def test_the_old_member_name_is_taken_in_the_path(client: httpx.AsyncClient) -> None:
    ok = await client.post("/brains/hydrogen", json={"model": "hydrogen", "effort": "low"})
    assert ok.status_code == 200 and ok.json()["brain"]["member"] == "gemini"


async def test_the_title_is_made_by_the_cheapest_model_that_is_not_cautious(
    rig: BrainRig,
) -> None:
    alias, model_id, _effort = rig.host._cheapest(CLAUDE)  # pyright: ignore[reportPrivateUsage]
    assert (alias, model_id) == ("haiku", "claude-haiku-5-5")
    # Even when a cautious model would be the cheapest by tier, it is not picked.
    vcfg = rig.config.vendors[Vendor.CLAUDE]
    cheap = vcfg.models["fable"].model_copy(update={"tier": 1})
    vendors = {
        **rig.config.vendors,
        Vendor.CLAUDE: vcfg.model_copy(update={"models": {**vcfg.models, "fable": cheap}}),
    }
    rig.host._config = rig.config.model_copy(update={"vendors": vendors})  # pyright: ignore[reportPrivateUsage]
    assert rig.host._cheapest(CLAUDE)[0] == "haiku"  # pyright: ignore[reportPrivateUsage]
