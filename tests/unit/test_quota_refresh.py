"""Real-time quota refresh: throttling, concurrent coalescing, and poller reset (CON-05)."""

import asyncio
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from orchestra.drivers.base import QuotaWindow
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import LoadedConfigs, ensure_default_configs, load_configs
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.quota import QuotaEffects
from orchestra.kernel.quota import QuotaReading
from orchestra.schemas.common import Vendor

from support import TOKEN

PORT = 51237
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
JS_POLL = (
    Path(__file__).resolve().parents[2]
    / "src"
    / "orchestra"
    / "console"
    / "static"
    / "js"
    / "quota_poll.js"
)
NODE = shutil.which("node")


class _CountingReader:
    def __init__(self, *, delay_s: float = 0.0, fail_codex: bool = False) -> None:
        self.calls: dict[Vendor, int] = dict.fromkeys(Vendor, 0)
        self.delay_s = delay_s
        self.fail_codex = fail_codex
        self.used = 10.0

    async def read(self, vendor: Vendor) -> QuotaReading:
        self.calls[vendor] += 1
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        if self.fail_codex and vendor is Vendor.CODEX:
            raise RuntimeError("codex cli error")
        return QuotaReading(
            windows=(
                QuotaWindow(
                    name="weekly",
                    used_percent=self.used,
                    resets_at=datetime(2026, 12, 16, tzinfo=UTC),
                ),
            )
        )


def _configs(tmp_path: Path) -> LoadedConfigs:
    cfg = tmp_path / "cfg"
    ensure_default_configs(cfg)
    return load_configs(cfg)


async def test_quota_refresh_throttle_and_partial_failure(
    tmp_path: Path, clock: ManualClock
) -> None:
    reader = _CountingReader(fail_codex=True)
    async with Kernel.open(tmp_path / "proj", clock=clock) as kernel:
        effects = QuotaEffects(
            kernel,
            _configs(tmp_path),
            reader=reader,
            timers=None,
            clock=clock,
            commit=kernel.emit,
            resolved=set(),
        )
        app = create_app(kernel, TOKEN, PORT, refresh_quota=effects.refresh_now)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as client:
            # Unauthorized rejected
            assert (
                await client.post("/quota:refresh", headers={"Authorization": ""})
            ).status_code == 401

            # First refresh reads all 3 vendors; codex failure does not block claude/agy
            r1 = await client.post("/quota:refresh")
            assert r1.status_code == 200
            assert reader.calls == {Vendor.CLAUDE: 1, Vendor.CODEX: 1, Vendor.AGY: 1}
            by_v = {v["vendor"]: v for v in r1.json()["vendors"]}
            assert by_v["claude"]["windows"][0]["used_percent"] == 10.0
            assert by_v["agy"]["windows"][0]["used_percent"] == 10.0

            # Within 30s -> throttled, returns cached without calling reader
            clock.advance(timedelta(seconds=15))
            reader.used = 25.0
            r2 = await client.post("/quota:refresh")
            assert r2.status_code == 200
            assert reader.calls == {Vendor.CLAUDE: 1, Vendor.CODEX: 1, Vendor.AGY: 1}
            by_v2 = {v["vendor"]: v for v in r2.json()["vendors"]}
            assert by_v2["claude"]["windows"][0]["used_percent"] == 10.0

            # After 30s -> real refresh runs again
            clock.advance(timedelta(seconds=16))
            r3 = await client.post("/quota:refresh")
            assert r3.status_code == 200
            assert reader.calls == {Vendor.CLAUDE: 2, Vendor.CODEX: 2, Vendor.AGY: 2}
            by_v3 = {v["vendor"]: v for v in r3.json()["vendors"]}
            assert by_v3["claude"]["windows"][0]["used_percent"] == 25.0


async def test_quota_refresh_coalesces_concurrent_requests(
    tmp_path: Path, clock: ManualClock
) -> None:
    reader = _CountingReader(delay_s=0.05)
    async with Kernel.open(tmp_path / "proj", clock=clock) as kernel:
        effects = QuotaEffects(
            kernel,
            _configs(tmp_path),
            reader=reader,
            timers=None,
            clock=clock,
            commit=kernel.emit,
            resolved=set(),
        )
        app = create_app(kernel, TOKEN, PORT, refresh_quota=effects.refresh_now)
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as client:
            r1, r2 = await asyncio.gather(
                client.post("/quota:refresh"),
                client.post("/quota:refresh"),
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            assert reader.calls == {Vendor.CLAUDE: 1, Vendor.CODEX: 1, Vendor.AGY: 1}
            for resp in (r1, r2):
                by_v = {v["vendor"]: v for v in resp.json()["vendors"]}
                assert by_v["claude"]["windows"][0]["used_percent"] == 10.0


@pytest.mark.skipif(NODE is None, reason="node not available")
def test_quota_poller_resets_60s_timer_on_manual_refresh() -> None:
    assert NODE is not None
    url = JS_POLL.as_uri()
    script = f"""
import assert from "node:assert/strict";
import {{ createQuotaPoller, QUOTA_REFRESH_MS }} from {url!r};

assert.equal(QUOTA_REFRESH_MS, 60000);

let nextId = 1;
const timers = new Map();
const cleared = [];
let refreshCount = 0;
let resolveRefresh = null;

const poller = createQuotaPoller({{
  refresh: () => {{
    refreshCount += 1;
    return new Promise((r) => {{ resolveRefresh = r; }});
  }},
  setTimeoutFn: (fn, ms) => {{
    const id = nextId++;
    timers.set(id, {{ fn, ms }});
    return id;
  }},
  clearTimeoutFn: (id) => {{
    cleared.push(id);
    timers.delete(id);
  }},
}});

poller.start({{ immediate: false }});
assert.equal(timers.size, 1);
const firstId = [...timers.keys()][0];
assert.equal(timers.get(firstId).ms, 60000);

// Manual trigger cancels the pending 60s timer and starts refresh
const p1 = poller.trigger();
assert.ok(cleared.includes(firstId));
assert.equal(timers.size, 0);
assert.equal(poller.isRefreshing(), true);
assert.equal(refreshCount, 1);

// Second trigger while in flight is coalesced (ignored)
await poller.trigger();
assert.equal(refreshCount, 1);

// Finishing refresh schedules a fresh 60s timer from after completion
resolveRefresh();
await p1;
assert.equal(poller.isRefreshing(), false);
assert.equal(timers.size, 1);
const secondId = [...timers.keys()][0];
assert.notEqual(secondId, firstId);
assert.equal(timers.get(secondId).ms, 60000);

poller.stop();
assert.equal(timers.size, 0);
"""
    proc = subprocess.run(  # noqa: S603 - fixed node binary with inline test script
        [NODE, "--input-type=module", "-e", script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, f"node failed:\n{proc.stderr}\n{proc.stdout}"
