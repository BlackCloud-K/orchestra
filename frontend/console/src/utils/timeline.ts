import type {
  MemberStatus,
  MemberView,
  MessageView,
  RoundMode,
  StreamFrame,
  TurnEndReason,
  TurnOutcome,
  TurnView,
  Vendor,
} from "../types/console";

export interface StreamingBuffer {
  text: string;
  offset: number;
  lastSeq: number;
}

export function vendorLabel(vendor: Vendor): string {
  switch (vendor) {
    case "claude":
      return "Claude";
    case "codex":
      return "Codex";
    case "agy":
      return "Gemini";
  }
}

export function vendorClass(vendor: Vendor): "cl" | "cx" | "ge" {
  switch (vendor) {
    case "claude":
      return "cl";
    case "codex":
      return "cx";
    case "agy":
      return "ge";
  }
}

export function memberDisplayName(member: MemberView | undefined, authorId: string): string {
  if (authorId === "user") return "你";
  if (authorId === "orchestra") return "Orchestra";
  if (!member) return authorId;
  const name = member.name?.trim() || vendorLabel(member.vendor);
  return member.removed ? `${name}（已移除）` : name;
}

/** Why a member cannot be removed now (T-179), or ``null``: it is answering, queued or waiting
 * for an approval. The same words the console gives when the request is refused. */
export function removalBlockedReason(member: MemberView): string | null {
  switch (member.status) {
    case "running":
    case "stopping":
    case "queued":
    case "awaiting_approval":
      return "成员正在回答或排队中，请先停止当前回合，再移除";
    default:
      return null;
  }
}

export function memberStatusText(status: MemberStatus): string {
  switch (status) {
    case "idle":
      return "空闲";
    case "queued":
      return "已排队";
    case "running":
      return "思考中";
    case "awaiting_approval":
      return "待审批";
    case "stopping":
      return "正在停止";
    case "paused":
      return "额度暂停";
    case "unavailable":
      return "不可用";
  }
}

export function roundModeLabel(mode: RoundMode | null): string {
  switch (mode) {
    case "single":
      return "单人回复";
    case "ordered":
      return "顺序讨论";
    case "random":
      return "随机顺序";
    case "blind":
      return "盲答";
    default:
      return "讨论";
  }
}

export function turnOutcomeText(
  outcome: TurnOutcome | null,
  reasonCode: TurnEndReason | null,
  stopping: boolean,
): string {
  if (stopping) return "正在停止";
  if (outcome === "stopped" || reasonCode === "stopped") return "已停止";
  if (outcome === "unconfirmed" || reasonCode === "stop_unconfirmed" || reasonCode === "delivery_unknown") {
    return "结果未确认";
  }
  if (outcome === "interrupted" || reasonCode === "restart") return "服务重启中断";
  if (reasonCode === "rate_limited") return "额度用尽";
  if (reasonCode === "resume_failed") return "会话恢复失败";
  if (reasonCode === "send_failed" || reasonCode === "open_failed") return "送达失败";
  if (outcome === "failed" || reasonCode === "failed" || reasonCode === "crashed") return "执行失败";
  if (outcome === "completed") return "已回答";
  return "";
}

function codepointLength(text: string): number {
  let count = 0;
  for (const _ of text) {
    count += 1;
  }
  return count;
}

function sliceCodepoints(text: string, start: number): string {
  if (start <= 0) return text;
  return Array.from(text).slice(start).join("");
}

/**
 * Merge an incoming StreamFrame into the existing buffer for a turn,
 * deduplicating by `offset` (schemas/console.py StreamFrame, Unicode codepoint offsets).
 */
export function applyStreamFrame(
  current: StreamingBuffer | undefined,
  frame: StreamFrame,
  basePartialText?: string | null,
  basePartialOffset?: number | null,
): StreamingBuffer {
  const initialText = current ? current.text : (basePartialText ?? "");
  const initialOffset = current
    ? current.offset
    : (basePartialOffset ?? codepointLength(initialText));
  const initialSeq = current ? current.lastSeq : 0;
  const frameLen = codepointLength(frame.text);

  if (frame.offset + frameLen <= initialOffset) {
    return {
      text: initialText,
      offset: initialOffset,
      lastSeq: Math.max(initialSeq, frame.seq),
    };
  }

  let nextText = initialText;
  if (frame.offset < initialOffset) {
    const sliceStart = initialOffset - frame.offset;
    nextText = initialText + sliceCodepoints(frame.text, sliceStart);
  } else {
    nextText = initialText + frame.text;
  }

  return {
    text: nextText,
    offset: Math.max(initialOffset, frame.offset + frameLen),
    lastSeq: Math.max(initialSeq, frame.seq),
  };
}

/**
 * Check whether a message is long enough to show a fold/collapse toggle.
 */
export function isCollapsibleMessage(msg: MessageView): boolean {
  if (msg.author === "user" || msg.author === "orchestra" || msg.sealed) return false;
  if (msg.text.length > 160) return true;
  const lineCount = msg.text.split("\n").length;
  return lineCount >= 4;
}

/**
 * Compute scrollTop delta when collapsing a message whose sticky header
 * is scrolled above the viewport top, so the viewport stays anchored.
 */
export function computeFoldScrollAdjustment(
  articleTop: number,
  containerTop: number,
  currentScrollTop: number,
): number {
  const delta = articleTop - containerTop;
  if (delta < 0) {
    return Math.max(0, currentScrollTop + delta);
  }
  return currentScrollTop;
}

export function formatShortTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return "";
  return date.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
}

/** What a delegation notice (T-181) says of one request, e.g. "Codex 完成了". */
export function noticeVerb(status: string): string {
  switch (status) {
    case "succeeded":
      return "完成了";
    case "partial":
      return "部分完成了";
    case "failed":
      return "未能完成";
    case "cancelled":
      return "被取消了";
    case "interrupted":
      return "被中断了";
    default:
      return "结束了";
  }
}

/** The one line of a delegation notice: "Codex 完成了 Claude 派出的 Q-021". */
export function noticeTitle(message: MessageView, members: readonly MemberView[]): string {
  const notice = message.notice;
  if (!notice || notice.items.length === 0) return "委托结果已交回";
  const owner = memberDisplayName(
    members.find((m) => m.id === notice.member),
    notice.member,
  );
  const lines = notice.items
    .slice(0, 3)
    .map((i) => `${vendorLabel(i.target)} ${noticeVerb(i.status)} ${owner} 派出的 ${i.ask}`);
  const more = notice.items.length - lines.length;
  return more > 0 ? `${lines.join("；")} 等 ${notice.items.length} 项` : lines.join("；");
}

export interface TimelineRoundGroup {
  round: number;
  userMessage: MessageView | null;
  /** Delegation notices of the round (T-181), in order. */
  notices: MessageView[];
  memberMessages: MessageView[];
  activeTurns: TurnView[];
  endedTurnsWithoutMessage: TurnView[];
}

export function groupMessagesByRound(
  messages: readonly MessageView[],
  turns: readonly TurnView[],
): TimelineRoundGroup[] {
  const map = new Map<number, TimelineRoundGroup>();

  const ensureRound = (round: number): TimelineRoundGroup => {
    let group = map.get(round);
    if (!group) {
      group = {
        round,
        userMessage: null,
        notices: [],
        memberMessages: [],
        activeTurns: [],
        endedTurnsWithoutMessage: [],
      };
      map.set(round, group);
    }
    return group;
  };

  for (const msg of messages) {
    const group = ensureRound(msg.round);
    if (msg.author === "user") {
      group.userMessage = msg;
    } else if (msg.author === "orchestra") {
      group.notices.push(msg);
    } else {
      group.memberMessages.push(msg);
    }
  }

  for (const turn of turns) {
    const group = ensureRound(turn.round);
    if (turn.phase !== "ended") {
      group.activeTurns.push(turn);
    } else if (!turn.message) {
      group.endedTurnsWithoutMessage.push(turn);
    }
  }

  return [...map.values()].sort((a, b) => a.round - b.round);
}

/**
 * Merge an incremental `GET /conversations/{c}?after_seq=` response into the
 * current ConversationView without duplicating messages or losing earlier turns.
 * Sealed messages updated after reveal replace the previous sealed entry by `id`.
 */
export function mergeConversationView(
  current: import("../types/console").ConversationView | null,
  delta: import("../types/console").ConversationView,
  wasFullFetch = false,
): import("../types/console").ConversationView {
  if (wasFullFetch || !current || current.conversation.id !== delta.conversation.id) {
    return delta;
  }

  const msgMap = new Map<string, MessageView>();
  for (const m of current.messages) {
    msgMap.set(m.id, m);
  }
  for (const m of delta.messages) {
    msgMap.set(m.id, m);
  }
  const mergedMessages = [...msgMap.values()].sort((a, b) => a.seq - b.seq);

  const turnMap = new Map<string, TurnView>();
  for (const t of current.turns) {
    turnMap.set(t.turn, t);
  }
  for (const t of delta.turns) {
    turnMap.set(t.turn, t);
  }
  const mergedTurns = [...turnMap.values()];

  return {
    conversation: delta.conversation,
    project: delta.project,
    members: delta.members,
    messages: mergedMessages,
    turns: mergedTurns,
    delegations: delta.delegations,
    approvals: delta.approvals,
    latest_seq: Math.max(current.latest_seq, delta.latest_seq),
  };
}

export function steerResultText(steer: import("../types/console").SteerResult | null): string {
  switch (steer) {
    case "injected":
      return "已送入本轮";
    case "queued":
      return "已排队（将在当前回合结束后回答）";
    case "unknown":
      return "结果未确认（未自动重发）";
    default:
      return "";
  }
}
