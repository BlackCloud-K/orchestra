// The work-order column (CON-04): filter classes, sorting and the two-line summary. Pure.

export const FILTERS = [
  { key: "all", label: "全部" },
  { key: "running", label: "进行中" },
  { key: "queued", label: "排队" },
  { key: "done", label: "已完成" },
  { key: "cancelled", label: "已取消" },
  { key: "attention", label: "需处理" },
];

const RUNNING = new Set(["dispatched", "accepted", "running", "verifying", "reported"]);
const QUEUED = new Set(["submitted", "queued", "waiting_deps", "ready", "paused_quota"]);
// Needs a person or the commander: the work stopped and will not go on by itself.
const ATTENTION = new Set(["interrupted", "failed", "rejected", "blocked"]);

/**
 * The one class a work order belongs to. Interrupted, failed, rejected and blocked orders (and
 * verified ones whose merge conflicted) are "需处理"; "已通过" and merged ones are done.
 */
export function classOf(task) {
  const status = String(task.status);
  if (status === "cancelled") return "cancelled";
  if (ATTENTION.has(status) || task.integration === "conflict") return "attention";
  if (status === "verified") return "done";
  if (RUNNING.has(status)) return "running";
  if (QUEUED.has(status)) return "queued";
  return "attention"; // an unknown status is better looked at than hidden
}

/** `{all, running, queued, done, cancelled, attention}` counts. */
export function countByClass(tasks) {
  const counts = { all: 0, running: 0, queued: 0, done: 0, cancelled: 0, attention: 0 };
  for (const t of tasks || []) {
    counts.all += 1;
    counts[classOf(t)] += 1;
  }
  return counts;
}

export function filterOrders(tasks, filter) {
  if (!filter || filter === "all") return [...(tasks || [])];
  return (tasks || []).filter((t) => classOf(t) === filter);
}

/** Sort by order number: "desc" (default) puts the biggest number first. */
export function sortOrders(tasks, dir = "desc") {
  const sign = dir === "asc" ? 1 : -1;
  const num = (t) => Number(String(t.id).replace(/\D/g, "")) || 0;
  return [...(tasks || [])].sort((a, b) => sign * (num(a) - num(b)));
}

const TIER_ORDER = { low: 0, mid: 1, high: 2 };

/**
 * The second line: before dispatch the constraints ("claude · 上限 low", "未指定执行器");
 * after, what actually runs ("claude haiku · medium"). `detail` is the loaded task document
 * (its `spec.routing` may also hold `max_tier`); a field that is missing is simply left out.
 */
export function modelLine(task, detail) {
  if (task.vendor) {
    const who = [task.vendor, task.model].filter(Boolean).join(" ");
    return task.effort ? `${who} · ${task.effort}` : who;
  }
  const routing = detail?.spec?.routing || {};
  const pin = task.pin_vendor || routing.pin_vendor || null;
  const minTier = task.min_tier || routing.min_tier || null;
  const maxTier = task.max_tier || routing.max_tier || null;
  const bits = [pin || "未指定执行器"];
  if (minTier && !(maxTier && TIER_ORDER[minTier] > TIER_ORDER[maxTier])) bits.push(`下限 ${minTier}`);
  if (maxTier) bits.push(`上限 ${maxTier}`);
  return bits.join(" · ");
}

/**
 * "谨慎模型：<模型>，依据：<用户的话>" for an order that pins a cautious model with the user's
 * confirmation (T-076), else `null`. `detail` is the loaded order (`spec.routing`).
 */
export function cautiousLine(task, detail) {
  const routing = detail?.spec?.routing || {};
  const model = task.pin_model || routing.pin_model || null;
  const reason = task.cautious_reason || routing.cautious_reason || null;
  const confirmed = task.confirm_cautious || routing.confirm_cautious || false;
  if (!model || !confirmed || !reason) return null;
  return `谨慎模型：${model}，依据：${reason}`;
}

/** The latest reason, one line (`null` when there is none). */
export function reasonLine(task) {
  const text = task.reason || task.end_reason || task.deferred_reason || null;
  return text ? String(text) : null;
}

/** The small labels on a card: the mission when no mission is selected. */
export function orderTags(task, selectedMission) {
  if (selectedMission) return [];
  return task.mission ? [task.mission] : [];
}

/** Only a cancelled order is shown faded; merged ones on an old decision keep their colours. */
export function isFaded(task) {
  return String(task.status) === "cancelled";
}

/**
 * The small "旧决策" label of an order whose source decision was superseded (it was still carried
 * out as agreed): `{ label, title }`, or `null`. `detail` (the loaded order) names the decision.
 */
export function oldDecisionTag(task, detail) {
  if (!task.superseded) return null;
  const ref = detail?.spec?.from_decision;
  const which = ref?.id ? `${ref.id} 的第 ${ref.version} 版` : "一份后来被替换的决策";
  return { label: "旧决策", title: `这张工单基于${which}；该决策之后有了新版本，工单仍按规定做完。` };
}
