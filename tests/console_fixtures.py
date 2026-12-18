"""Frontend sample data of Console V2 (T-127): the source of ``tests/fixtures/console/*.json``.

W8/W9 build the page against the JSON files; ``test_console_fixtures`` checks they equal what
this module builds from the frozen models, so a contract change shows up as a failing test.
Regenerate after a deliberate change with ``uv run python tests/console_fixtures.py``.
"""

# ruff: noqa: RUF001 - the samples are the Chinese text the page shows

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, JsonValue

from orchestra.schemas.api import ApiError
from orchestra.schemas.common import Vendor
from orchestra.schemas.console import (
    ApprovalBinding,
    ApprovalKind,
    ApprovalOption,
    ApprovalOutcome,
    ApprovalPrompt,
    ApprovalView,
    AskParent,
    Capability,
    ConversationSummary,
    ConversationView,
    DelegationStatus,
    DelegationView,
    MemberStatus,
    MemberView,
    MessageBody,
    MessageView,
    NoticeItem,
    NoticeView,
    PostResult,
    ProjectView,
    Quote,
    ResolveResult,
    RoundMode,
    SteerResult,
    StreamFrame,
    TurnEndReason,
    TurnOutcome,
    TurnPhase,
    TurnView,
)

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "console"

AT = datetime(2026, 12, 14, 9, 0, tzinfo=UTC)
C = "C-0001"
M1, M2, M3 = f"{C}.m1", f"{C}.m2", f"{C}.m3"


def _views() -> dict[str, BaseModel | list[BaseModel]]:
    prompt = ApprovalPrompt(
        kind=ApprovalKind.COMMAND,
        title="运行命令",
        detail="git status",
        options=(
            ApprovalOption(id="allow_once", label="允许一次", allow=True),
            ApprovalOption(id="deny", label="拒绝", allow=False),
        ),
    )
    binding = ApprovalBinding(conversation=C, member=M1, generation=2, turn=f"{C}.t5")
    pending = ApprovalView(
        approval=f"{C}.a1",
        binding=binding,
        prompt=prompt,
        opened_at=AT,
        expires_at=AT + timedelta(minutes=30),
    )
    members = (
        MemberView(
            id=M1,
            vendor=Vendor.CLAUDE,
            model="claude-opus-5-5",
            effort="high",
            status=MemberStatus.AWAITING_APPROVAL,
            generation=2,
        ),
        MemberView(
            id=M2,
            vendor=Vendor.CODEX,
            model="gpt-6.2-sol",
            status=MemberStatus.PAUSED,
            reason="额度用尽，重置后可继续",
            resets_at=AT + timedelta(hours=2),
            generation=1,
        ),
        MemberView(
            id=M3,
            vendor=Vendor.AGY,
            status=MemberStatus.UNAVAILABLE,
            reason="直连模式未验证（门槛 P-C）",
            delegate=Capability.UNAVAILABLE,
        ),
    )
    quote = Quote(message=f"{C}.n2", author=M1, round=1, start=1, end=2, excerpt="第二段开头……")
    messages = (
        MessageView(
            id=f"{C}.n1",
            seq=10,
            author="user",
            round=1,
            at=AT + timedelta(minutes=10),
            text="请比较两种方案。",
            chars=8,
            recipients=(M1, M2),
            mode=RoundMode.ORDERED,
        ),
        MessageView(
            id=f"{C}.n2",
            seq=21,
            author=M1,
            round=1,
            at=AT + timedelta(minutes=21),
            text="方案 A 更简单……",
            chars=10,
            turn=f"{C}.t1",
        ),
        MessageView(
            id=f"{C}.n3",
            seq=30,
            author="user",
            round=2,
            at=AT + timedelta(minutes=30),
            text="盲答：各自给出结论。",
            chars=10,
            recipients=(M1, M2),
            mode=RoundMode.BLIND,
            quotes=(quote,),
        ),
        MessageView(
            id=f"{C}.n4",
            seq=36,
            author=M2,
            round=2,
            at=AT + timedelta(minutes=36),
            text="",
            chars=None,
            turn=f"{C}.t4",
            sealed=True,
        ),
        MessageView(
            id=f"{C}.n5",
            seq=40,
            author="user",
            round=3,
            at=AT + timedelta(minutes=40),
            text="<script>alert(1)</script> 继续",
            chars=29,
            recipients=(M1,),
            mode=RoundMode.SINGLE,
        ),
        MessageView(
            id=f"{C}.n6",
            seq=44,
            author="orchestra",
            round=4,
            at=AT + timedelta(minutes=44),
            text="[Orchestra] Requests this session delegated with `ask` have ended.\n\nQ-021 ok",
            chars=70,
            notice=NoticeView(
                member=M1, items=(NoticeItem(ask="Q-021", target=Vendor.CODEX, status="succeeded"),)
            ),
        ),
    )
    sealed_turn = TurnView(
        turn=f"{C}.t4",
        member=M2,
        round=2,
        phase=TurnPhase.ENDED,
        outcome=TurnOutcome.COMPLETED,
        reason_code=TurnEndReason.ANSWERED,
        message=f"{C}.n4",
    )
    running = TurnView(
        turn=f"{C}.t5",
        member=M1,
        round=3,
        phase=TurnPhase.STARTED,
        partial_text="正在检查仓库……",
        partial_offset=8,
        steps=2,
        omitted=(f"{C}.n1",),
    )
    delegations = (
        DelegationView(
            ask_id="Q-7",
            parent=AskParent(member=M1, turn=f"{C}.t5"),
            target=Vendor.CODEX,
            status=DelegationStatus.DONE_UNCLAIMED,
            model="gpt-6.2-sol",
        ),
        DelegationView(
            ask_id="Q-6",
            parent=AskParent(member=M1, turn=f"{C}.t1"),
            target=Vendor.AGY,
            status=DelegationStatus.HANDED_BACK,
        ),
    )
    summary = ConversationSummary(
        id=C, title="方案讨论", project="P-0001", busy=True, latest_seq=44
    )
    view = ConversationView(
        conversation=summary,
        project=ProjectView(id="P-0001", title="orchestra", path="D:/work/orchestra"),
        members=members,
        messages=messages,
        turns=(sealed_turn, running),
        delegations=delegations,
        approvals=(pending,),
        latest_seq=44,
    )
    revealed = ConversationView(
        conversation=summary.model_copy(update={"latest_seq": 52}),
        messages=(
            MessageView(
                id=f"{C}.n4",
                seq=36,
                author=M2,
                round=2,
                at=AT + timedelta(minutes=36),
                text="结论：选 A。",
                chars=7,
                turn=f"{C}.t4",
                revealed_seq=52,
            ),
        ),
        turns=(sealed_turn.model_copy(update={"steps": 3}),),
        latest_seq=52,
    )
    n6 = f"{C}.n6"
    closed_hint = "Each approval takes one answer; a later one changes nothing"
    return {
        "conversation_view": view,
        "conversation_view_after_reveal": revealed,
        "conversation_list": [
            summary,
            ConversationSummary(id="C-0002", title="随手问", latest_seq=12),
        ],
        "message_body": MessageBody(
            client_key="page-5f2c",
            text="盲答：各自给出结论。",
            recipients=(M1, M2),
            mode=RoundMode.BLIND,
            quotes=(quote,),
        ),
        "post_result_new_round": PostResult(message=n6, round=4, order=(M2, M1)),
        "post_result_injected": PostResult(
            message=n6, round=3, order=(M1,), steer=SteerResult.INJECTED
        ),
        # A queued interjection opens the next round for the busy member alone.
        "post_result_queued": PostResult(
            message=n6, round=4, order=(M3,), steer=SteerResult.QUEUED
        ),
        "post_result_unknown": PostResult(
            message=n6, round=3, order=(M1,), steer=SteerResult.UNKNOWN
        ),
        "post_result_duplicate": PostResult(message=n6, round=4, order=(M2, M1), duplicate=True),
        "approvals_pending": [pending],
        "resolve_allowed": ResolveResult(approval=f"{C}.a1", outcome=ApprovalOutcome.ALLOWED),
        "resolve_denied": ResolveResult(approval=f"{C}.a1", outcome=ApprovalOutcome.DENIED),
        "error_approval_expired": ApiError(
            code="illegal_transition",
            reason=f"approval {C}.a1 was already closed as expired",
            hint=closed_hint,
        ),
        "error_approval_old_turn": ApiError(
            code="illegal_transition",
            reason=f"approval {C}.a1 was already closed as cancelled",
            hint=closed_hint,
        ),
        "error_conversation_busy": ApiError(
            code="conflict",
            reason=f"conversation {C} cannot move while {M1} is answering ({C}.t5)",
            hint="Wait until it is idle, or stop the running work, then move it",
        ),
        "error_console_disabled": ApiError(
            code="not_found",
            reason="the console is turned off (console.enabled is false)",
            hint="Set console.enabled: true in config.yaml and restart the personal service",
        ),
        "stream_frames": [
            StreamFrame(turn=f"{C}.t5", offset=0, text="正在检查", seq=44),
            StreamFrame(turn=f"{C}.t5", offset=4, text="仓库……", seq=44),
            StreamFrame(turn=f"{C}.t5", offset=8, text="发现两个问题。", seq=45),
        ],
    }


def fixtures() -> dict[str, str]:
    """File name -> JSON text (two-space indent, UTF-8, trailing newline)."""
    out: dict[str, str] = {}
    for name, value in _views().items():
        data: JsonValue = (
            [item.model_dump(mode="json") for item in value]
            if isinstance(value, list)
            else value.model_dump(mode="json")
        )
        out[f"{name}.json"] = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return out


if __name__ == "__main__":
    FIXTURE_DIR.mkdir(parents=True, exist_ok=True)
    for file_name, text in fixtures().items():
        (FIXTURE_DIR / file_name).write_text(text, encoding="utf-8", newline="\n")
