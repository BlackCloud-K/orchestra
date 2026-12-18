"""T-071: the ``mission_doc`` and ``task_deliver`` tools turn their arguments into the right
calls and say plainly what happened."""

import json
from typing import Any

import httpx
import pytest

from orchestra.client import KernelClient
from orchestra.mcp.session import SessionStore
from orchestra.mcp.tools import TOOLS_BY_NAME, format_batch_result
from orchestra.schemas.api import BatchItemResult, BatchResult, Receipt, TaskOutcome
from orchestra.schemas.events import EventType

DIGEST = "ab" * 32
EVENT_ID = "01HZZZZZZZZZZZZZZZZZZZZZZZ"
RECEIPT = {"seq": 7, "id": EVENT_ID, "type": "mission.doc_written"}


def call(
    name: str, args: dict[str, Any], answer: httpx.Response | None = None
) -> tuple[Any, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer or httpx.Response(200, json={"docs": []})

    client = KernelClient(
        httpx.Client(base_url="http://127.0.0.1:9", transport=httpx.MockTransport(handler)),
        token="t",  # noqa: S106 - a throwaway value for a mock transport
    )
    result = TOOLS_BY_NAME[name].handler(client, args, SessionStore(), "s")
    return result, seen


def test_list_shows_names_sizes_and_short_digests() -> None:
    body = {"docs": [{"name": "plan.md", "size": 12, "sha256": DIGEST}]}
    text, seen = call("mission_doc", {"mission_id": "M-0001"}, httpx.Response(200, json=body))
    assert text == "plan.md (12 bytes, sha256 abababababab)"
    assert (seen[0].method, seen[0].url.path) == ("GET", "/api/v1/missions/M-0001/docs")


def test_an_empty_list_says_so() -> None:
    text, _ = call("mission_doc", {"mission_id": "M-0001", "op": "list"})
    assert text == "M-0001 has no documents yet"


def test_read_returns_the_text_and_encodes_the_name_as_one_path_part() -> None:
    answer = httpx.Response(200, json={"name": "n/a.md", "text": "hello\n", "sha256": DIGEST})
    text, seen = call(
        "mission_doc", {"mission_id": "M-0001", "op": "read", "name": "n/a.md"}, answer
    )
    assert text == "hello\n"
    assert seen[0].url.raw_path.decode() == "/api/v1/missions/M-0001/docs/n%2Fa.md"


def test_write_puts_the_text_and_mentions_an_opened_review() -> None:
    answer = httpx.Response(
        201,
        json={
            "receipt": {**RECEIPT, "type": "approval.requested"},
            "sha256": DIGEST,
            "approval": "A-0003",
        },
    )
    text, seen = call(
        "mission_doc",
        {"mission_id": "M-0001", "op": "write", "name": "requirements.md", "text": "# R"},
        answer,
    )
    assert seen[0].method == "PUT" and json.loads(seen[0].content) == {"text": "# R"}
    assert "wrote requirements.md" in text and "user review A-0003 is open" in text
    assert "no longer counts" in text


def test_a_plain_write_names_the_event() -> None:
    answer = httpx.Response(201, json={"receipt": RECEIPT, "sha256": DIGEST})
    text, _ = call(
        "mission_doc",
        {"mission_id": "M-0001", "op": "write", "name": "plan.md", "text": "p"},
        answer,
    )
    assert text == "wrote plan.md (sha256 abababababab, event 7)"


def test_a_missing_name_or_unknown_op_is_an_error_not_a_call() -> None:
    with pytest.raises(ValueError, match="name"):
        call("mission_doc", {"mission_id": "M-0001", "op": "read"})
    with pytest.raises(ValueError, match="unknown op"):
        call("mission_doc", {"mission_id": "M-0001", "op": "delete", "name": "x"})


def test_deliver_posts_the_account_of_the_work() -> None:
    answer = httpx.Response(200, json={**RECEIPT, "type": "task.delivered"})
    result, seen = call(
        "task_deliver",
        {"task_id": "T-0004", "summary": "fixed README", "files_changed": ["README.md"]},
        answer,
    )
    assert isinstance(result, Receipt) and result.type is EventType.TASK_DELIVERED
    assert (seen[0].method, seen[0].url.path) == ("POST", "/api/v1/tasks/T-0004:deliver")
    body = json.loads(seen[0].content)
    assert body["summary"] == "fixed README" and body["files_changed"] == ["README.md"]


def test_a_batch_line_tells_where_to_work_for_a_self_run_order() -> None:
    outcome = TaskOutcome(
        task="T-0004", status="running", vendor=None, model="commander", worktree="C:/wt/T-0004"
    )
    item = BatchItemResult(
        key="T-0004",
        ok=True,
        receipt=Receipt(seq=3, id=EVENT_ID, type=EventType.TASK_SUBMITTED),
        outcome=outcome,
    )
    text = format_batch_result(BatchResult(items=(item,)), "task_dispatch_batch")
    assert "yours to do in workspace C:/wt/T-0004" in text


def test_the_tools_are_small() -> None:
    for name in ("mission_doc", "task_deliver"):
        spec = TOOLS_BY_NAME[name]
        assert len(json.dumps(spec.to_mcp_tool(), separators=(",", ":"))) < 650
