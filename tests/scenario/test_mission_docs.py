"""T-071: the commander reads and writes the mission's documents through the kernel.

The hosted brain has no access to ``.orchestra/``; the kernel keeps ``missions/<M>/docs/`` for
it, one ``mission.doc_written`` event per write (no text in it), and ``requirements.md`` keeps
the T-070 review rule when it is written this way.
"""

import hashlib
import shutil
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import quote

import httpx
import pytest

from effects_support import runnable
from orchestra.kernel.api import create_app
from orchestra.kernel.clock import ManualClock
from orchestra.kernel.core import Kernel
from orchestra.kernel.mission_docs import MAX_DOC_BYTES
from orchestra.kernel.reducers.state import TaskStatus
from orchestra.schemas.api import (
    HEADER_BRAIN_ENTRY,
    HEADER_ENTRY,
    HEADER_SESSION,
    HEADER_VENDOR,
    DocList,
    DocView,
    DocWritten,
)
from orchestra.schemas.common import Vendor
from orchestra.schemas.events import EventType, KernelActor
from orchestra.schemas.payloads import BrainSessionStarted, ChatMember, typed_draft
from orchestra.schemas.spec import TaskConstraints, TaskInputs, TaskKind
from scenario_support import MISSION, KernelHarness, delivered

from support import TOKEN, mission_spec, task_spec

PORT = 51239
BASE = f"http://127.0.0.1:{PORT}/api/v1"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
M = "M-0001"
HOSTED = "hosted-sess"
OTHER = "other-sess"
CONSOLE = {HEADER_ENTRY: "console"}


def hosted(session: str = HOSTED) -> dict[str, str]:
    return {
        HEADER_ENTRY: "mcp",
        HEADER_VENDOR: "claude",
        HEADER_SESSION: session,
        HEADER_BRAIN_ENTRY: "chat",
    }


@pytest.fixture
async def kernel(tmp_path: Path, clock: ManualClock) -> AsyncIterator[Kernel]:
    async with Kernel.open(tmp_path, clock=clock) as k:
        yield k


@pytest.fixture
async def client(kernel: Kernel) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(kernel, TOKEN, PORT)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=AUTH) as c:
        yield c


async def commanded_mission(client: httpx.AsyncClient, kernel: Kernel, *, profile: str) -> None:
    started = BrainSessionStarted(
        member=ChatMember.CLAUDE, session_id=HOSTED, model="opus", effort="high"
    )
    await kernel.emit(typed_draft(started, actor=KernelActor()))
    spec = mission_spec(profile=[profile]).model_dump(mode="json")
    assert (await client.post("/missions", json=spec)).status_code == 201
    r = await client.post(f"/missions/{M}/branches", json={"id": "B-01", "title": "main"})
    assert r.status_code == 201
    assert (await client.post(f"/missions/{M}:activate")).status_code == 200
    assert (await client.post(f"/missions/{M}/seat:claim", headers=hosted())).status_code == 200


async def put(
    client: httpx.AsyncClient, name: str, text: str, headers: dict[str, str] | None = None
) -> httpx.Response:
    return await client.put(
        f"/missions/{M}/docs/{quote(name, safe='')}",
        json={"text": text},
        headers=headers or hosted(),
    )


def docs_dir(kernel: Kernel) -> Path:
    return kernel.paths.events.parent / "missions" / M / "docs"


async def test_the_commander_writes_reads_and_lists_documents(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await commanded_mission(client, kernel, profile="research")
    first = await put(client, "plan.md", "# Plan\r\n\r\nstep one\r\n")
    assert first.status_code == 201, first.text
    written = DocWritten.model_validate(first.json())
    stored = (docs_dir(kernel) / "plan.md").read_bytes()
    assert stored == b"# Plan\n\nstep one\n"  # UTF-8, LF
    assert written.sha256 == hashlib.sha256(stored).hexdigest() and written.approval is None
    assert (await put(client, "notes/api.md", "api")).status_code == 201

    listed = DocList.model_validate((await client.get(f"/missions/{M}/docs")).json())
    assert [d.name for d in listed.docs] == ["notes/api.md", "plan.md"]
    read = DocView.model_validate((await client.get(f"/missions/{M}/docs/plan.md")).json())
    assert read.text == "# Plan\n\nstep one\n" and read.sha256 == written.sha256
    assert (await client.get(f"/missions/{M}/docs/notes/api.md")).json()["text"] == "api\n"
    assert (await client.get(f"/missions/{M}/docs/missing.md")).status_code == 404


async def test_every_write_is_one_event_with_no_text_in_it(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await commanded_mission(client, kernel, profile="research")
    body = "a very long plan that must stay out of the log"
    await put(client, "plan.md", body)
    events = [e for e in kernel.events() if e.type is EventType.MISSION_DOC_WRITTEN]
    assert len(events) == 1
    event = events[0]
    digest = hashlib.sha256((body + "\n").encode()).hexdigest()
    assert event.payload == {"name": "plan.md", "sha256": digest, "size": len(body) + 1}
    assert event.mission == M and event.actor.model_dump()["session"] == HOSTED
    assert body not in kernel.paths.events.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "name",
    [
        "../escape.md",
        "a/../../escape.md",
        "%2e%2e/x.md",
        "C:/x.md",
        "a\\b.md",
        ".hidden",
        "a/b/c.md",
    ],
)
async def test_a_name_that_could_leave_the_folder_is_refused_and_nothing_is_written(
    client: httpx.AsyncClient, kernel: Kernel, name: str, tmp_path: Path
) -> None:
    await commanded_mission(client, kernel, profile="research")
    refused = await client.put(
        f"/missions/{M}/docs/{quote(name, safe='')}", json={"text": "x"}, headers=hosted()
    )
    assert refused.status_code in (400, 404, 422), refused.text
    assert not [e for e in kernel.events() if e.type is EventType.MISSION_DOC_WRITTEN]
    assert not (tmp_path / "escape.md").exists()
    assert not (kernel.paths.events.parent / "escape.md").exists()
    assert not docs_dir(kernel).exists() or not any(docs_dir(kernel).rglob("*"))


async def test_a_text_that_is_too_big_or_binary_is_refused_with_a_next_step(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await commanded_mission(client, kernel, profile="research")
    big = await put(client, "big.md", "x" * MAX_DOC_BYTES)
    assert big.status_code == 422 and "Split it" in big.json()["reason"]
    nul = await put(client, "bin.md", "a\x00b")
    assert nul.status_code == 422 and "NUL" in nul.json()["reason"]
    assert not docs_dir(kernel).exists()


async def test_only_the_session_that_commands_may_write_but_others_may_read(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await commanded_mission(client, kernel, profile="research")
    await put(client, "plan.md", "mine")
    refused = await put(client, "plan.md", "overwritten", hosted(OTHER))
    assert refused.status_code in (403, 409), refused.text
    assert (docs_dir(kernel) / "plan.md").read_text(encoding="utf-8") == "mine\n"
    assert any(e.type is EventType.COMMAND_REJECTED for e in kernel.events())
    read = await client.get(f"/missions/{M}/docs/plan.md", headers=hosted(OTHER))
    assert read.status_code == 200 and read.json()["text"] == "mine\n"


async def test_the_user_may_write_too(client: httpx.AsyncClient, kernel: Kernel) -> None:
    await commanded_mission(client, kernel, profile="research")
    done = await put(client, "from-user.md", "hello", CONSOLE)
    assert done.status_code == 201


async def test_requirements_md_written_this_way_opens_a_new_review_each_time(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await commanded_mission(client, kernel, profile="engineering")

    async def dispatch(task: str) -> httpx.Response:
        spec = task_spec(task, kind=TaskKind.IMPLEMENT).model_dump(mode="json")
        return await client.post("/tasks", json=spec, headers=hosted())

    blocked = await dispatch("T-0001")
    assert blocked.status_code == 409 and "requirements" in blocked.json()["hint"]

    first = await put(client, "requirements.md", "# v1\n")
    assert first.status_code == 201, first.text
    one = DocWritten.model_validate(first.json())
    assert one.approval is not None and one.receipt.type is EventType.APPROVAL_REQUESTED
    path = kernel.paths.events.parent / "missions" / M / "requirements.md"
    assert path.read_text(encoding="utf-8") == "# v1\n"
    assert not (docs_dir(kernel) / "requirements.md").exists()  # one place only
    assert kernel.state.approvals[one.approval].requirements_sha256 == one.sha256
    assert not [e for e in kernel.events() if e.type is EventType.MISSION_DOC_WRITTEN]

    async def approve(approval: str) -> None:
        r = await client.post(
            f"/approvals/{approval}:resolve",
            headers=CONSOLE,
            json={"approved": True, "consent": {"channel": "console"}},
        )
        assert r.status_code == 200

    await approve(one.approval)
    assert (await dispatch("T-0001")).status_code == 201

    two = DocWritten.model_validate((await put(client, "requirements.md", "# v2\n")).json())
    assert two.approval is not None and two.approval != one.approval
    assert (await dispatch("T-0002")).status_code == 409  # the old approval no longer counts
    await approve(two.approval)
    assert (await dispatch("T-0002")).status_code == 201
    # And the document is listed and readable like the others.
    names = [d["name"] for d in (await client.get(f"/missions/{M}/docs")).json()["docs"]]
    assert names == ["requirements.md"]
    assert (await client.get(f"/missions/{M}/docs/requirements.md")).json()["text"] == "# v2\n"


async def test_requirements_md_from_a_session_without_the_seat_is_refused(
    client: httpx.AsyncClient, kernel: Kernel
) -> None:
    await commanded_mission(client, kernel, profile="engineering")
    refused = await put(client, "requirements.md", "# not mine\n", hosted(OTHER))
    assert refused.status_code in (403, 409)
    assert not (kernel.paths.events.parent / "missions" / M / "requirements.md").exists()


# ---------------------------------------------------------------------------- the executor's view


def test_a_document_named_in_inputs_is_copied_into_the_executors_workspace(
    harness: KernelHarness,
) -> None:
    harness.start()
    harness.prepare_mission()
    boss = harness.client.for_brain(vendor=Vendor.CLAUDE, session_id="cmd-1")
    grant = boss.claim_seat(MISSION)
    boss = harness.client.for_brain(
        vendor=Vendor.CLAUDE, session_id="cmd-1", seat_token=grant.token
    )
    boss.write_doc(MISSION, "notes/brief.md", "Use the new loader.\n")
    name = f".orchestra/missions/{MISSION}/docs/notes/brief.md"

    harness.script("T-0001", delivered("T-0001", "read the brief", {"src/x.py": "x = 1\n"}))
    spec = runnable("T-0001").model_copy(
        update={
            "inputs": TaskInputs(files=(name,)),
            "constraints": TaskConstraints(paths_allowed=("src/**",)),
        }
    )
    harness.submit(spec)
    harness.wait_status("T-0001", TaskStatus.VERIFIED)
    workspace = harness.task_worktree("T-0001")
    assert (workspace / ".orchestra-task/docs/notes/brief.md").read_text(encoding="utf-8") == (
        "Use the new loader.\n"
    )
    context = (workspace / ".orchestra-task" / "context.md").read_text(encoding="utf-8")
    assert f"- {name} (read it at .orchestra-task/docs/notes/brief.md)" in context
    # The copy is the kernel's, never part of the delivery.
    committed = subprocess.run(  # noqa: S603
        (shutil.which("git") or "git", "show", "--name-only", "--format=", "HEAD"),
        cwd=workspace,
        capture_output=True,
        check=True,
        text=True,
        encoding="utf-8",
    ).stdout.split()
    assert committed == ["src/x.py"]
