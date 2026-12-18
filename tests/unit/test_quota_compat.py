"""Older files keep working after WP2.5: config without ``quota``, snapshots, event logs."""

import json
from datetime import timedelta
from pathlib import Path

import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import ConfigError, load_configs
from orchestra.kernel.reducers import STATE_VERSION, KernelState, initial_state, reduce, replay
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.kernel.store import (
    SNAPSHOT_FORMAT,
    EventStore,
    read_snapshot,
    restore,
    write_snapshot,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import QuotaConfig
from orchestra.schemas.payloads import TaskCostAttributed

from support import KERNEL, Run, as_draft, dump_yaml, sample_run, task_spec, write_default_configs


def test_a_config_without_a_quota_section_loads_with_the_defaults(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    assert "quota" in global_data  # the shipped default documents the section
    del global_data["quota"]
    dump_yaml(tmp_path / "config.yaml", global_data)
    loaded = load_configs(tmp_path)
    assert loaded.global_config.quota == QuotaConfig()
    quota = loaded.global_config.quota
    assert (quota.pause_at_used_pct, quota.resume_delay_minutes) == (95, 10)
    assert quota.read_interval_minutes == 10 and quota.cached_token_weight == 0.1


def test_the_shipped_default_quota_section_equals_the_code_defaults(tmp_path: Path) -> None:
    write_default_configs(tmp_path)
    assert load_configs(tmp_path).global_config.quota == QuotaConfig()


def test_quota_values_are_validated_with_a_pointer_to_the_field(tmp_path: Path) -> None:
    global_data, _ = write_default_configs(tmp_path)
    global_data["quota"] = {"pause_at_used_pct": 150, "resume_delay_minutes": 5}
    dump_yaml(tmp_path / "config.yaml", global_data)
    with pytest.raises(ConfigError) as caught:
        load_configs(tmp_path)
    assert "quota.pause_at_used_pct" in str(caught.value)
    global_data["quota"] = {"pause_at_used_pct": 90, "typo": 1}
    dump_yaml(tmp_path / "config.yaml", global_data)
    with pytest.raises(ConfigError, match=r"quota.typo"):
        load_configs(tmp_path)


def test_a_snapshot_written_before_vendors_existed_still_loads(tmp_path: Path) -> None:
    state = sample_run().state
    path = tmp_path / ".orchestra" / "snapshot.json"
    write_snapshot(path, seq=state.seq, state=state, state_version=STATE_VERSION)
    data = json.loads(path.read_text(encoding="utf-8"))
    del data["state"]["vendors"]  # what the previous release wrote
    path.write_text(json.dumps(data), encoding="utf-8", newline="\n")
    assert data["format"] == SNAPSHOT_FORMAT
    found = read_snapshot(path, KernelState, state_version=STATE_VERSION)
    assert found is not None  # still usable as a snapshot: the state version did not change
    loaded, seq = found
    assert seq == state.seq and loaded == state and loaded.vendors == {}


async def test_an_old_log_replays_and_restores_with_empty_vendor_state(
    tmp_path: Path, clock: ManualClock
) -> None:
    run = sample_run()
    # An older kernel could already book costs: a payload without the new ``at`` field.
    run.do(
        TaskCostAttributed(task="T-0001", vendor=Vendor.CODEX, input_tokens=10, output_tokens=2),
        actor=KERNEL,
    )
    assert replay(run.events).vendors[Vendor.CODEX].folded.input_tokens == 10
    assert replay(sample_run().events).vendors == {}

    log = tmp_path / "log" / "events.jsonl"
    store = EventStore.open(log, clock=clock)
    try:
        for event in run.events:
            await store.append(as_draft(event))
        restored = restore(
            store,
            tmp_path / "log" / "snapshot.json",
            model=KernelState,
            state_version=STATE_VERSION,
            initial=initial_state(),
            reduce=reduce,
        )
    finally:
        await store.close()
    assert restored.state == run.state and not restored.from_snapshot
    assert restored.state.tasks["T-0001"].status is TaskStatus.VERIFIED


def test_vendor_state_survives_a_snapshot_round_trip(tmp_path: Path) -> None:
    run = Run()
    run.mission()
    run.submit(task_spec("T-0001"))
    run.drive("T-0001", TaskStatus.RUNNING)
    at = run.events[-1].ts
    run.do(
        TaskCostAttributed(
            task="T-0001", vendor=Vendor.CODEX, input_tokens=10, output_tokens=2, at=at
        ),
        actor=KERNEL,
    )
    run.do(
        TaskCostAttributed(
            task="T-0001",
            vendor=Vendor.CODEX,
            input_tokens=1,
            output_tokens=2,
            at=at + timedelta(hours=1),
        ),
        actor=KERNEL,
    )
    path = tmp_path / "snapshot.json"
    write_snapshot(path, seq=run.state.seq, state=run.state, state_version=STATE_VERSION)
    found = read_snapshot(path, KernelState, state_version=STATE_VERSION)
    assert found == (run.state, run.state.seq)
