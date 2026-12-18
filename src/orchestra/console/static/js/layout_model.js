// Resizable columns and side sections (T-074). Pure: sizes, limits and keyboard steps; the DOM
// wiring is in layout.js. Sizes live in prefs, so a window that is too small shrinks what is
// shown, never what is remembered.

export const CHAT_MIN = 480;
export const COLLAPSED_THREADS = 52;
export const COLUMNS = {
  threads: { min: 180, max: 360, def: 240 },
  side: { min: 280, max: 560, def: 344 },
};
export const PANEL_LIMITS = { min: 72, max: 900, step: 16, bigStep: 64 };
export const PANEL_KEYS = ["missions", "orders", "quota"];

export function clamp(value, min, max) {
  return Math.min(Math.max(value, min), Math.max(min, max));
}

/** A stored column width if it is a usable number, else `null` (the default applies). */
export function validWidth(which, value) {
  const limit = COLUMNS[which];
  return limit && Number.isFinite(value) && value >= limit.min && value <= limit.max ? value : null;
}

/**
 * The widths to show: the stored ones (`null` = default) limited by the window so the chat keeps
 * `CHAT_MIN`. Collapsed conversation list: a fixed strip. Drawer mode (narrow window): the right
 * column takes no room and its width is ignored.
 */
export function effectiveWidths(stored, viewport, { threadsCollapsed = false, drawer = false } = {}) {
  const want = (which) => clamp(stored?.[which] ?? COLUMNS[which].def, COLUMNS[which].min, COLUMNS[which].max);
  let threads = threadsCollapsed ? COLLAPSED_THREADS : want("threads");
  let side = drawer ? 0 : want("side");
  let over = threads + side + CHAT_MIN - viewport;
  if (over > 0 && !drawer) {
    const cut = Math.min(over, side - COLUMNS.side.min);
    side -= cut;
    over -= cut;
  }
  if (over > 0 && !threadsCollapsed) threads -= Math.min(over, threads - COLUMNS.threads.min);
  return { threads, side };
}

/**
 * The width a drag gives `which` ("threads" | "side"): `start` plus `delta` (already signed so
 * that growing is positive), within the limits and leaving the chat its minimum next to the other
 * column (`other` is that column's current width).
 */
export function dragWidth(which, start, delta, other, viewport) {
  const limit = COLUMNS[which];
  return clamp(start + delta, limit.min, Math.min(limit.max, viewport - CHAT_MIN - other));
}

/** Arrow-key step for a separator: `Left/Right` for columns, `Up/Down` for sections. */
export function keyStep(key, shift, vertical) {
  const big = shift ? PANEL_LIMITS.bigStep : PANEL_LIMITS.step;
  if (vertical) return key === "ArrowDown" ? big : key === "ArrowUp" ? -big : null;
  return key === "ArrowRight" ? big : key === "ArrowLeft" ? -big : null;
}

/** A stored section height if usable, else `null` (the section sizes itself). */
export function validHeight(value) {
  return Number.isFinite(value) && value >= PANEL_LIMITS.min && value <= PANEL_LIMITS.max ? value : null;
}

/** The section height after a drag or key step, kept within the limits. */
export function nextHeight(current, delta) {
  return clamp(Math.round(current + delta), PANEL_LIMITS.min, PANEL_LIMITS.max);
}

/** Stored section heights without the unusable entries: `{ missions: 180, ... }`. */
export function cleanHeights(raw) {
  const out = {};
  if (!raw || typeof raw !== "object") return out;
  for (const key of PANEL_KEYS) {
    const height = validHeight(raw[key]);
    if (height !== null) out[key] = height;
  }
  return out;
}

/** The heights with one section set (`height` null clears it: back to the default). */
export function withHeight(heights, key, height) {
  const next = { ...heights };
  if (height === null) delete next[key];
  else next[key] = nextHeight(height, 0);
  return next;
}
