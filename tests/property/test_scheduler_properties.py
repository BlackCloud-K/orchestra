from collections import Counter

import pytest
from hypothesis import given
from hypothesis import strategies as st

from effects_support import load_policy, runnable
from orchestra.kernel.config import LoadedConfigs
from orchestra.kernel.reducers.state import TaskRecord, TaskStatus
from orchestra.kernel.scheduler import WORKER_STATES, schedule
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConcurrencyConfig
from orchestra.schemas.events import EventType
from orchestra.schemas.payloads import TaskDispatched
from orchestra.schemas.spec import RoutingHint

from support import Run


@pytest.fixture(scope="module")
def policy(tmp_path_factory: pytest.TempPathFactory) -> LoadedConfigs:
    return load_policy(tmp_path_factory.mktemp("routing"))


@given(
    st.lists(
        st.tuples(st.sampled_from(list(Vendor)), st.sampled_from(sorted(WORKER_STATES))),
        max_size=10,
    ),
    st.lists(st.sampled_from(list(Vendor)), max_size=20),
    st.tuples(st.integers(0, 5), st.integers(0, 5), st.integers(0, 5), st.integers(1, 5)),
)
def test_dispatch_is_deterministic_and_never_overbooks(
    policy: LoadedConfigs,
    active: list[tuple[Vendor, TaskStatus]],
    ready: list[Vendor],
    caps: tuple[int, int, int, int],
) -> None:
    run = Run()
    run.mission()
    per_vendor = dict(zip(Vendor, (min(n, caps[3]) for n in caps[:3]), strict=True))
    config = policy.model_copy(
        update={
            "global_config": policy.global_config.model_copy(
                update={
                    "concurrency": ConcurrencyConfig(
                        claude=per_vendor[Vendor.CLAUDE],
                        codex=per_vendor[Vendor.CODEX],
                        agy=per_vendor[Vendor.AGY],
                        total=caps[3],
                    )
                }
            )
        }
    )
    records = [*active, *((vendor, TaskStatus.READY) for vendor in ready)]
    tasks = {
        task: TaskRecord(
            spec=runnable(task).model_copy(update={"routing": RoutingHint(pin_vendor=vendor)}),
            status=status,
            submitted_seq=index,
            vendor=vendor if status in WORKER_STATES else None,
        )
        for index, (vendor, status) in enumerate(records, start=1)
        if (task := f"T-{index:04}")
    }
    state = run.state.model_copy(update={"tasks": tasks})
    plan = schedule(state, config)
    reversed_state = state.model_copy(update={"tasks": dict(reversed(tasks.items()))})
    assert schedule(state, config) == schedule(reversed_state, config) == plan
    started = Counter(
        TaskDispatched.model_validate(draft.payload).vendor
        for draft in plan
        if draft.type is EventType.TASK_DISPATCHED
    )
    before = Counter(vendor for vendor, _ in active)
    assert sum(started.values()) <= max(0, caps[3] - len(active))
    assert all(started[vendor] <= max(0, per_vendor[vendor] - before[vendor]) for vendor in Vendor)
