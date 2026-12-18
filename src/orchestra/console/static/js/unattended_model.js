// The unattended run as the console shows it (T-056): the state label, which buttons exist,
// the budget input check, and the plan and budget cards' content. Pure; the kernel's
// `GET /status` `unattended` view is the only source and the kernel judges every request.

export const BUDGET_MIN = 0;
export const BUDGET_MAX = 50;

export const STATE_LABELS = {
  none: "未计划",
  pending: "待批准",
  approved: "已批准待开始",
  running: "运行中",
  ended: "已结束",
};

const END_REASON_LABELS = {
  expired: "到了结束时间",
  requested: "提前结束",
  budget_exhausted: "预算用完",
  plan_complete: "计划完成",
};

/** `"none" | "pending" | "approved" | "running" | "ended"` for a status `unattended` view. */
export function runState(view) {
  if (!view) return "none";
  if (view.status === "active") return "running";
  if (view.status === "ended") return "ended";
  return view.approved ? "approved" : "pending";
}

function pad(n) {
  return String(n).padStart(2, "0");
}

/** "MM-DD HH:MM" in local time; empty for a missing or invalid value. */
export function endsText(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

/** "MM-DD HH:MM" in local time for the kernel's own clock, with its zone ("UTC+08:00"). */
export function kernelNowText(iso) {
  const text = endsText(iso);
  if (!text) return "";
  const offset = -new Date(iso).getTimezoneOffset();
  const sign = offset < 0 ? "-" : "+";
  const abs = Math.abs(offset);
  return `${text} (UTC${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)})`;
}

/** "20%" for a budget; whole numbers lose the decimal point. */
export function budgetText(pct) {
  const n = Number(pct);
  return Number.isFinite(n) ? `${Number.isInteger(n) ? n : n.toFixed(1)}%` : "";
}

/** A budget typed by the user: a whole number from 0 to 50, or null when it is not one. */
export function parseBudget(text) {
  const raw = String(text ?? "").trim();
  if (!/^\d+$/.test(raw)) return null;
  const value = Number(raw);
  return value >= BUDGET_MIN && value <= BUDGET_MAX ? value : null;
}

const BUDGET_REASON = "用户在控制台修改";

/** The request body for "修改预算", or an error line saying what to fix. */
export function budgetRequest(text) {
  const value = parseBudget(text);
  if (value === null) return { error: `预算要填 ${BUDGET_MIN} 到 ${BUDGET_MAX} 之间的整数` };
  return { op: "budget", budget_pct: value, reason: BUDGET_REASON };
}

function deferredRows(view) {
  const list = Array.isArray(view.deferred) ? view.deferred : [];
  return list.map((d) => ({
    at: endsText(d.at),
    subject: d.subject || d.task || "",
    reason: d.reason || "",
  }));
}

/** The end of a run: "N minutes after approval" for a plan written as a duration (T-064). */
function endsFrom(view) {
  if (view.duration_minutes) return `批准后 ${view.duration_minutes} 分钟`;
  return endsText(view.ends_at);
}

/**
 * What the panel shows. `buttons` lists only the buttons that exist in this state:
 * `start` (approved, not started), `end` (running), `budget` (running or approved).
 * `deferred` is the list of things put off (rows) while running, and `summary` after the end.
 */
export function panelModel(view, kernelNow = null) {
  const state = runState(view);
  if (state === "none") {
    return { state, label: STATE_LABELS.none, facts: [], buttons: [], deferred: null, summary: "" };
  }
  const drafts = Array.isArray(view.drafts) ? view.drafts : [];
  const count = drafts.length ? drafts.length : (view.ticket_count ?? (view.tickets || []).length);
  const facts = [`工单 ${count} 个`, `预算 ${budgetText(view.budget_pct)}`, `结束 ${endsFrom(view)}`];
  const now = kernelNowText(kernelNow);
  if (now) facts.push(`内核现在 ${now}`);
  const rows = deferredRows(view);
  if (state === "running" || state === "ended") facts.push(`搁置 ${rows.length} 条`);
  const buttons = [];
  // A plan with drafts starts by itself when the card is approved (T-060); only a plan of
  // older logs still waits for "start".
  if (state === "approved" && drafts.length === 0) buttons.push("start");
  if (state === "running") buttons.push("end");
  if (state === "running" || state === "approved") buttons.push("budget");
  let summary = "";
  if (state === "ended") {
    const reason = END_REASON_LABELS[view.end_reason];
    summary = `早报已发到聊天里：搁置 ${rows.length} 条${reason ? `，结束原因：${reason}` : ""}`;
  }
  return {
    state,
    label: STATE_LABELS[state],
    facts,
    buttons,
    deferred: state === "running" ? rows : null,
    summary,
  };
}

/**
 * The night plan card's parts, from the run the card belongs to; null when unknown: one line
 * per draft (title, executor) for a tick box, the budget, the end time and the kernel's clock.
 * No long text: the commander explained the plan in the conversation (T-060).
 */
export function planCard(approval, view, kernelNow = null) {
  if (!view || view.approval !== approval.id) return null;
  return {
    drafts: (Array.isArray(view.drafts) ? view.drafts : []).map((d) => ({
      index: d.index,
      title: d.title,
      vendor: d.vendor || "",
    })),
    tickets: [...(view.tickets || [])],
    budget: budgetText(view.budget_pct),
    endsAt: endsFrom(view),
    now: kernelNowText(kernelNow),
  };
}

/** The positions to send as `selected`: the ticked drafts, in plan order. */
export function selectedDrafts(plan, ticked) {
  return plan.drafts.map((d) => d.index).filter((i) => ticked.has(i));
}
