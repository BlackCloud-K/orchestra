"""``GET/PUT /console/prefs``: the console's preferences are kept by the kernel (T-078)."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.prefs import PREFS_FILE, PREFS_MAX_BYTES, PrefsStore, PrefsTooLargeError

from support import TOKEN

PORT = 51377
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def make_client(kernel: Kernel, *, auth: bool = True) -> httpx.AsyncClient:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH if auth else {})


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


async def test_nothing_saved_reads_as_not_existing(kernel: Kernel) -> None:
    async with make_client(kernel) as client:
        r = await client.get("/console/prefs")
    assert r.status_code == 200 and r.json() == {"exists": False, "values": {}}


async def test_values_are_merged_removed_and_written_to_one_file(
    kernel: Kernel, tmp_path: Path
) -> None:
    async with make_client(kernel) as client:
        first = await client.put(
            "/console/prefs", json={"values": {"theme": "dark", "acks.p": {"T-1": 3}}}
        )
        assert first.status_code == 200 and first.json()["exists"] is True
        second = await client.put(
            "/console/prefs", json={"values": {"layout": 300}, "remove": ["theme", "nope"]}
        )
        assert second.json()["values"] == {"acks.p": {"T-1": 3}, "layout": 300}
        read = await client.get("/console/prefs")
    assert read.json() == second.json()
    saved = json.loads((tmp_path / ".orchestra" / PREFS_FILE).read_text(encoding="utf-8"))
    assert saved == {"acks.p": {"T-1": 3}, "layout": 300}
    assert not list((tmp_path / ".orchestra").glob("*.tmp"))  # replaced, not left half-written


async def test_a_restart_on_another_port_reads_the_same_preferences(
    tmp_path: Path, clock: ManualClock
) -> None:
    async with Kernel.open(tmp_path, clock=clock) as one, make_client(one) as client:
        await client.put("/console/prefs", json={"values": {"acks.p": {"T-9": 1}}})
    async with Kernel.open(tmp_path, clock=clock) as two, make_client(two) as client:
        r = await client.get("/console/prefs")
    assert r.json() == {"exists": True, "values": {"acks.p": {"T-9": 1}}}


async def test_the_token_is_required(kernel: Kernel) -> None:
    async with make_client(kernel, auth=False) as client:
        assert (await client.get("/console/prefs")).status_code == 401
        assert (await client.put("/console/prefs", json={"values": {"a": 1}})).status_code == 401


async def test_an_oversized_update_is_refused_and_leaves_the_file_alone(
    kernel: Kernel, tmp_path: Path
) -> None:
    async with make_client(kernel) as client:
        await client.put("/console/prefs", json={"values": {"keep": 1}})
        big = {"values": {"blob": "x" * (PREFS_MAX_BYTES + 10)}}
        r = await client.put("/console/prefs", json=big)
        assert r.status_code == 413
        body = r.json()
        assert body["code"] == "too_large" and "limit" in body["reason"] and body["hint"]
        huge = await client.put("/console/prefs", json={"values": {"blob": "x" * 600_000}})
        assert huge.status_code == 413
        assert (await client.get("/console/prefs")).json()["values"] == {"keep": 1}


async def test_a_malformed_update_is_a_422_with_a_hint(kernel: Kernel) -> None:
    async with make_client(kernel) as client:
        r = await client.put("/console/prefs", json={"values": [1], "extra": True})
    assert r.status_code == 422 and r.json()["hint"]


def test_store_unreadable_file_reads_as_nothing_and_is_replaced(tmp_path: Path) -> None:
    store = PrefsStore(tmp_path)
    assert store.read() is None
    (tmp_path / ".orchestra").mkdir()
    store.path.write_text("{broken", encoding="utf-8")
    assert store.read() is None
    store.path.write_text("[1]", encoding="utf-8")
    assert store.read() is None
    assert store.update({"a": 1}) == {"a": 1}
    assert store.read() == {"a": 1}


def test_store_size_limit_is_checked_before_writing(tmp_path: Path) -> None:
    store = PrefsStore(tmp_path)
    store.update({"a": 1})
    with pytest.raises(PrefsTooLargeError) as caught:
        store.update({"b": "x" * PREFS_MAX_BYTES})
    assert "limit" in caught.value.reason and caught.value.hint
    assert store.read() == {"a": 1}
