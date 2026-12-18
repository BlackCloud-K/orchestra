"""T-165: a console member that names no model runs the vendor default the user set in Orchestra
(``ask-defaults.json``), read at every launch; unset or unreadable leaves the CLI's own default."""

import asyncio
from collections.abc import Callable
from pathlib import Path

import pytest

from console_support import AT, ConsoleRun
from orchestra.drivers.base import SessionSpec
from orchestra.drivers.fake import FakeDriver, Reply
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.config import load_configs, save_ask_defaults
from orchestra.kernel.console.commands import ConsoleCommandService
from orchestra.kernel.console.ports import MemberLaunch, MemberSession
from orchestra.kernel.console.sessions import ConsoleSessionHost
from orchestra.kernel.console.store import FileConsoleStore
from orchestra.kernel.console.views import ConsoleViews
from orchestra.kernel.effects.personal import member_default_effort, member_default_model
from orchestra.kernel.model_directory import ModelDirectory
from orchestra.kernel.reducers.state import KernelState
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import ConversationBody, MemberBody, MessageBody, RoundMode
from orchestra.schemas.events import Event, EventDraft
from orchestra.schemas.personal import AskDefaults, DefaultModelChoice

from support import write_default_configs


class RunSink:
    def __init__(self) -> None:
        self.console = ConsoleRun()

    @property
    def state(self) -> KernelState:
        return self.console.state

    async def emit(self, draft: EventDraft) -> Event:
        self.console.run.do_draft(draft)
        return self.console.run.events[-1]


async def launched_models(
    tmp_path: Path, body: MemberBody, default: Callable[[Vendor], str | None] | None
) -> list[str | None]:
    return [launch.model for launch in await launches_of(tmp_path, body, default)]


async def launches_of(
    tmp_path: Path,
    body: MemberBody,
    default: Callable[[Vendor], str | None] | None,
    default_effort: Callable[[Vendor, str | None], str | None] | None = None,
) -> list[MemberLaunch]:
    sink = RunSink()
    store = FileConsoleStore(tmp_path / "state")
    clock = ManualClock(AT)
    driver = FakeDriver([Reply("ok")], vendor=body.vendor)
    launches: list[MemberLaunch] = []

    def factory(launch: MemberLaunch) -> MemberSession:
        launches.append(launch)
        driver.attach_approval(launch.member, launch.approval)
        spec = SessionSpec(task=launch.member, worktree=launch.cwd, model=launch.model or "")
        return MemberSession(driver=driver, spec=spec)

    lock = asyncio.Lock()
    host = ConsoleSessionHost(
        sink,
        store,
        clock,
        driver_factory=factory,
        chats_root=tmp_path / "chats",
        write_lock=lock,
        default_model=default,
        default_effort=default_effort,
    )
    cmds = ConsoleCommandService(
        sink,
        store,
        clock,
        views=ConsoleViews(sink, store, clock),
        chats_root=tmp_path / "chats",
        host=host,
        write_lock=lock,
    )
    conv = await cmds.create_conversation(ConversationBody())
    member = await cmds.add_member(conv.id, body)
    await cmds.post(
        conv.id,
        MessageBody(client_key="k1", text="hi", recipients=(member.id,), mode=RoundMode.SINGLE),
    )
    await cmds.settle()
    await host.settle()
    await cmds.aclose()
    await host.close()
    return launches


def defaults_file(state: Path, vendor: Vendor, model: str) -> None:
    choice = DefaultModelChoice(model=model, set_at=AT)
    save_ask_defaults(state, AskDefaults(default_models={vendor: choice}))


async def test_a_member_without_a_model_runs_the_orchestra_default(tmp_path: Path) -> None:
    models = await launched_models(
        tmp_path, MemberBody(vendor=Vendor.CODEX), lambda v: f"{v.value}-default"
    )
    assert models == ["codex-default"]


async def test_a_members_own_model_wins(tmp_path: Path) -> None:
    models = await launched_models(
        tmp_path, MemberBody(vendor=Vendor.CODEX, model="mine"), lambda v: "other"
    )
    assert models == ["mine"]


async def test_an_unreadable_default_leaves_the_clis_own(tmp_path: Path) -> None:
    def broken(vendor: Vendor) -> str | None:
        raise ValueError("bad file")

    models = await launched_models(tmp_path, MemberBody(vendor=Vendor.CODEX), broken)
    assert models == [None]


def test_member_default_model_reads_ask_defaults(tmp_path: Path) -> None:
    assert member_default_model(tmp_path, Vendor.CLAUDE) is None
    defaults_file(tmp_path, Vendor.CLAUDE, "claude-x")
    assert member_default_model(tmp_path, Vendor.CLAUDE) == "claude-x"
    assert member_default_model(tmp_path, Vendor.AGY) is None


# ---------------------------------------------------------------------------- T-174


def directory_of(tmp_path: Path) -> ModelDirectory:
    cfg = tmp_path / "cfg"
    write_default_configs(cfg)
    return ModelDirectory(load_configs(cfg).global_config)


@pytest.mark.parametrize(
    ("vendor", "key", "model_id"),
    [
        (Vendor.CODEX, "luna", "gpt-6-luna"),
        (Vendor.CLAUDE, "haiku", "claude-haiku-5-5"),
        (Vendor.AGY, "hydrogen", "gemini-4-hydrogen"),
    ],
)
def test_a_default_key_becomes_the_directorys_model_id(
    tmp_path: Path, vendor: Vendor, key: str, model_id: str
) -> None:
    state = tmp_path / "state"
    defaults_file(state, vendor, key)
    assert member_default_model(state, vendor, directory_of(tmp_path)) == model_id


@pytest.mark.parametrize("vendor", [Vendor.CODEX, Vendor.CLAUDE, Vendor.AGY])
def test_an_unknown_default_key_runs_the_clis_own_and_warns(
    tmp_path: Path, vendor: Vendor, caplog: pytest.LogCaptureFixture
) -> None:
    state = tmp_path / "state"
    defaults_file(state, vendor, "long-gone")
    with caplog.at_level("WARNING"):
        assert member_default_model(state, vendor, directory_of(tmp_path)) is None
    assert "long-gone" in caplog.text and "models set-default" in caplog.text


async def test_a_member_launches_with_the_id_of_the_default_key(tmp_path: Path) -> None:
    state = tmp_path / "state"
    defaults_file(state, Vendor.CODEX, "luna")
    directory = directory_of(tmp_path)
    launches = await launches_of(
        tmp_path,
        MemberBody(vendor=Vendor.CODEX),
        lambda v: member_default_model(state, v, directory),
    )
    assert [launch.model for launch in launches] == ["gpt-6-luna"]


def effort_file(state: Path, vendor: Vendor, model: str, effort: str | None) -> None:
    choice = DefaultModelChoice(model=model, effort=effort, set_at=AT)
    save_ask_defaults(state, AskDefaults(default_models={vendor: choice}))


def test_the_default_effort_is_used_only_where_the_model_supports_it(tmp_path: Path) -> None:
    state = tmp_path / "state"
    directory = directory_of(tmp_path)
    effort_file(state, Vendor.CODEX, "luna", "low")
    assert member_default_effort(state, Vendor.CODEX, "gpt-6-luna", directory) == "low"
    assert member_default_effort(state, Vendor.CODEX, "luna", directory) == "low"
    effort_file(state, Vendor.CODEX, "luna", "ultra")  # not one the model lists
    assert member_default_effort(state, Vendor.CODEX, "gpt-6-luna", directory) is None
    effort_file(state, Vendor.CODEX, "luna", None)
    assert member_default_effort(state, Vendor.CODEX, "gpt-6-luna", directory) is None
    effort_file(state, Vendor.CODEX, "luna", "low")
    assert member_default_effort(state, Vendor.CODEX, None, directory) is None
    assert member_default_effort(state, Vendor.CODEX, "gpt-unknown", directory) is None
    assert member_default_effort(state, Vendor.CLAUDE, "claude-haiku-5-5", directory) is None


async def test_a_member_without_an_effort_runs_the_default_effort(tmp_path: Path) -> None:
    seen: list[tuple[Vendor, str | None]] = []

    def default_effort(vendor: Vendor, model: str | None) -> str | None:
        seen.append((vendor, model))
        return "low"

    plain = await launches_of(
        tmp_path / "a", MemberBody(vendor=Vendor.CODEX), lambda v: "m-default", default_effort
    )
    assert [(launch.model, launch.effort) for launch in plain] == [("m-default", "low")]
    assert seen == [(Vendor.CODEX, "m-default")]
    own = await launches_of(
        tmp_path / "b",
        MemberBody(vendor=Vendor.CODEX, model="mine", effort="high"),
        lambda v: "m-default",
        default_effort,
    )
    assert [(launch.model, launch.effort) for launch in own] == [("mine", "high")]


async def test_an_unreadable_default_effort_leaves_the_models_own(tmp_path: Path) -> None:
    def broken(vendor: Vendor, model: str | None) -> str | None:
        raise ValueError("bad file")

    launches = await launches_of(tmp_path, MemberBody(vendor=Vendor.CODEX), None, broken)
    assert [launch.effort for launch in launches] == [None]
