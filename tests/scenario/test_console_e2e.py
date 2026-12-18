"""The console page against a served kernel with scripted brains (T-035).

Every endpoint the page in ``static/js/`` uses is called the way the page calls it, and the
answers are validated against the kernel's schemas. The raw JSON is then fed to the page's own
parsers under node, so a field the page reads but the kernel does not send fails here.
"""

import asyncio
import json
import shutil
import subprocess
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import pytest

from orchestra.kernel.clock import ManualClock
from orchestra.kernel.server import TOKEN_FILE, run_kernel
from orchestra.schemas.api import (
    ApprovalDetail,
    KernelInfo,
    QuotaView,
    StatusView,
    UploadReceipt,
)
from orchestra.schemas.brains import BrainChanged, BrainsView
from orchestra.schemas.chat import ChatHistory, ChatSent
from orchestra.schemas.events import EventType

from support import mission_spec, write_default_configs

JS_DIR = Path(__file__).resolve().parents[2] / "src" / "orchestra" / "console" / "static" / "js"
NODE = shutil.which("node")
ANSWER = "Fake brain: heard you."
PNG = bytes.fromhex("89504e470d0a1a0a0000000d49484452") + b"\x00" * 16


class Served:
    def __init__(self, client: httpx.AsyncClient, project: Path) -> None:
        self.client = client
        self.project = project

    async def history(self, after: int = 0) -> ChatHistory:
        r = await self.client.get("/chat", params={"after": after})
        assert r.status_code == 200, r.text
        return ChatHistory.model_validate(r.json())

    async def wait_for(self, predicate: Callable[[ChatHistory], bool]) -> ChatHistory:
        async with asyncio.timeout(20):
            while True:
                history = await self.history()
                if predicate(history):
                    return history
                await asyncio.sleep(0.05)

    async def stream_events(
        self, until: Callable[[list[dict[str, Any]]], bool]
    ) -> list[dict[str, Any]]:
        """Read ``GET /stream`` from the start until ``until(events)``; the SSE frames the page
        parses, as envelopes."""
        events: list[dict[str, Any]] = []
        async with asyncio.timeout(20):
            async with self.client.stream("GET", "/stream", params={"after": 0}) as response:
                assert response.status_code == 200
                assert response.headers["content-type"].startswith("text/event-stream")
                async for line in response.aiter_lines():
                    if line.startswith("data: "):
                        events.append(json.loads(line.removeprefix("data: ")))
                        if until(events):
                            break
        return events


@pytest.fixture
async def served(tmp_path: Path) -> AsyncIterator[Served]:
    project = tmp_path / "project"
    project.mkdir()
    config_dir = tmp_path / "cfg"
    write_default_configs(config_dir)
    stop = asyncio.Event()
    ready: asyncio.Future[KernelInfo] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(
        run_kernel(
            project,
            config_dir=config_dir,
            clock=ManualClock(),
            stop=stop,
            on_ready=ready.set_result,
            fake_drivers=True,
        )
    )
    try:
        info = await asyncio.wait_for(ready, 20)
        token = (config_dir / TOKEN_FILE).read_text(encoding="utf-8").strip()
        headers = {"Authorization": f"Bearer {token}", "X-Orchestra-Entry": "console"}
        async with httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{info.port}/api/v1", trust_env=False, headers=headers
        ) as client:
            yield Served(client, project)
    finally:
        stop.set()
        await asyncio.wait_for(task, 20)


def answers_of(history: ChatHistory, author: str) -> list[str]:
    return [m.text for m in history.messages if m.author == author and m.kind == "message"]


# ---------------------------------------------------------------------------- panels


async def test_the_status_and_quota_panels_read_what_the_kernel_sends(served: Served) -> None:
    status = await served.client.get("/status")
    assert status.status_code == 200
    view = StatusView.model_validate(status.json())
    assert view.pending_approvals == () and view.tasks == ()
    quota = await served.client.get("/quota")
    assert quota.status_code == 200
    assert QuotaView.model_validate(quota.json()).vendors
    assert (await served.client.get("/health")).status_code == 200


# ---------------------------------------------------------------------------- chat


async def test_a_message_gets_both_answers_in_history_and_in_the_stream(served: Served) -> None:
    # the body the composer sends: no mission key, an explicit null for "both"
    body: dict[str, Any] = {
        "text": "hello there",
        "mentions": ["claude"],
        "both": None,
        "attachments": [],
    }
    sent = await served.client.post("/chat/messages", json=body)
    assert sent.status_code == 201, sent.text
    assert ChatSent.model_validate(sent.json()).to
    history = await served.wait_for(lambda h: ANSWER in answers_of(h, "claude"))
    assert history.messages[0].author == "user"

    both: dict[str, Any] = {
        "text": "and you both?",
        "mentions": [],
        "both": "blind",
        "attachments": [],
    }
    sent = await served.client.post("/chat/messages", json=both)
    assert sent.status_code == 201, sent.text
    round_ = ChatSent.model_validate(sent.json()).round
    history = await served.wait_for(lambda h: round_ in h.revealed)
    blind = [m for m in history.messages if m.round == round_ and m.author != "user"]
    assert {m.author for m in blind} == {"claude", "gemini", "codex"} and all(
        m.sealed for m in blind
    )

    def done(events: list[dict[str, Any]]) -> bool:
        return any(e["type"] == EventType.CHAT_REVEALED.value for e in events)

    events = await served.stream_events(done)
    types = {e["type"] for e in events}
    assert {"chat.message", "chat.revealed", "chat.delivered"} <= types
    assert all(isinstance(e["seq"], int) and e["payload"] is not None for e in events)

    if NODE is not None:
        flat = [e for e in events if str(e["type"]).startswith("chat.")]
        check_page_parsers(served.project, history.model_dump(mode="json"), flat)


PAGE_CHECK = r"""
import { readFileSync } from "node:fs";
import { createChatModel, historyEntries, buildTimeline } from "__MODEL__";
const read = (n) => JSON.parse(readFileSync(new URL(n, import.meta.url), "utf8"));
const history = read("history.json");
const events = read("events.json");
const assert = (c, m) => { if (!c) throw new Error(m); };

const fromHistory = createChatModel();
for (const e of historyEntries(history)) fromHistory.apply(e);
const fromStream = createChatModel();
for (const e of events) fromStream.apply(e);
const isMsg = (i) => i.type === "message";
const texts = (m) => m.items.filter(isMsg).map((i) => i.author + ":" + i.text);
assert(texts(fromHistory).length === history.messages.length, "history messages lost");
assert(texts(fromHistory).join() === texts(fromStream).join(), "history and stream disagree");
for (const round of history.revealed) assert(fromHistory.revealed.has(round), "reveal lost");
assert(fromStream.delivered.claude > 0, "delivery cursor not read");
const claude = (i) => isMsg(i) && i.author === "claude" && i.round > 0;
assert(fromHistory.items.some(claude), "round");
const sealed = history.messages.filter((m) => m.sealed).length;
assert(sealed >= 2, "blind answers expected");
const parts = buildTimeline(fromHistory).flatMap((e) => e.parts || []);
assert(parts.every((p) => p.kind !== "sealed"), "revealed answers must not stay masked");
"""


def check_page_parsers(
    project: Path, history: dict[str, Any], events: list[dict[str, Any]]
) -> None:
    """Run the page's chat model over real kernel output; it must see every message."""
    work = project.parent / "page_check"
    work.mkdir(exist_ok=True)
    (work / "history.json").write_text(json.dumps(history), encoding="utf-8")
    (work / "events.json").write_text(json.dumps(events), encoding="utf-8")
    script = work / "check.mjs"
    script.write_text(
        PAGE_CHECK.replace("__MODEL__", (JS_DIR / "chat_model.js").as_uri()),
        encoding="utf-8",
    )
    assert NODE is not None
    result = subprocess.run(  # noqa: S603 - fixed argument list, a temporary script
        [NODE, str(script)], capture_output=True, text=True, check=False, timeout=60
    )
    assert result.returncode == 0, result.stderr + result.stdout


# ---------------------------------------------------------------------------- uploads and files


async def test_an_upload_can_be_read_back_and_attached_to_a_message(served: Served) -> None:
    r = await served.client.post(
        "/uploads",
        content=PNG,
        headers={"X-Filename": quote("shot 1.png"), "Content-Type": "image/png"},
    )
    assert r.status_code == 201, r.text
    receipt = UploadReceipt.model_validate(r.json())
    assert receipt.kind == "image" and receipt.path.startswith(".orchestra/uploads/")
    back = await served.client.get(f"/files/{quote(receipt.path)}")
    assert back.status_code == 200 and back.content == PNG

    # a message that is only a file: the composer fills the text in itself
    body: dict[str, Any] = {
        "text": f"附件：{receipt.name}",  # noqa: RUF001
        "mentions": [],
        "both": None,
        "attachments": [receipt.path],
    }
    sent = await served.client.post("/chat/messages", json=body)
    assert sent.status_code == 201, sent.text
    history = await served.wait_for(lambda h: bool(answers_of(h, "claude")))
    mine = next(m for m in history.messages if m.author == "user")
    assert mine.attachments == (receipt.path,)

    # the old composer body with a mission key is refused, which is why the page dropped it
    bad = await served.client.post("/chat/messages", json={**body, "mission": "M-0001"})
    assert bad.status_code == 422


# ---------------------------------------------------------------------------- brains


async def test_the_brain_bar_lists_and_changes_the_model(served: Served) -> None:
    view = BrainsView.model_validate((await served.client.get("/brains")).json())
    claude = view.brains[0]
    assert claude.member == "claude" and claude.models and claude.efforts
    other = next(m for m in claude.models if m != claude.model)
    r = await served.client.post("/brains/claude", json={"model": other, "effort": claude.effort})
    assert r.status_code == 200, r.text
    changed = BrainChanged.model_validate(r.json())
    assert changed.changed and changed.brain.model == other
    again = BrainsView.model_validate((await served.client.get("/brains")).json())
    assert again.brains[0].model == other


# ---------------------------------------------------------------------------- approvals


async def test_an_approval_shows_in_status_and_resolves_with_the_console_body(
    served: Served,
) -> None:
    client = served.client
    made = await client.post("/missions", json=mission_spec().model_dump(mode="json"))
    assert made.status_code == 201, made.text
    asked = await client.post(
        "/missions/M-0001/approvals",
        json={
            "kind": "merge_main",
            "question": "Merge the baseline into main?",
            "merge_mission": "M-0001",
        },
    )
    assert asked.status_code == 201, asked.text
    approval = asked.json()["approval"]

    pending = StatusView.model_validate((await client.get("/status")).json()).pending_approvals
    assert [(a.id, a.kind) for a in pending] == [(approval, "merge_main")]
    detail = ApprovalDetail.model_validate((await client.get(f"/approvals/{approval}")).json())
    assert detail.status == "pending"

    body = {"approved": True, "consent": {"channel": "console", "question": None, "answer": None}}
    r = await client.post(f"/approvals/{approval}:resolve", json=body)
    assert r.status_code == 200, r.text
    after = StatusView.model_validate((await client.get("/status")).json())
    assert after.pending_approvals == ()
    resolved = ApprovalDetail.model_validate((await client.get(f"/approvals/{approval}")).json())
    assert resolved.status != "pending"
