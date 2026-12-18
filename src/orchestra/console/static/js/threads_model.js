// Conversation sidebar and recipient logic (CHT-05, CHT-11, CHT-12). Pure: no DOM.

import { currentMember, currentMembers } from "./members.js";

export const BRAINS = ["claude", "gemini", "codex"];
export const DEFAULT_TITLE_CHARS = 20;

/** A new conversation's name: the start of the first message, no model involved. */
export function defaultTitle(text, max = DEFAULT_TITLE_CHARS) {
  const flat = String(text || "").replace(/\s+/g, " ").trim();
  if (!flat) return "新对话";
  const chars = [...flat];
  return chars.length > max ? `${chars.slice(0, max).join("").trimEnd()}…` : flat;
}

function numberOf(thread) {
  const m = /^thread-(\d+)$/.exec(thread.id);
  return m ? Number(m[1]) : 0;
}

/** Newest conversation first (ids are numbered in creation order). */
export function orderThreads(threads) {
  return [...(threads || [])].sort((a, b) => numberOf(b) - numberOf(a));
}

/** "指挥 M-0001、M-0002" under a conversation's name, or `null`. */
export function commandLabel(thread) {
  const missions = thread?.commanding || [];
  return missions.length ? `指挥 ${missions.join("、")}` : null;
}

/** Why a conversation cannot be deleted right now, or `null` (the kernel checks again). */
export function deleteBlockReason(thread, generating) {
  const missions = thread?.commanding || [];
  if (missions.length) {
    return `这个对话正在当 ${missions.join("、")} 的总指挥。先把指挥权转移到别的对话（让另一个对话的大脑认领席位并批准转移），再删除。`;
  }
  if (generating) return "大脑正在这个对话里生成回答。等生成结束后再删除。";
  return null;
}

/**
 * Who the composer starts with in a conversation: the brain that holds a seat there; else the
 * ones the user chose there last time; else Claude. `last` maps thread id -> [member].
 */
export function defaultRecipients(thread, last) {
  const seat = currentMember(thread?.seat_member);
  if (seat && BRAINS.includes(seat)) return [seat];
  const remembered = currentMembers(last?.[thread?.id] || []).filter((m) => BRAINS.includes(m));
  if (remembered.length) return remembered;
  return ["claude"];
}

/**
 * The recipient switches after a click on `key` ("claude", "gemini", "codex", "both"). The members are
 * an ordered pick (T-075): a click adds a member at the end of `order`, a click on a picked one
 * removes it and the rest move up. At least one member always stays picked. "Both answer" picks
 * every brain in `defaultOrder` (the configuration's sequential order); clicking it again goes
 * back to the single brain picked before. `blind` (answer without seeing each other, instead of
 * one after the other) is kept as it is.
 * `state` is `{ mentions: Set, order: [], both: bool, single, blind }`; returns a new one.
 */
export function pickRecipient(state, key, defaultOrder = BRAINS) {
  let order = [...(state.order || state.mentions || [])];
  let single = state.single || order[0] || "claude";
  if (key === "both") {
    order = state.both ? [single] : [...defaultOrder];
  } else if (order.includes(key)) {
    if (order.length === 1) return { ...state };
    order = order.filter((m) => m !== key);
  } else {
    order.push(key);
  }
  if (order.length === 1) single = order[0];
  return { ...recipientState(order, state.blind), single };
}

/** A fresh recipient state for `members` in answer order (a non-empty list of brains). */
export function recipientState(members, blind = true) {
  const order = [...new Set(members.length ? members : ["claude"])];
  return {
    mentions: new Set(order),
    order,
    both: order.length >= 2,
    single: order.length === 1 ? order[0] : "claude",
    blind,
  };
}

export const MEMBER_LABELS = { claude: "Claude", gemini: "Gemini", codex: "Codex" };

/**
 * "这条消息会发给：Claude" for the line above the input; with two or more, the answer order
 * ("Gemini → Claude") or, when they answer blind, "Claude、Gemini（盲答）".
 */
export function recipientSummary(state) {
  const order = state.order || BRAINS.filter((b) => state.mentions.has(b));
  const names = order.map((b) => MEMBER_LABELS[b] || b);
  if (names.length < 2) return `这条消息会发给：${names.join("、")}`;
  return state.blind
    ? `这条消息会发给：${names.join("、")}（盲答）`
    : `这条消息会发给：${names.join(" → ")}`;
}

/** Whether a brain is generating in a conversation, from `GET /brains`. */
export function generatingIn(brains, threadId) {
  return (brains || []).some((b) => b.status === "answering" && b.thread === threadId);
}

/** The brains answering in a conversation, from `GET /brains` (what the stop button ends). */
export function answeringMembers(brains, threadId) {
  return (brains || [])
    .filter((b) => b.status === "answering" && b.thread === threadId)
    .map((b) => b.member);
}

export const COLLAPSE_KEY = "threads.collapsed";

/** Whether the conversation sidebar was left collapsed (`prefs` as in prefs.js). */
export function loadCollapsed(prefs) {
  return prefs.get(COLLAPSE_KEY, false, (v) => typeof v === "boolean");
}

/** Flip the collapsed state and remember it; returns the new state. */
export function toggleCollapsed(prefs, current) {
  const next = !current;
  prefs.set(COLLAPSE_KEY, next);
  return next;
}

/** The text of the one button that is always visible: it collapses, or (collapsed) expands. */
export function collapseButton(collapsed) {
  return collapsed
    ? { text: "»", label: "展开对话列表" }
    : { text: "«", label: "收起对话列表" };
}
