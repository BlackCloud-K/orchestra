// Pure logic of the personal console (T-095): labels, filtering, the cancel states, the model
// directory and the reconnect delay. No DOM and no network, so it runs under node.

export const STATUS_LABELS = {
  queued: "排队中",
  running: "运行中",
  succeeded: "成功",
  partial: "部分完成",
  failed: "失败",
  cancelled: "已取消",
  interrupted: "已中断",
};

const FINISHED = new Set(["succeeded", "partial", "failed", "cancelled", "interrupted"]);

/** The status filters: everything, the unfinished ones, then each status. */
export const STATUS_FILTERS = [
  ["all", "全部"],
  ["active", "进行中"],
  ["succeeded", "成功"],
  ["partial", "部分完成"],
  ["failed", "失败"],
  ["cancelled", "已取消"],
  ["interrupted", "已中断"],
];

const VENDOR_LABELS = { claude: "Claude", codex: "Codex", agy: "Gemini" };
const ENTRY_LABELS = { cli: "终端", mcp: "MCP", console: "Console" };

export const POOL_STATE_LABELS = {
  fresh: "最新",
  stale: "已过期",
  exhausted: "已耗尽",
  paused: "已暂停",
  unknown: "未知",
};

export const STOPPED_NOTE = "已请求停止，等接手方确认停止后显示“已取消”。已写入的文件不会被删除。";
export const CANCELLED_NOTE = "已取消。已写入的文件不会被删除。";
export const INTERRUPTED_NOTE = "个人服务在它运行时停止，结果未知，不会重新派发。";

export function isFinished(status) {
  return FINISHED.has(status);
}

export function vendorLabel(vendor) {
  return VENDOR_LABELS[vendor] || String(vendor || "");
}

export function entryLabel(entry) {
  return ENTRY_LABELS[entry] || String(entry || "");
}

/** The pill class of a status: blue running, amber waiting, green done, red failed. */
export function statusTone(status) {
  if (status === "running") return "running";
  if (status === "queued") return "waiting";
  if (status === "succeeded") return "done";
  if (status === "failed" || status === "partial" || status === "interrupted") return "failed";
  return "idle";
}

/**
 * How one request is shown: a running one whose stop was asked for reads "已请求停止" until the
 * service reports it `cancelled` (the stop is confirmed), never "已取消" before that.
 */
export function statusView(status, stopRequested = false) {
  if (status === "running" && stopRequested) {
    return { label: "已请求停止", tone: "waiting", note: STOPPED_NOTE };
  }
  const note =
    status === "cancelled" ? CANCELLED_NOTE : status === "interrupted" ? INTERRUPTED_NOTE : "";
  return { label: STATUS_LABELS[status] || String(status || ""), tone: statusTone(status), note };
}

/** Whether a cancel may still be asked for: queued, or running without a stop asked yet. */
export function canCancel(status, stopRequested = false) {
  return status === "queued" || (status === "running" && !stopRequested);
}

/** The requests that pass `filter` ("all", "active" or one status), newest first. */
export function filterAsks(items, filter) {
  const list = Array.isArray(items) ? items : [];
  const kept = list.filter((item) => {
    if (!filter || filter === "all") return true;
    if (filter === "active") return !isFinished(item.status);
    return item.status === filter;
  });
  return sortNewestFirst(kept);
}

function idNumber(id) {
  const match = /^Q-(\d+)$/.exec(String(id || ""));
  return match ? Number(match[1]) : -1;
}

/** Newest first: by acceptance time, then by id. */
export function sortNewestFirst(items) {
  return [...items].sort((a, b) => {
    const ta = Date.parse(a.accepted_at || "") || 0;
    const tb = Date.parse(b.accepted_at || "") || 0;
    if (ta !== tb) return tb - ta;
    return idNumber(b.id) - idNumber(a.id);
  });
}

/** How many requests each filter would show. */
export function filterCounts(items) {
  const counts = { all: 0, active: 0 };
  for (const item of Array.isArray(items) ? items : []) {
    counts.all += 1;
    if (!isFinished(item.status)) counts.active += 1;
    counts[item.status] = (counts[item.status] || 0) + 1;
  }
  return counts;
}

/** The model of a list line: what the vendor ran if known, else the resolved, else the named. */
export function modelText(report) {
  const m = report || {};
  return m.observed || m.resolved || m.requested || "厂商默认";
}

/** The three models of a request (COOP-23); unknown says so, it is never guessed. */
export function modelRows(report) {
  const m = report || {};
  return [
    ["请求的型号", m.requested || "未指定"],
    ["配置解析的型号", m.resolved || "未指定（用厂商默认）"],
    ["厂商报告的型号", m.observed || "未知"],
  ];
}

function pad(n) {
  return String(n).padStart(2, "0");
}

/** "HH:MM" today, else "MM-DD HH:MM" (local time); empty when missing. */
export function formatTime(iso, now = new Date()) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const time = `${pad(d.getHours())}:${pad(d.getMinutes())}`;
  const today =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  return today ? time : `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${time}`;
}

/** A duration in seconds as "2 天 3 小时", "4 小时 5 分钟", "6 分钟" or "40 秒". */
export function formatDuration(seconds) {
  const s = Math.max(0, Math.floor(Number(seconds) || 0));
  const days = Math.floor(s / 86400);
  const hours = Math.floor((s % 86400) / 3600);
  const minutes = Math.floor((s % 3600) / 60);
  if (days > 0) return `${days} 天 ${hours} 小时`;
  if (hours > 0) return `${hours} 小时 ${minutes} 分钟`;
  if (minutes > 0) return `${minutes} 分钟`;
  return `${s} 秒`;
}

/**
 * Update the set of ids whose stop was asked for: ids the details report as requested join,
 * ids that finished (or vanished) leave. Returns a new set.
 */
export function reconcileStops(stopped, items, details = []) {
  const byId = new Map((Array.isArray(items) ? items : []).map((i) => [i.id, i.status]));
  const next = new Set();
  for (const id of stopped || []) {
    const status = byId.get(id);
    if (status !== undefined && !isFinished(status)) next.add(id);
  }
  for (const d of details) {
    const id = d?.summary?.id;
    if (!id) continue;
    if (d.cancel_requested && !isFinished(d.item?.status)) next.add(id);
    else next.delete(id);
  }
  return next;
}

/** One quota pool as shown: state, the windows with what is left, where the numbers come from. */
export function poolView(pool, now = new Date()) {
  if (!pool) return { state: "unknown", label: POOL_STATE_LABELS.unknown, windows: [], source: "", sampled: "" };
  const windows = (pool.windows || []).map((w) => {
    const left = Math.max(0, Math.min(100, Number(w.remaining_percent) || 0));
    return {
      name: w.name,
      remaining: left,
      text: `剩 ${Math.round(left)}%`,
      level: left <= 0 ? "empty" : left < 20 ? "low" : "ok",
      resets: w.resets_at ? `${formatTime(w.resets_at, now)} 重置` : "重置时间未知",
    };
  });
  return {
    state: pool.state,
    label: POOL_STATE_LABELS[pool.state] || String(pool.state || ""),
    windows,
    source: pool.estimated ? `${pool.source}（估算）` : pool.source || "",
    sampled: pool.sampled_at ? `读取于 ${formatTime(pool.sampled_at, now)}` : "从未读取",
    paused: pool.paused_until ? `暂停到 ${formatTime(pool.paused_until, now)}` : "",
  };
}

/**
 * What setting `model` as its vendor's default needs: a cautious (costly) model asks the user
 * first (`confirm` is the question), and only their yes sends `confirm_cautious`.
 */
export function defaultRequest(vendor, model) {
  const body = { model: model.key, confirm_cautious: false };
  if (!model.cautious) return { body, confirm: null };
  return {
    body: { ...body, confirm_cautious: true },
    confirm: `${model.key} 是谨慎型号（费用高），不会被自动选中。确认把它设为 ${vendorLabel(vendor)} 的默认型号吗？`,
  };
}

/** The question before stopping the service: the requests still running are named. */
export function stopQuestion(running) {
  const list = Array.isArray(running) ? running : [];
  if (!list.length) return "停止个人服务？现在没有运行中的项。之后需要用 orchestra service start 重新启动。";
  const lines = list.map((r) => `${r.id}（${vendorLabel(r.target)}，${STATUS_LABELS[r.status] || r.status}）`);
  return (
    `还有 ${list.length} 项在运行：\n${lines.join("\n")}\n\n` +
    "停止后它们会结束，下次启动时记为“已中断”，不会重新派发；已写入的文件不会被删除。确认停止？"
  );
}

/** Whether two lists of running requests name the same ids. */
export function sameRunning(a, b) {
  const ids = (list) => (Array.isArray(list) ? list.map((r) => r.id).sort().join(",") : "");
  return ids(a) === ids(b);
}

/** The delay before the next poll: steady while connected, backing off after failures. */
export function nextPollDelay(failures, base = 3000) {
  if (!failures) return base;
  return Math.min(30000, base * 2 ** Math.min(failures, 4));
}

/** The connection indicator. */
export function connectionView({ connected, failures = 0, stopping = false }) {
  if (stopping) return { dot: "syncing", text: "正在停止" };
  if (connected) return { dot: "live", text: "已连接" };
  if (failures > 0) return { dot: "down", text: "断开 · 重试中" };
  return { dot: "syncing", text: "连接中" };
}
