// Search in the open conversation (T-075). Pure: no DOM, so it runs under node.

/** Every non-overlapping, case-insensitive occurrence of `query` in `text`: `{ start, end }`. */
export function findMatches(text, query) {
  const needle = String(query ?? "").toLowerCase();
  if (!needle) return [];
  const hay = String(text ?? "").toLowerCase();
  const out = [];
  for (let at = hay.indexOf(needle); at !== -1; at = hay.indexOf(needle, at + needle.length)) {
    out.push({ start: at, end: at + needle.length });
  }
  return out;
}

/** The next match index, wrapping around; `-1` when there is none. `direction`: 1 or -1. */
export function stepIndex(current, total, direction) {
  if (total <= 0) return -1;
  if (current < 0 || current >= total) return direction < 0 ? total - 1 : 0;
  return (current + direction + total) % total;
}

/** "第 3 处 / 共 12 处", "没有结果" for a query without matches, "" for an empty query. */
export function summaryText(current, total, query) {
  if (!String(query ?? "")) return "";
  if (total <= 0) return "没有结果";
  return `第 ${current + 1} 处 / 共 ${total} 处`;
}

/**
 * Where the current match goes after the matches were looked for again (new messages arrived):
 * the same position when it still exists, else the last one; `-1` without matches.
 */
export function keepIndex(previous, total) {
  if (total <= 0) return -1;
  return previous < 0 ? 0 : Math.min(previous, total - 1);
}

/** Whether a key press asks for the conversation search (Ctrl+F, or Cmd+F on a Mac). */
export function isSearchKey(event) {
  return Boolean((event.ctrlKey || event.metaKey) && !event.altKey && String(event.key).toLowerCase() === "f");
}
