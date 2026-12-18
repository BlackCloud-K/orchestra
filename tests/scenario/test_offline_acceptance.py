"""Offline acceptance scenarios against a real ``orchestra serve`` process (T-067).

Each test starts the kernel as a subprocess with a configuration directory and project under
``tmp_path``, and talks to it over real HTTP, the real ``orchestra mcp`` stdio proxy and the real
CLI. Workers are a fake ``claude`` on the sandbox ``PATH``; no real CLI is called.
"""

import json
import time
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import httpx

from orchestra.kernel.config import allowed_models, load_configs
from orchestra.kernel.reducers import initial_state, reduce
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.events import BrainActor, Event, EventType
from process_support import pid_alive
from service_support import (
    MISSION,
    Service,
    all_events,
    assert_dead,
    create_sandbox,
    fake_pids,
    install_fake_claude,
    limit_rule,
    mcp_sessions,
    of_type,
    prepare_mission,
    run_cli,
    running,
    task_body,
    turn,
    usage_rule,
    user_messages,
    wait_event,
    wait_task,
    worker_delivery,
)

from support import dump_yaml, poll_until, write_default_configs

PIN_CLAUDE = {"pin_vendor": "claude"}


def session_of(event: Event) -> str | None:
    """The harness session that caused ``event`` (``None`` for the user and the kernel)."""
    return event.actor.session if isinstance(event.actor, BrainActor) else None


def quiet(config: dict[str, Any]) -> None:
    """No chat brains (they would wake on events) and no delay before a vendor resumes."""
    config["chat"]["enabled"] = False
    config["quota"]["resume_delay_minutes"] = 0


async def test_acc05_usage_limit_pauses_the_vendor_and_resumes_it_by_itself(tmp_path: Path) -> None:
    """ACC-05 (QTA-10, EXE-09): a worker hits the usage limit; the vendor is paused, the task
    waits, nothing new goes to the vendor, and at the reset time it resumes by itself."""
    box = create_sandbox(tmp_path, quiet)
    async with running(box) as service, service.client() as client:
        await prepare_mission(client)
        reset = int(time.time()) + 8
        install_fake_claude(box, [usage_rule(), limit_rule(reset), turn(write=worker_delivery())])

        first = await client.post("/tasks", json=task_body("T-0001", routing=PIN_CLAUDE))
        assert first.status_code == 201, first.text
        paused = await wait_event(client, EventType.VENDOR_PAUSED)
        await wait_task(client, "T-0001", "paused_quota")
        assert paused.payload["vendor"] == "claude"
        assert datetime.fromisoformat(str(paused.payload["until"])).timestamp() == reset
        assert paused.payload["resume_at"] == paused.payload["until"]  # resume_delay_minutes: 0

        # While the vendor waits, a new work order is held back instead of being dispatched.
        second = await client.post("/tasks", json=task_body("T-0002", routing=PIN_CLAUDE))
        assert second.status_code == 201, second.text
        held = (await client.get("/tasks/T-0002")).json()["summary"]
        assert held["status"] not in {"dispatched", "running", "verified"}, held
        assert "paused" in str(second.json()["deferred_reason"]), second.json()

        resumed = await wait_event(client, EventType.VENDOR_RESUMED)
        await wait_task(client, "T-0001", "verified")
        await wait_task(client, "T-0002", "verified")
        events = await all_events(client)

        def seq(kind: EventType, task: str | None = None, nth: int = 0) -> int:
            return of_type(events, kind, task)[nth].seq

        assert len(of_type(events, EventType.VENDOR_PAUSED)) == 1
        assert len(of_type(events, EventType.VENDOR_RESUMED)) == 1
        interrupted = of_type(events, EventType.TASK_INTERRUPTED, "T-0001")[0]
        assert interrupted.payload["reason"] == "rate_limited"
        assert not of_type(events, EventType.TASK_FAILED)
        assert (
            seq(EventType.TASK_DISPATCHED, "T-0001")
            < interrupted.seq
            < paused.seq
            < resumed.seq
            < seq(EventType.TASK_READY, "T-0001")
            < seq(EventType.TASK_DISPATCHED, "T-0001", 1)
        )
        # T-0002 was dispatched only after the resume, and T-0001 was not re-dispatched earlier.
        assert len(of_type(events, EventType.TASK_DISPATCHED, "T-0001")) == 2
        assert seq(EventType.TASK_DISPATCHED, "T-0002") > resumed.seq
        assert resumed.ts.timestamp() >= reset - 1
        # The task worktrees live inside the sandbox, not in the real %LOCALAPPDATA%.
        assert list(box.worktrees.glob("*/T-0001")) and list(box.worktrees.glob("*/T-0002"))


async def test_acc09_a_crashed_kernel_leaves_no_workers_and_restarts_consistently(
    tmp_path: Path,
) -> None:
    """ACC-09 (EXE-06, NFR-05): kill the kernel while a worker runs; no worker process survives,
    and the restarted kernel replays the log into a consistent state."""
    box = create_sandbox(tmp_path, quiet)
    hold = tmp_path / "release"
    install_fake_claude(box, [usage_rule(), turn(write=worker_delivery(), hold=hold)])
    async with running(box) as first, first.client() as client:
        await prepare_mission(client)
        sent = await client.post("/tasks", json=task_body("T-0001", routing=PIN_CLAUDE))
        assert sent.status_code == 201, sent.text
        await wait_task(client, "T-0001", "running")
        await poll_until(lambda: user_messages(box) == 1)  # the fake worker has the turn
        workers = [pid for pid in fake_pids(box) if pid_alive(pid)]
        assert workers, "the fake worker should be running"
        before = len(await all_events(client))

        kernel_pid = first.crash()
        assert not pid_alive(kernel_pid)
        assert_dead(workers)  # the Job Object ended the worker with the kernel

    async with running(box) as second, second.client() as client:
        await wait_event(client, EventType.KERNEL_RECOVERED)
        await wait_task(client, "T-0001", "interrupted")
        events = await all_events(client)
        assert [e.seq for e in events] == list(range(1, len(events) + 1))  # no gap, no duplicate
        assert len(events) > before
        (interrupted,) = of_type(events, EventType.TASK_INTERRUPTED, "T-0001")
        assert interrupted.payload["reason"] == "kernel_restart"
        assert len(of_type(events, EventType.KERNEL_RECOVERED)) == 1
        assert len(of_type(events, EventType.TASK_DISPATCHED, "T-0001")) == 1  # not run twice
        # Replaying the whole log gives the state the running kernel reports.
        state = initial_state()
        for event in events:
            state = reduce(state, event)
        shown = (await client.get("/tasks/T-0001")).json()["summary"]["status"]
        assert state.tasks["T-0001"].status is TaskStatus.INTERRUPTED
        assert shown == state.tasks["T-0001"].status.value
        # Recovery started no second worker; and the recovered task can be carried on.
        # A worker is a fake CLI that was handed a user turn. The restarted kernel also starts
        # short-lived usage probes (no turn); judging by "another pid is alive" caught such a
        # probe still running when the machine was loaded, and could even match an unrelated
        # process that had been given the pid of an exited fake one.
        assert user_messages(box) == 1
        hold.write_text("go", encoding="utf-8")
        retried = await client.post("/tasks/T-0001:retry", json={"reason": "after the crash"})
        assert retried.status_code in {200, 201, 202}, retried.text
        await wait_task(client, "T-0001", "verified")


async def test_acc03_a_second_session_cannot_take_the_seat_or_dispatch(tmp_path: Path) -> None:
    """ACC-03 (SEAT): with the seat held, a second session (another identity) is refused when it
    claims it and when it dispatches; every refusal is a ``command.rejected`` with its reason."""
    box = create_sandbox(tmp_path, quiet)
    async with running(box, "--fake-drivers") as service, service.client() as client:
        await prepare_mission(client)
        with mcp_sessions(box, "sess-a", "sess-b") as (holder, other):
            nobody = other.call("task_dispatch", **task_body())
            assert nobody.is_error and "not_authorized" in nobody.text
            assert "nobody holds its seat" in nobody.text

            claimed = holder.call("seat_claim", mission_id=MISSION)
            assert not claimed.is_error and '"claimed": true' in claimed.text

            taken = other.call("seat_claim", mission_id=MISSION)
            assert taken.is_error and "(conflict)" in taken.text
            assert "held by claude-code session sess-a" in taken.text
            refused = other.call("task_dispatch", **task_body(routing=PIN_CLAUDE))
            assert refused.is_error and "(not_authorized)" in refused.text
            assert "the seat is held by" in refused.text and "Hint:" in refused.text

            accepted = holder.call("task_dispatch", **task_body(routing=PIN_CLAUDE))
            assert not accepted.is_error, accepted.text  # the holder still commands

        events = await all_events(client)
        rejected = of_type(events, EventType.COMMAND_REJECTED)
        assert [(e.payload["command"], e.payload["code"]) for e in rejected] == [
            ("tasks.submit", "not_authorized"),
            ("seat.claim", "conflict"),
            ("tasks.submit", "not_authorized"),
        ]
        assert {session_of(e) for e in rejected} == {"sess-b"}
        assert all(e.payload["reason"] and e.payload["hint"] for e in rejected)
        assert len(of_type(events, EventType.SEAT_CLAIMED)) == 1  # sess-b never took the seat
        (submitted,) = of_type(events, EventType.TASK_SUBMITTED)
        assert session_of(submitted) == "sess-a"


def refused_configs(tmp_path: Path) -> dict[str, tuple[Service, str]]:
    """Kernels that must not start: a configuration that sets a model off the whitelist, and the
    reason the loader gives. Each gets its own sandbox. (12-11: Astra in a configuration no
    longer keeps a kernel from starting, see ``admitted_configs``.)"""

    def above_ceiling(config: dict[str, Any]) -> None:
        config["vendors"]["codex"]["models"]["sol2"] = {"id": "gpt-6.3-sol", "tier": 4}

    def brain(config: dict[str, Any]) -> None:
        config["chat"]["claude"]["model"] = "nonesuch"

    cases = {
        "above-ceiling": (above_ceiling, "sol2"),
        "brain": (brain, "chat.claude.model"),
    }
    found: dict[str, tuple[Service, str]] = {}
    for name, (edit, reason) in cases.items():
        box = create_sandbox(tmp_path / name, edit)
        found[name] = (Service(box), reason)
    routing = create_sandbox(tmp_path / "routing")
    _config, routing_raw = write_default_configs(routing.config)
    routing_raw["roles"]["execute"]["fallback"] = ["codex/nonesuch"]
    dump_yaml(routing.config / "routing.yaml", routing_raw)
    found["routing"] = (Service(routing), "routing.yaml")
    return found


def admitting_astra(config: dict[str, Any]) -> None:
    """Astra (and a Gemini model other than Hydrogen) in the configuration: the kernel bans no
    model since 12-11."""
    config["vendors"]["codex"]["models"]["astra"] = {"id": "gpt-6.2-astra", "tier": 3}
    config["vendors"]["claude"]["models"]["astra2"] = {"id": "claude-astra-1", "tier": 1}
    config["vendors"]["agy"]["models"]["flash"] = {"id": "gemini-4-flash", "tier": 1}
    config["chat"]["enabled"] = False


async def refused_over_http(client: httpx.AsyncClient) -> None:
    """What the kernel refuses over HTTP (ACC-10): bare models, bad vendors, an unconfirmed pin
    of a cautious model, and a brain choice off the list."""
    # HTTP: no field carries a bare ``model``, and the vendor must be one of the three.
    forbidden: list[tuple[dict[str, Any], str]] = [
        ({"model": "gpt-6-astra"}, "body.model"),
        ({"routing": {"pin_vendor": "astra"}}, "body.routing.pin_vendor"),
        ({"routing": {"pin_vendor": "codex"}, "model": "astra"}, "body.model"),
        ({"routing": {"confirm_cautious": True}}, "cautious_reason"),
        ({"routing": {"cautious_reason": "yes"}}, "confirm_cautious"),
    ]
    for extra, reason in forbidden:
        refused = await client.post("/tasks", json=task_body(**extra))
        assert refused.status_code == 422, (extra, refused.text)
        assert refused.json()["code"] == "invalid_request" and reason in refused.text
        assert refused.json()["hint"]
    unknown_role = await client.post("/tasks", json=task_body(routing={"role": "astra"}))
    assert unknown_role.status_code == 201  # accepted as a work order ...
    assert unknown_role.json()["status"] == "ready" and unknown_role.json()["vendor"] is None
    assert "No primary route for role 'astra'" in unknown_role.json()["deferred_reason"]

    # A pin to a cautious model without the user's words is refused, and says what to do.
    for pin in (
        {"pin_vendor": "codex", "pin_model": "gpt-6.2-astra"},
        {"pin_model": "fable"},
        {"pin_model": "claude/fable"},
    ):
        denied = await client.post("/tasks", json=task_body(routing=pin))
        assert denied.status_code == 409, (pin, denied.text)
        assert denied.json()["code"] == "invalid_payload"
        reason = denied.json()["reason"]
        assert "cautious model" in reason and "routing.confirm_cautious" in reason
        assert "user's own words" in reason and denied.json()["hint"]
    unknown = await client.post("/tasks", json=task_body(routing={"pin_model": "mystery-1"}))
    assert unknown.status_code == 409 and "pin_vendor" in unknown.json()["reason"]

    # The brains' model choice is checked against the list the CLIs offer.
    for member, model in (("claude", "astra"), ("claude", "gpt-6-astra"), ("gemini", "astra")):
        chosen = await client.post(f"/brains/{member}", json={"model": model, "effort": "high"})
        assert chosen.status_code == 422, chosen.text
        assert f"model '{model}' is not offered" in chosen.json()["reason"]
    shown = {b["member"]: b["model"] for b in (await client.get("/brains")).json()["brains"]}
    assert shown == {"claude": "opus", "gemini": "hydrogen", "codex": "sol"}


USER_WORDS = "用户说：这个任务就用 Astra"  # noqa: RUF001 - what a user says
CONFIRMED = {
    "pin_vendor": "codex",
    "pin_model": "gpt-6.2-astra",
    "confirm_cautious": True,
    "cautious_reason": USER_WORDS,
}


async def test_acc10_nothing_picks_a_cautious_model_by_itself_and_a_pin_needs_the_users_words(
    tmp_path: Path,
) -> None:
    """ACC-10 (QTA-07, 12-11): no path *chooses* a cautious model (Astra, Fable): the router
    leaves it out. Pinning one without ``confirm_cautious`` and the user's words is refused with
    an explanation, with them it is dispatched and the words are recorded. Models off the
    whitelist and unknown vendors stay refused, and a configuration that holds Astra loads."""
    box = create_sandbox(tmp_path / "l")  # short: see create_sandbox
    configs = load_configs(box.config)
    allowed_ids = {
        configs.global_config.vendors[vendor].models[alias].id
        for vendor, vendor_config in configs.global_config.vendors.items()
        for alias in allowed_models(vendor_config)
    }
    cautious = configs.global_config.cautious_models
    assert cautious == ("astra", "fable")
    chosen_by_router = {
        model_id for model_id in allowed_ids if not any(c in model_id.lower() for c in cautious)
    }
    assert chosen_by_router and "fable" in allowed_ids  # Fable is listed, the router skips it

    async with running(box, "--fake-drivers") as service, service.client() as client:
        await prepare_mission(client)

        await refused_over_http(client)

        # MCP: the dispatch tool takes no bare model; a cautious pin needs the words.
        with mcp_sessions(box, "sess-a") as (commander,):
            assert not commander.call("seat_claim", mission_id=MISSION).is_error
            for arguments in (
                task_body(model="gpt-6-astra"),
                task_body(routing={"pin_vendor": "astra"}),
            ):
                result = commander.call("task_dispatch", **arguments)
                assert result.is_error and "Invalid arguments for 'task_dispatch'" in result.text
            pinned = commander.call(
                "task_dispatch", **task_body(routing={"pin_vendor": "codex", "pin_model": "astra"})
            )
            assert pinned.is_error and "cautious model" in pinned.text
        # CLI: the same refusal from ``orchestra task dispatch``.
        spec = box.base / "spec.json"
        spec.write_text(json.dumps(task_body(model="astra")), encoding="utf-8")
        cli = run_cli(box, "task", "dispatch", str(spec), "--config-dir", str(box.config))
        assert cli.returncode != 0 and "extra_forbidden" in cli.stdout + cli.stderr

        # Work the router places goes to models that are not cautious; a confirmed pin goes to
        # the model asked for, and the user's words are in the work order.
        routed: list[dict[str, Any]] = [
            {"pin_vendor": "codex", "min_tier": "high"},
            {"pin_vendor": "codex", "max_tier": "low"},
            {"pin_vendor": "claude", "min_tier": "high"},
            {"pin_vendor": "agy"},
        ]
        for routing in routed:
            sent = await client.post("/tasks", json=task_body(routing=routing))
            assert sent.status_code == 201, sent.text
        confirmed = await client.post("/tasks", json=task_body(routing=CONFIRMED))
        assert confirmed.status_code == 201, confirmed.text
        for task in ("T-0002", "T-0003", "T-0004", "T-0005", "T-0006"):
            await wait_task(client, task, "verified")
        summary: dict[str, Any] = (await client.get("/tasks/T-0006")).json()
        events = await all_events(client)

    dispatched = {str(e.payload["task"]): e for e in of_type(events, EventType.TASK_DISPATCHED)}
    assert set(dispatched) == {"T-0002", "T-0003", "T-0004", "T-0005", "T-0006"}
    automatic = [dispatched[t] for t in ("T-0002", "T-0003", "T-0004", "T-0005")]
    assert {str(e.payload["model"]) for e in automatic} <= chosen_by_router
    assert not any("astra" in json.dumps(e.payload).lower() for e in automatic)
    assert not any("fable" in json.dumps(e.payload).lower() for e in automatic)
    pinned_event = dispatched["T-0006"]
    assert pinned_event.payload["model"] == "gpt-6.2-astra"
    assert USER_WORDS in str(pinned_event.payload["reason"])
    specs = [
        cast("dict[str, Any]", e.payload["spec"]) for e in of_type(events, EventType.TASK_SUBMITTED)
    ]
    assert len(specs) == 6  # none of the refused ones
    recorded = cast("dict[str, Any]", next(s for s in specs if s["id"] == "T-0006")["routing"])
    assert recorded["confirm_cautious"] is True
    assert recorded["cautious_reason"] == USER_WORDS
    assert summary["spec"]["routing"]["cautious_reason"] == USER_WORDS

    await check_settings(tmp_path)


async def check_settings(tmp_path: Path) -> None:
    # Settings: a configuration with a model off the whitelist does not load ...
    refused_starts = refused_configs(tmp_path)
    for service, _reason in refused_starts.values():
        service.spawn()
    for name, (service, reason) in refused_starts.items():
        assert await service.wait_exit() == 1, f"{name} started:\n{service.log_text}"
        assert reason in service.log_text, (name, service.log_text)
        assert not service.box.project.joinpath(".orchestra").exists(), name  # no kernel ran

    # ... but one that holds Astra does (12-11), and lists it as a cautious model.
    astra_box = create_sandbox(tmp_path / "a", admitting_astra)
    async with running(astra_box, "--fake-drivers") as service, service.client() as client:
        catalog = (await client.get("/project/models")).json()
    models = {(v["vendor"], m["alias"]): m for v in catalog["vendors"] for m in v["models"]}
    assert models[("codex", "astra")]["cautious"] is True
    assert models[("claude", "astra2")]["cautious"] is True
    assert models[("claude", "fable")]["cautious"] is True
    assert models[("claude", "opus")]["cautious"] is False
    assert ("agy", "flash") in models
