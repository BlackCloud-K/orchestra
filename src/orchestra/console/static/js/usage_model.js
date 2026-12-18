// The "本项目消耗" page (QTA-09): ranges, colours and bar layout for `GET /usage`. Pure.

export const RANGES = [
  { key: "1d", label: "1天" },
  { key: "3d", label: "3天" },
  { key: "week", label: "本周" },
  { key: "all", label: "全部" },
];
export const DEFAULT_RANGE = "week";

const PALETTE = ["#4b57d1", "#1f883d", "#b7791f", "#0f7c78", "#a371f7", "#cf222e", "#2f6fdb", "#bf3989"];
const CHAT_COLOR = "#8c959f";
const COMMANDER_COLOR = "#b4542d";
const TITLE_COLOR = "#c9a227";

/** The names people know the vendors by (the usage and quota panels). */
export const VENDOR_NAMES = { claude: "Claude", codex: "Codex", agy: "Gemini" };

/** A stable colour per mission or task id, by its position in `order`; chat is its own grey. */
export function colorOf(segment, order) {
  if (segment.kind === "chat") return CHAT_COLOR;
  if (segment.kind === "commander") return COMMANDER_COLOR;
  if (segment.kind === "title") return TITLE_COLOR;
  const at = Math.max(0, order.indexOf(segment.key));
  return PALETTE[at % PALETTE.length];
}

function tokens(n) {
  return Number(n || 0).toLocaleString("en-US");
}

/** The hover text of one segment: its tokens first, then the estimate. */
export function segmentTitle(seg) {
  const pct = seg.quota_pct === null || seg.quota_pct === undefined ? "未统计" : `≈${seg.quota_pct.toFixed(1)}%`;
  const note = seg.kind === "title" ? " · AI 起名用的，不是对话" : "";
  return `${seg.label}：${tokens(seg.tokens)} token（输入 ${tokens(seg.input_tokens)}，其中缓存 ${tokens(seg.cached_tokens)}，输出 ${tokens(seg.output_tokens)}）· ${pct}${note}`;
}

/**
 * Bar layout for one vendor. The bar is always full: each segment is its share of the tokens in
 * the range. The weekly-quota estimate is only text in the headline, and only when the vendor's
 * token-to-percent conversion is known (Codex reads in whole points and agy's figure jitters, so
 * theirs may stay unknown; see docs/console-design.md).
 */
export function barLayout(vendor, order) {
  const segs = vendor.segments || [];
  const known = Boolean(vendor.quota_pct_known) && vendor.total_quota_pct !== null && vendor.total_quota_pct !== undefined;
  const total = segs.reduce((n, s) => n + s.tokens, 0) || 1;
  const items = segs.map((s) => ({
    key: s.key,
    label: s.label,
    color: colorOf(s, order),
    width: Math.max(0, Math.min(100, (s.tokens / total) * 100)),
    title: segmentTitle(s),
  }));
  const used = vendor.total_tokens ? `${tokens(vendor.total_tokens)} token` : "没有消耗";
  const headline = known && vendor.total_tokens ? `${used} · 周额度 ≈${vendor.total_quota_pct.toFixed(1)}%` : used;
  return { known, items, headline };
}

/** The note under a vendor when "本周" had to fall back to the last seven days. */
export function windowNote(vendor, range) {
  if (range === "week" && vendor.window_source === "last_7_days") {
    return "没有读到这个供应商的周额度重置时间，按最近 7 天计";
  }
  return null;
}

/** The note on the chat segment when brains answered before their tokens were recorded. */
export function chatNote(view) {
  if (view.chat_gap) return "聊天消耗：记录开始之前的回答未统计";
  if (!view.chat_measured_from) return "聊天消耗：尚未记录到（未统计）";
  return null;
}

/** Mission and task ids in the order the colours are handed out. */
export function colorOrder(view) {
  const keys = [];
  for (const v of view?.vendors || []) {
    for (const s of v.segments || []) if (!keys.includes(s.key)) keys.push(s.key);
  }
  return keys.sort();
}
