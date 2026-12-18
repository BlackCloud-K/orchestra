"""T-136 (W6): Console V2 assembled into the personal service: a scripted member answers a real
turn through every part, the restart record comes before anything is served, stopping ends
streams, approvals, sessions and drivers, and the switch off changes nothing."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import pytest

from console_support import AT, ConsoleRun
from orchestra.drivers.base import SessionSpec
from orchestra.drivers.claude import ClaudeDriver, KernelMcpServer
from orchestra.drivers.fake import FakeDriver
from orchestra.kernel.clock import Clock, ManualClock
from orchestra.kernel.config import LoadedConfigs, load_configs, personal_state_dir
from orchestra.kernel.console.approvals import ConsoleApprovalBroker
from orchestra.kernel.console.ports import (
    ApprovalBroker,
    MemberDriverFactory,
    MemberLaunch,
    MemberSession,
)
from orchestra.kernel.console.store import ConsoleStore, console_store
from orchestra.kernel.core import Kernel
from orchestra.kernel.effects.personal import (
    NO_DRIVERS_REASON,
    MemberDrivers,
    console_assembly,
    console_chats_root,
    default_broker,
    fake_member_factories,
    member_mcp_server,
    personal_effects,
    real_member_factories,
)
from orchestra.kernel.reducers.console import delegations, parent_for
from orchestra.schemas.common import Vendor
from orchestra.schemas.config import ConsoleConfig
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalOutcome,
    ApprovalPrompt,
    ApprovalRef,
    AskParent,
    ConversationBody,
    MemberBody,
    MessageBody,
    RoundMode,
    TurnEndReason,
    TurnId,
    TurnOutcome,
)
from orchestra.schemas.events import EventDraft, UserActor
from orchestra.schemas.payloads import AcceptedAsk, AskAccepted
from orchestra.schemas.personal import AskSource, ModelReport

from support import dump_yaml, poll_until, write_default_configs

ON = ConsoleConfig(enabled=True)


@pytest.fixture
async def kernel(tmp_path: Path) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path / "state", clock=ManualClock(AT)) as k:
        yield k


def _launch(tmp_path: Path, vendor: Vendor, member: str = "C-0001.m1") -> MemberLaunch:
    async def refuse(prompt: ApprovalPrompt) -> str:
        return prompt.refusal

    return MemberLaunch(
        vendor=vendor, member=member, cwd=tmp_path, model=None, effort=None, approval=refuse
    )


class ClosingDriver(FakeDriver):
    """A scripted driver that records its ``aclose`` (optionally failing it)."""

    def __init__(self, log: list[str], name: str, *, fail: bool = False) -> None:
        super().__init__(())
        self._log = log
        self._name = name
        self._fail = fail

    async def aclose(self) -> None:
        self._log.append(f"driver:{self._name}")
        if self._fail:
            raise RuntimeError("closing failed")


class ShutdownBroker:
    """An approval broker that records ``shutdown`` and fails it, like a broken one would."""

    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def ask(self, binding: ApprovalBinding, prompt: ApprovalPrompt) -> str:
        del binding
        return prompt.refusal

    async def resolve(self, approval: ApprovalRef, option_id: str) -> ApprovalOutcome:
        raise KeyError(f"{approval}:{option_id}")

    async def cancel_turn(self, turn: TurnId) -> None:
        del turn

    async def shutdown(self) -> None:
        self._log.append("broker")
        raise RuntimeError("broker shutdown failed")


# ---------------------------------------------------------------------------- member drivers


def test_a_vendor_without_an_adapter_is_refused_with_its_reason(tmp_path: Path) -> None:
    drivers = MemberDrivers({}, {Vendor.CLAUDE: NO_DRIVERS_REASON})
    with pytest.raises(RuntimeError, match="--no-drivers"):
        drivers(_launch(tmp_path, Vendor.CLAUDE))
    with pytest.raises(RuntimeError, match="no direct member adapter for agy"):
        drivers(_launch(tmp_path, Vendor.AGY))
    assert drivers.created == []


async def test_every_handed_out_driver_is_closed_once_even_after_a_failure(
    tmp_path: Path,
) -> None:
    log: list[str] = []
    first = ClosingDriver(log, "first", fail=True)
    second = ClosingDriver(log, "second")
    picks = iter([first, first, second])

    def factory(launch: MemberLaunch) -> MemberSession:
        return MemberSession(
            driver=next(picks), spec=SessionSpec(task=launch.member, worktree=launch.cwd, model="")
        )

    drivers = MemberDrivers({Vendor.CODEX: factory}, {})
    for _ in range(3):
        drivers(_launch(tmp_path, Vendor.CODEX))
    assert drivers.created == [first, second]
    await drivers.aclose()
    assert log == ["driver:first", "driver:second"]
    assert drivers.created == []


def test_fake_members_share_one_driver_per_vendor(tmp_path: Path) -> None:
    factories = fake_member_factories()
    a = factories[Vendor.CODEX](_launch(tmp_path, Vendor.CODEX, "C-0001.m1"))
    b = factories[Vendor.CODEX](_launch(tmp_path, Vendor.CODEX, "C-0001.m2"))
    c = factories[Vendor.AGY](_launch(tmp_path, Vendor.AGY, "C-0001.m3"))
    assert a.driver is b.driver
    assert a.driver is not c.driver
    assert (a.spec.task, b.spec.task) == ("C-0001.m1", "C-0001.m2")


def _real_factories(tmp_path: Path) -> dict[Vendor, MemberDriverFactory]:
    return real_member_factories(
        ManualClock(AT),
        {Vendor.CODEX: None, Vendor.CLAUDE: None, Vendor.AGY: None},
        job=None,
        runtime_dir=tmp_path / "members" / "claude",
        config_dir=tmp_path / "cfg",
        state_dir=tmp_path / "cfg" / "personal",
        orchestra_command="C:/inst/Scripts/orchestra.exe",
    )


def test_real_factories_cover_every_vendor_without_starting_anything(tmp_path: Path) -> None:
    assert set(_real_factories(tmp_path)) == set(Vendor)


def _entry_of(session: MemberSession) -> tuple[str, str, tuple[str, ...]]:
    """``(name, command, args)`` of the one ``orchestra`` entry a built member driver holds."""
    driver: Any = session.driver
    held = driver._lean.kernel_mcp if isinstance(driver, ClaudeDriver) else driver._kernel_mcp  # pyright: ignore - test reads the driver's private MCP entry
    server = cast("KernelMcpServer | None", held)
    assert server is not None
    return server.name, server.command, tuple(server.args)


@pytest.mark.parametrize("vendor", list(Vendor))
def test_every_member_gets_this_services_own_orchestra_entry(
    tmp_path: Path, vendor: Vendor
) -> None:
    """T-157: one ``orchestra`` entry, this installation's program, the personal proxy with the
    member's own vendor as harness and this service's directories (never the engineering
    entry, no ``--entry``, no dependence on the user's global registration)."""
    factories = _real_factories(tmp_path)
    session = factories[vendor](_launch(tmp_path, vendor))
    name, command, args = _entry_of(session)
    assert name == "orchestra"
    assert command == "C:/inst/Scripts/orchestra.exe"
    assert args == (
        "mcp",
        "--personal",
        "--harness",
        vendor.value,
        "--config-dir",
        str(tmp_path / "cfg"),
        "--state-dir",
        str(tmp_path / "cfg" / "personal"),
    )
    assert "--entry" not in args
    assert "ORCHESTRA_DELEGATED" not in session.spec.env


def test_the_entry_resolves_to_the_running_installation() -> None:
    from orchestra.kernel.effects.personal import own_orchestra_command  # noqa: PLC0415

    command = own_orchestra_command()
    assert Path(command).stem.lower() == "orchestra"


@pytest.mark.parametrize("vendor", list(Vendor))
def test_the_entrys_harness_binds_the_members_ask_to_the_member(vendor: Vendor) -> None:
    """From the launch arguments to the attribution: the ``ask`` a member's proxy sends carries
    the entry's ``--harness`` and the member's session id; ``parent_for`` binds it, and the
    request shows among the conversation's delegations."""
    server = member_mcp_server(vendor, "orchestra", Path("c"), Path("s"))
    harness = Vendor(server.args[server.args.index("--harness") + 1])
    run = ConsoleRun()
    conversation = run.conversation()
    member = run.member(conversation, vendor)
    run.post(conversation, [member])
    run.bind(member, "native-1")
    turn = run.dispatch(member, 1)
    run.start(turn)
    source = AskSource(entry="mcp", vendor=harness, session="native-1")
    parent = parent_for(run.state, source)
    assert parent == AskParent(member=member, turn=turn)
    run.do(
        AskAccepted(
            request_key="k-1",
            source=source,
            input_hash="a" * 64,
            items=(AcceptedAsk(id="Q-1", target=Vendor.CODEX, model=ModelReport(requested="m")),),
            at=AT,
            parent=parent,
        ),
        UserActor(entry="mcp"),
    )
    assert [r.id for r in delegations(run.state, conversation)] == ["Q-1"]


# ---------------------------------------------------------------------------- assembly


async def test_fake_assembly_answers_a_real_turn_and_stops_cleanly(
    kernel: Kernel, tmp_path: Path
) -> None:
    drivers = MemberDrivers(fake_member_factories(), {})
    async with console_assembly(
        kernel,
        ON,
        clock=kernel.clock,
        state_dir=tmp_path / "state",
        chats_root=tmp_path / "chats",
        drivers=drivers,
    ) as service:
        commands = service.parts.commands
        conversation = await commands.create_conversation(ConversationBody(title="试一下"))
        member = await commands.add_member(conversation.id, MemberBody(vendor=Vendor.CODEX))
        await commands.post(
            conversation.id,
            MessageBody(
                client_key="k-1", text="你好", recipients=(member.id,), mode=RoundMode.SINGLE
            ),
        )

        def answered() -> bool:
            turns = kernel.state.console.turns.values()
            return any(t.outcome is TurnOutcome.COMPLETED for t in turns)

        await poll_until(answered)
        view = service.parts.queries.conversation(conversation.id)
        texts = [m.text for m in view.messages]
        assert f"fake answer from {member.id}" in texts
        assert (tmp_path / "chats" / conversation.id).is_dir()
        assert len(drivers.created) == 1
        assert kernel.state.console.members[member.id].live
    assert service.streams.closed
    assert not kernel.state.console.members[member.id].live
    assert drivers.created == []


async def test_restart_record_is_written_before_serving(kernel: Kernel, tmp_path: Path) -> None:
    run = ConsoleRun()
    c = run.conversation()
    m = run.member(c, Vendor.CODEX)
    run.post(c, [m])
    run.bind(m)
    turn = run.dispatch(m, 1)
    run.start(turn)
    approval = run.open_approval(turn)
    for event in run.run.events:
        await kernel.emit(EventDraft(type=event.type, actor=event.actor, payload=event.payload))

    def never(launch: MemberLaunch) -> MemberSession:
        raise AssertionError(f"no driver may start on recovery: {launch.member}")

    async with console_assembly(
        kernel,
        ON,
        clock=kernel.clock,
        state_dir=tmp_path / "state",
        chats_root=tmp_path / "chats",
        drivers=MemberDrivers({Vendor.CODEX: never}, {}),
    ) as service:
        state = service.state()
        assert state.console.turns[turn].outcome is TurnOutcome.INTERRUPTED
        assert state.console.turns[turn].reason_code is TurnEndReason.RESTART
        assert state.console.approvals[approval].outcome is ApprovalOutcome.CANCELLED


async def test_stop_runs_every_step_even_when_one_fails(kernel: Kernel, tmp_path: Path) -> None:
    log: list[str] = []
    driver = ClosingDriver(log, "member")

    def factory(launch: MemberLaunch) -> MemberSession:
        return MemberSession(
            driver=driver, spec=SessionSpec(task=launch.member, worktree=launch.cwd, model="")
        )

    def broken(
        sink: Kernel, bodies: ConsoleStore, clock: Clock, lock: asyncio.Lock, minutes: int
    ) -> ApprovalBroker:
        del sink, bodies, clock, lock, minutes
        return ShutdownBroker(log)

    drivers = MemberDrivers({Vendor.CODEX: factory}, {})
    async with console_assembly(
        kernel,
        ON,
        clock=kernel.clock,
        state_dir=tmp_path / "state",
        chats_root=tmp_path / "chats",
        drivers=drivers,
        broker_factory=broken,
    ) as service:
        drivers(_launch(tmp_path, Vendor.CODEX))
        frames = service.streams.frames("C-0001", service.state)
        await anext(frames)
    assert log == ["broker", "driver:member"]
    assert service.streams.closed
    assert [chunk async for chunk in frames] == []


def test_default_broker_is_the_w7_broker(kernel: Kernel, tmp_path: Path) -> None:
    broker = default_broker(kernel, console_store(tmp_path), kernel.clock, asyncio.Lock(), 5)
    assert isinstance(broker, ConsoleApprovalBroker)


# ---------------------------------------------------------------------------- personal effects


def _configs(tmp_path: Path, *, enabled: bool) -> LoadedConfigs:
    write_default_configs(tmp_path / "cfg")
    loaded = load_configs(tmp_path / "cfg")
    glob = loaded.global_config.model_copy(update={"console": ConsoleConfig(enabled=enabled)})
    return loaded.model_copy(update={"global_config": glob})


def test_the_console_is_on_by_default_and_an_explicit_off_stays_off(tmp_path: Path) -> None:
    """T-184: a new install gets the Console; a user's own ``enabled: false`` is respected."""
    assert ConsoleConfig().enabled is True
    cfg = tmp_path / "cfg"
    raw, _ = write_default_configs(cfg)
    assert load_configs(cfg).global_config.console.enabled is True
    raw.pop("console", None)
    dump_yaml(cfg / "config.yaml", raw)
    assert load_configs(cfg).global_config.console.enabled is True
    raw["console"] = {"enabled": False}
    dump_yaml(cfg / "config.yaml", raw)
    assert load_configs(cfg).global_config.console.enabled is False


def test_instances_get_their_own_chats_folder_and_the_daily_one_keeps_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setattr("sys.platform", "win32")
    daily_cfg = local / "Orchestra"
    daily = console_chats_root(daily_cfg, personal_state_dir(daily_cfg))
    assert daily == local / "Orchestra" / "chats"
    preview = console_chats_root(daily_cfg, tmp_path / "preview" / "state")
    other = console_chats_root(daily_cfg, tmp_path / "other" / "state")
    assert len({daily, preview, other}) == 3
    assert preview.parent == daily.parent and preview.name.startswith("chats-")
    state = tmp_path / "preview" / "state"
    assert state not in preview.parents and preview not in state.parents
    # Same state directory, same folder (a restart keeps its conversations' files).
    assert console_chats_root(daily_cfg, state) == preview
    # Another config directory with its own default state directory is not the daily service.
    own_cfg = tmp_path / "cfg2"
    assert console_chats_root(own_cfg, personal_state_dir(own_cfg)) != daily


async def test_switched_off_the_personal_service_builds_no_console(
    kernel: Kernel, tmp_path: Path
) -> None:
    configs = _configs(tmp_path, enabled=False)
    async with personal_effects(
        kernel, tmp_path / "cfg", configs, clock=kernel.clock, fake_drivers=True
    ) as services:
        assert services.console is None
    assert not (tmp_path / "state" / "console").exists()


async def test_switched_on_fake_drivers_assemble_the_console(
    kernel: Kernel, tmp_path: Path
) -> None:
    configs = _configs(tmp_path, enabled=True)
    async with personal_effects(
        kernel,
        tmp_path / "cfg",
        configs,
        clock=kernel.clock,
        fake_drivers=True,
        chats_root=tmp_path / "chats",
    ) as services:
        console = services.console
        assert console is not None
        created = await console.parts.commands.create_conversation(ConversationBody())
        assert created.id in kernel.state.console.conversations
    assert console.streams.closed


async def test_without_drivers_every_member_reads_unavailable(
    kernel: Kernel, tmp_path: Path
) -> None:
    configs = _configs(tmp_path, enabled=True)
    async with personal_effects(
        kernel,
        tmp_path / "cfg",
        configs,
        clock=kernel.clock,
        fake_drivers=False,
        chats_root=tmp_path / "chats",
    ) as services:
        console = services.console
        assert console is not None
        conversation = await console.parts.commands.create_conversation(ConversationBody())
        member = await console.parts.commands.add_member(
            conversation.id, MemberBody(vendor=Vendor.CLAUDE)
        )
        assert member.reason == NO_DRIVERS_REASON
