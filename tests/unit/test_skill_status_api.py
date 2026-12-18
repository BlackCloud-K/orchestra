"""T-084 (B5): the console learns whether the project holds the skills, and can install them."""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from orchestra.cli.plugin import shipped_skill_files
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel

from support import TOKEN

PORT = 51378
BASE = f"http://127.0.0.1:{PORT}/api/v1"
COMMANDER = ".claude/skills/orchestra-commander/SKILL.md"
CONSOLE = {"X-Orchestra-Entry": "console"}


def make_client(kernel: Kernel) -> httpx.AsyncClient:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(
        transport=transport, base_url=BASE, headers={"Authorization": f"Bearer {TOKEN}"}
    )


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


async def test_a_project_without_the_skills_is_missing(kernel: Kernel) -> None:
    async with make_client(kernel) as client:
        body = (await client.get("/skills/status")).json()
    assert body["state"] == "missing"
    assert {f["state"] for f in body["files"]} == {"missing"}


async def test_the_install_button_writes_the_skills_and_the_notice_goes_away(
    kernel: Kernel, tmp_path: Path
) -> None:
    async with make_client(kernel) as client:
        done = await client.post("/skills:install", headers=CONSOLE)
        assert done.status_code == 200, done.text
        assert done.json()["state"] == "current"
        assert COMMANDER in done.json()["written"]
        again = await client.get("/skills/status")
        second = await client.post("/skills:install", headers=CONSOLE)
    assert again.json()["state"] == "current"
    assert second.json()["written"] == []  # nothing left to write
    shipped = shipped_skill_files()
    for rel, text in shipped.items():
        assert (tmp_path / rel).read_text(encoding="utf-8") == text
    # Only skill files: no MCP config, hook or settings are written.
    assert not (tmp_path / ".mcp.json").exists()
    assert not (tmp_path / ".claude" / "settings.json").exists()


async def test_an_old_or_partial_install_is_outdated_and_the_install_repairs_it(
    kernel: Kernel, tmp_path: Path
) -> None:
    old = tmp_path / COMMANDER
    old.parent.mkdir(parents=True)
    old.write_text("old rules\n", encoding="utf-8")
    async with make_client(kernel) as client:
        status = (await client.get("/skills/status")).json()
        assert status["state"] == "outdated"
        states = {f["path"]: f["state"] for f in status["files"]}
        assert states[COMMANDER] == "outdated"
        assert states[".agents/skills/orchestra-commander/SKILL.md"] == "missing"
        fixed = await client.post("/skills:install", headers=CONSOLE)
    assert fixed.json()["state"] == "current"
    assert old.read_text(encoding="utf-8") == shipped_skill_files()[COMMANDER]


async def test_the_installed_text_with_windows_line_endings_still_counts_as_current(
    kernel: Kernel, tmp_path: Path
) -> None:
    for rel, text in shipped_skill_files().items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    async with make_client(kernel) as client:
        assert (await client.get("/skills/status")).json()["state"] == "current"


@pytest.mark.parametrize(
    "headers", [{}, {"X-Orchestra-Entry": "cli"}, {"X-Orchestra-Entry": "mcp"}]
)
async def test_only_the_console_installs(
    kernel: Kernel, tmp_path: Path, headers: dict[str, str]
) -> None:
    async with make_client(kernel) as client:
        refused = await client.post("/skills:install", headers=headers)
    assert refused.status_code == 403
    assert "console" in refused.json()["reason"]
    assert not (tmp_path / ".claude").exists()
