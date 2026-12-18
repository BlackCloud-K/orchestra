// Group-chat model. ALL knowledge of the chat event/history field names lives here (T-033's
// schemas/chat.py is the source of truth); if the kernel's shapes differ, adjust `normalize`.

import { currentMember, currentMembers } from "./members.js";

const MEMBER_NAMES = { user: "你", claude: "Claude", gemini: "Gemini", codex: "Codex", system: "系统" };

/** Distance from the bottom (px) under which the list still counts as "at the bottom". */
export const BOTTOM_THRESHOLD = 80;

/**
 * Pure: is a scroll box (`scrollHeight`, `scrollTop`, `clientHeight`) at or near its bottom?
 * Decides whether new messages keep the view following or leave it where the user put it.
 */
export function isNearBottom(box, threshold = BOTTOM_THRESHOLD) {
  return box.scrollHeight - box.scrollTop - box.clientHeight < threshold;
}

export function memberName(id) {
  return MEMBER_NAMES[currentMember(id)] || String(id || "?");
}

function list(value) {
  return Array.isArray(value) ? value.filter((v) => typeof v === "string") : [];
}

/** A list of members; events written before T-076 still say "hydrogen" for Gemini. */
function members(value) {
  return currentMembers(list(value));
}

/**
 * Normalize one chat event envelope (or one history entry) to a flat record, or `null` when it
 * is not a chat event. History entries may be envelopes (`type` + `payload`) or already flat.
 */
export function normalize(entry) {
  if (!entry || typeof entry !== "object") return null;
  const hasPayload = entry.payload && typeof entry.payload === "object";
  const p = hasPayload ? entry.payload : entry;
  let type = typeof entry.type === "string" ? entry.type : "";
  if (!type.startsWith("chat.")) {
    if (hasPayload || typeof p.author !== "string" || typeof p.text !== "string") return null;
    type = "chat.message"; // a flat history entry without a type is a message
  }
  const seq = Number.isFinite(entry.seq) ? entry.seq : Number.isFinite(p.seq) ? p.seq : null;
  const ts = entry.ts || p.ts || null;
  if (type === "chat.message") {
    return {
      type: "message",
      seq,
      ts,
      id: p.id ?? null,
      author: currentMember(String(p.author ?? "system")),
      text: String(p.text ?? ""),
      mentions: members(p.mentions),
      to: members(p.to),
      both: p.both === "sequential" || p.both === "blind" ? p.both : null,
      attachments: list(p.attachments),
      round: Number.isFinite(p.round) ? p.round : null,
      kind: ["report", "notes"].includes(p.kind) ? p.kind : "message",
      sealed: p.sealed === true,
      report: p.report && typeof p.report === "object" ? p.report : null,
      queuedFor: members(p.queued_for ?? p.waiting_for),
    };
  }
  if (type === "chat.progress") {
    return {
      type: "progress",
      seq,
      ts,
      author: currentMember(String(p.author ?? "claude")),
      text: String(p.text ?? ""),
      round: Number.isFinite(p.round) ? p.round : null,
    };
  }
  if (type === "chat.revealed") {
    return { type: "revealed", seq, round: Number.isFinite(p.round) ? p.round : null };
  }
  if (type === "chat.delivered") {
    return {
      type: "delivered",
      seq,
      member: currentMember(String(p.member ?? "")),
      upto: Number.isFinite(p.upto_seq) ? p.upto_seq : 0,
    };
  }
  return null;
}

/**
 * Flatten a `GET /chat` answer (`ChatHistory`: `messages`, `progress`, `revealed` as separate
 * lists) into typed entries that `normalize` understands. Progress and reveals carry no `type`
 * in the history, so they are tagged here; a bare array of entries is passed through.
 */
export function historyEntries(body) {
  if (Array.isArray(body)) return body;
  if (!body || typeof body !== "object") return [];
  const out = [];
  for (const m of Array.isArray(body.messages) ? body.messages : []) {
    out.push({ ...m, type: "chat.message" });
  }
  for (const pr of Array.isArray(body.progress) ? body.progress : []) {
    out.push({ ...pr, type: "chat.progress" });
  }
  for (const round of Array.isArray(body.revealed) ? body.revealed : []) {
    if (Number.isFinite(round)) out.push({ type: "chat.revealed", payload: { round } });
  }
  return out;
}

/**
 * Read the whole chat history: follow `more` / `last_seq` until the kernel says there is no more.
 * `fetchPage(after)` returns one `GET /chat` answer; `onEntries(entries)` gets each page's
 * entries. There is deliberately no page cap (a cap would silently drop the middle of a long
 * history); the loop ends because the cursor must advance on every page, otherwise it stops.
 */
export async function readAllHistory(fetchPage, onEntries) {
  let after = 0;
  for (;;) {
    const body = await fetchPage(after);
    onEntries(historyEntries(body));
    if (!body?.more || !Number.isFinite(body.last_seq) || body.last_seq <= after) return;
    after = body.last_seq;
  }
}

/** Whether a system report is the morning brief (notified like an approval). */
export function isMorningBrief(item) {
  if (!item || item.type !== "message" || item.kind !== "report") return false;
  const status = String(item.report?.status ?? "");
  const source = String(item.report?.source_type ?? "");
  return (
    status === "morning" ||
    status === "brief" ||
    /morning|brief/i.test(source) || /早报|morning brief/i.test(item.text)
  );
}

/** The chat as a growing, de-duplicated list of records plus the reveal/delivery bookkeeping. */
export function createChatModel() {
  const items = [];
  const seen = new Set();
  const revealed = new Set();
  const delivered = {};
  let sorted = true;

  return {
    items,
    revealed,
    delivered,
    reset() {
      items.length = 0;
      seen.clear();
      revealed.clear();
      for (const k of Object.keys(delivered)) delete delivered[k];
      sorted = true;
    },
    /** Apply one envelope or history entry; returns the normalized record if it was new. */
    apply(entry) {
      const rec = normalize(entry);
      if (!rec) return null;
      if (rec.type === "revealed") {
        if (rec.round === null || revealed.has(rec.round)) return null;
        revealed.add(rec.round);
        return rec;
      }
      if (rec.type === "delivered") {
        delivered[rec.member] = Math.max(delivered[rec.member] || 0, rec.upto);
        return rec;
      }
      const key = rec.seq !== null ? `s${rec.seq}` : `i${rec.id}`;
      if (seen.has(key) || (rec.id && seen.has(`i${rec.id}`) && rec.type === "message")) {
        return null;
      }
      seen.add(key);
      if (rec.id && rec.type === "message") seen.add(`i${rec.id}`);
      if (items.length && rec.seq !== null && items[items.length - 1].seq > rec.seq) sorted = false;
      items.push(rec);
      if (!sorted) {
        items.sort((a, b) => (a.seq ?? 0) - (b.seq ?? 0));
        sorted = true;
      }
      return rec;
    },
    /** Authors that wrote progress in a round but have no final answer there yet. */
    typing() {
      const open = new Map();
      for (const it of items) {
        if (it.type === "progress") open.set(`${it.author}|${it.round}`, it.author);
        else if (it.type === "message" && it.kind === "message" && it.author !== "user") {
          open.delete(`${it.author}|${it.round}`);
        }
      }
      return new Set(open.values());
    },
  };
}

/**
 * Turn the model into display entries, in order:
 * `{type:"user"|"report", item}` and `{type:"brain", key, author, round, ts, parts}` where parts
 * are `{kind:"progress"|"notes"|"message"|"sealed", item}` of one author in one round.
 */
export function buildTimeline(model) {
  const out = [];
  let group = null;
  for (const it of model.items) {
    if (it.type === "message" && it.author === "user") {
      out.push({ type: "user", item: it });
      group = null;
    } else if (it.type === "message" && it.kind === "report") {
      out.push({ type: "report", item: it });
      group = null;
    } else {
      const sealed = it.type === "message" && it.sealed && !model.revealed.has(it.round);
      const kind = sealed ? "sealed" : it.type === "progress" ? "progress" : it.kind;
      if (!group || group.author !== it.author || group.round !== it.round) {
        group = {
          type: "brain",
          key: `b${it.seq ?? it.id}`,
          author: it.author,
          round: it.round,
          ts: it.ts,
          parts: [],
        };
        out.push(group);
      }
      group.parts.push({ kind, item: it });
    }
  }
  return out;
}

export { pickRecipient } from "./threads_model.js";
export {
  clickRecipient,
  effectiveRecipients,
  findMentions,
  mentionDeletion,
  sendFields,
  textRecipients,
} from "./recipients_model.js";
