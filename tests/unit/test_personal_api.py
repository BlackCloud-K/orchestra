"""The personal HTTP application mounts only the personal routes (T-087, COOP-10)."""

from pathlib import Path

from fastapi import FastAPI
from fastapi.routing import APIRoute
from starlette.routing import Mount

from orchestra.kernel.api import PERSONAL_ROUTES, create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.personal_asks import AskService
from orchestra.kernel.personal_asks_api import ASK_ROUTES
from orchestra.schemas.config import ConcurrencyConfig

PREFIX = "/api/v1"
CATCH_ALL = PREFIX + "/{rest:path}"


def routes_of(app: FastAPI) -> set[tuple[str, str]]:
    return {
        (method, route.path)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in (route.methods or set())
    }


async def test_personal_app_mounts_exactly_the_personal_routes(tmp_path: Path) -> None:
    kernel = Kernel.open(tmp_path / "state", clock=ManualClock())
    try:
        asks = AskService(
            kernel,
            {},
            state_dir=tmp_path / "state",
            clock=ManualClock(),
            concurrency=ConcurrencyConfig(codex=1, claude=1, agy=1, total=3),
            env={},
            default_cwd=tmp_path,
        )
        app = create_app(kernel, "t", 1, personal=True, asks=asks)
        mounted = {r for r in routes_of(app) if r[1] != CATCH_ALL}
        assert mounted == {(m, PREFIX + p) for m, p in PERSONAL_ROUTES}
        # Only the personal console's files (T-095); the project console page is not served.
        mounts = [r for r in app.routes if isinstance(r, Mount)]
        assert [type(m.app).__name__ for m in mounts] == ["_PersonalConsoleFiles"]
        # Without a request queue (T-093) the ask routes are left out; the rest stay.
        bare = {
            r for r in routes_of(create_app(kernel, "t", 1, personal=True)) if r[1] != CATCH_ALL
        }
        assert bare == {(m, PREFIX + p) for m, p in PERSONAL_ROUTES - ASK_ROUTES}
    finally:
        await kernel.close()


async def test_project_app_keeps_its_routes(tmp_path: Path) -> None:
    kernel = Kernel.open(tmp_path / "repo", clock=ManualClock())
    try:
        routes = routes_of(create_app(kernel, "t", 1))
        assert ("POST", PREFIX + "/missions") in routes
        assert ("POST", PREFIX + "/jobs") in routes
        assert ("POST", PREFIX + "/missions") not in routes_of(
            create_app(kernel, "t", 1, personal=True)
        )
    finally:
        await kernel.close()


def test_serve_personal_refuses_a_project_argument(tmp_path: Path) -> None:
    from typer.testing import CliRunner  # noqa: PLC0415

    from orchestra.cli.main import app  # noqa: PLC0415

    result = CliRunner().invoke(
        app, ["serve", str(tmp_path), "--personal", "--config-dir", str(tmp_path / "cfg")]
    )
    assert result.exit_code == 1
    assert "--personal" in result.output
    assert not (tmp_path / "cfg").exists()
