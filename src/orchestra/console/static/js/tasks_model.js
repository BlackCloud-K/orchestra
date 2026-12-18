// The task column (PRJ-04, PRJ-05) and the lifecycle buttons' rules. Pure: no DOM.

import { currentMember } from "./members.js";
import { MEMBER_LABELS } from "./threads_model.js";

// A mission is "进行中" until the user marks it completed; old logs may still hold paused or
// draft missions, which show as "未进行" (T-049).
export const MISSION_STATUS_LABELS = {
  draft: "未进行",
  active: "进行中",
  paused: "未进行",
  completed: "已完成",
};

/** Missions sorted by number; `dir` is "desc" (default, newest first) or "asc". */
export function sortMissions(missions, dir = "desc") {
  const sign = dir === "asc" ? 1 : -1;
  const num = (m) => Number(String(m.id).replace(/\D/g, "")) || 0;
  return [...(missions || [])].sort((a, b) => sign * (num(a) - num(b)));
}

/** Which way the sort button goes next. */
export function flipDirection(dir) {
  return dir === "asc" ? "desc" : "asc";
}

/**
 * Who commands a mission and where: `{ text, thread, member }` (`none`: nobody does). A hosted brain shows as
 * "Claude · 对话名" with a thread to jump to; another session shows as the kernel names it.
 */
export function commanderOf(mission, threads) {
  const holder = (threads || []).find((t) => (t.commanding || []).includes(mission.id));
  if (holder) {
    const name = MEMBER_LABELS[currentMember(holder.seat_member)] || "Claude";
    return { text: `${name} · ${holder.title}`, thread: holder.id, member: holder.seat_member };
  }
  if (mission.seat_holder) return { text: String(mission.seat_holder), thread: null, member: null };
  return { text: "无总指挥", thread: null, member: null, none: true };
}
