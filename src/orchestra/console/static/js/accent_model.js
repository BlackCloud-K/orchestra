// The console's accent colors (T-081): names, validation, the favicon of each, and the desktop
// notice. Pure logic: the page applies the result (data-accent on <html>, the <link rel="icon">).

/** The five accents, default first. `key` is stored in prefs and set as `data-accent`. */
export const ACCENTS = [
  { key: "ultramarine", label: "群青" },
  { key: "indigo", label: "靛蓝" },
  { key: "navy", label: "藏青" },
  { key: "violet", label: "蓝紫" },
  { key: "ink", label: "墨黑" },
];

export const DEFAULT_ACCENT = "ultramarine";

/** True for one of the five accent names. */
export function isAccent(value) {
  return typeof value === "string" && ACCENTS.some((a) => a.key === value);
}

/** The accent for any stored value; unknown values give the default. */
export function normalizeAccent(value) {
  return isAccent(value) ? value : DEFAULT_ACCENT;
}

/** The Chinese name shown next to a swatch. */
export function accentLabel(value) {
  return ACCENTS.find((a) => a.key === normalizeAccent(value)).label;
}

/** Path (relative to the page) of the tab icon for an accent. */
export function faviconFor(value) {
  return `brand/favicon-${normalizeAccent(value)}.svg`;
}

/**
 * Tell the desktop shell the accent changed so it can swap the tray, window and taskbar icons.
 * `bridge` is `window.pywebview?.api`; outside the desktop app (no bridge) nothing is called.
 * Returns true when the shell was told. A failing bridge never reaches the page.
 */
export function notifyDesktopAccent(bridge, value) {
  if (!bridge || typeof bridge.set_accent !== "function") return false;
  try {
    Promise.resolve(bridge.set_accent(normalizeAccent(value))).catch(() => {});
    return true;
  } catch {
    return false;
  }
}

/** The accent after an arrow key in the picker (wraps); other keys give `null`. */
export function nextAccent(current, key) {
  const index = ACCENTS.findIndex((a) => a.key === normalizeAccent(current));
  const step = { ArrowDown: 1, ArrowRight: 1, ArrowUp: -1, ArrowLeft: -1 }[key];
  if (step === undefined) return null;
  return ACCENTS[(index + step + ACCENTS.length) % ACCENTS.length].key;
}

/**
 * Whether the large "connecting to the kernel" loader shows in the chat area: from page start
 * until the console first reaches the kernel, or until reaching it has failed (the banner and the
 * connection state take over then).
 */
export function connectingVisible({ everLive, failed }) {
  return !everLive && !failed;
}
