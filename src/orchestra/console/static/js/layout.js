// Draggable column edges and section dividers (T-074). The sizes and limits are in
// layout_model.js; this wires pointer, keyboard and double-click to them and keeps the sizes in
// prefs. The narrow-window drawer is left alone: no column handle, no stored width applied.

import {
  COLUMNS,
  PANEL_KEYS,
  PANEL_LIMITS,
  cleanHeights,
  dragWidth,
  effectiveWidths,
  keyStep,
  nextHeight,
  validWidth,
  withHeight,
} from "./layout_model.js";

const DRAWER_MAX = 899; // the CSS breakpoint below which the right column is a drawer
const WIDTH_KEY = "layout.widths";
const HEIGHT_KEY = "layout.heights";

function pointerDrag(handle, event, onMove, onDone) {
  event.preventDefault();
  handle.setPointerCapture?.(event.pointerId);
  handle.classList.add("dragging");
  document.body.classList.add("resizing");
  const move = (e) => onMove(e);
  const finish = () => {
    handle.classList.remove("dragging");
    document.body.classList.remove("resizing");
    handle.removeEventListener("pointermove", move);
    handle.removeEventListener("pointerup", finish);
    handle.removeEventListener("pointercancel", finish);
    onDone();
  };
  handle.addEventListener("pointermove", move);
  handle.addEventListener("pointerup", finish);
  handle.addEventListener("pointercancel", finish);
}

/** The two column edges. Returns `{ apply }` to re-fit after a window resize or collapse. */
export function setupColumns(prefs, app) {
  const stored = {
    threads: validWidth("threads", prefs.get(`${WIDTH_KEY}.threads`, null)),
    side: validWidth("side", prefs.get(`${WIDTH_KEY}.side`, null)),
  };
  const handles = {
    threads: document.getElementById("threads-resizer"),
    side: document.getElementById("side-resizer"),
  };
  const state = () => ({
    viewport: window.innerWidth,
    threadsCollapsed: app.classList.contains("threads-collapsed"),
    drawer: window.innerWidth <= DRAWER_MAX,
  });

  function apply() {
    const s = state();
    const widths = effectiveWidths(stored, s.viewport, s);
    if (stored.threads === null && stored.side === null) {
      app.style.removeProperty("--threads-w");
      app.style.removeProperty("--side-w");
    } else {
      app.style.setProperty("--threads-w", `${widths.threads}px`);
      app.style.setProperty("--side-w", `${widths.side}px`);
    }
    if (handles.threads) {
      handles.threads.hidden = s.threadsCollapsed;
      handles.threads.setAttribute("aria-valuenow", String(widths.threads));
    }
    if (handles.side) {
      handles.side.hidden = s.drawer;
      handles.side.setAttribute("aria-valuenow", String(widths.side));
    }
    return widths;
  }

  function set(which, width) {
    stored[which] = width;
    if (width === null) prefs.set(`${WIDTH_KEY}.${which}`, null);
    else prefs.set(`${WIDTH_KEY}.${which}`, width);
    apply();
  }

  for (const which of ["threads", "side"]) {
    const handle = handles[which];
    if (!handle) continue;
    const other = which === "threads" ? "side" : "threads";
    handle.setAttribute("aria-valuemin", String(COLUMNS[which].min));
    handle.setAttribute("aria-valuemax", String(COLUMNS[which].max));
    const sign = which === "threads" ? 1 : -1; // the right column grows when dragged left
    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      const s = state();
      const shown = effectiveWidths(stored, s.viewport, s);
      const startX = event.clientX;
      const start = shown[which];
      let last = start;
      pointerDrag(
        handle,
        event,
        (e) => {
          last = dragWidth(which, start, sign * (e.clientX - startX), shown[other], s.viewport);
          stored[which] = last;
          apply();
        },
        () => set(which, last),
      );
    });
    handle.addEventListener("dblclick", () => set(which, null));
    handle.addEventListener("keydown", (event) => {
      const step = keyStep(event.key, event.shiftKey, false);
      if (step === null) return;
      event.preventDefault();
      const s = state();
      const shown = effectiveWidths(stored, s.viewport, s);
      set(which, dragWidth(which, shown[which], sign * step, shown[other], s.viewport));
    });
  }
  window.addEventListener("resize", apply);
  apply();
  return { apply };
}

/** One divider under each section of the right column; sets the height of the section above. */
export function setupSections(prefs, side) {
  const stored = prefs.get(HEIGHT_KEY, {});
  let heights = cleanHeights(stored);
  // A height stored for a section that no longer exists (the old unattended one) is dropped.
  if (stored && typeof stored === "object" && Object.keys(stored).length !== Object.keys(heights).length) {
    prefs.set(HEIGHT_KEY, heights);
  }
  const sections = PANEL_KEYS.map((key) => side.querySelector(`.panel[data-panel="${key}"]`)).filter(Boolean);

  function paint(section) {
    const key = section.dataset.panel;
    const handle = section.querySelector(":scope > .panel-resizer");
    const height = heights[key] ?? null;
    section.classList.toggle("sized", height !== null);
    if (height === null) section.style.removeProperty("--panel-h");
    else section.style.setProperty("--panel-h", `${height}px`);
    if (handle) {
      handle.setAttribute("aria-valuenow", String(height ?? bodyHeight(section)));
    }
  }
  const bodyHeight = (section) => Math.round(section.querySelector(":scope > .panel-body")?.offsetHeight || 0);
  /** The body's height with everything shown: the most a drag may give it. */
  function contentHeight(section) {
    section.classList.add("measuring");
    const full = bodyHeight(section);
    section.classList.remove("measuring");
    return Math.max(PANEL_LIMITS.min, full);
  }
  const fit = (section, height) => Math.min(height, contentHeight(section));

  function set(section, height) {
    heights = withHeight(heights, section.dataset.panel, height);
    prefs.set(HEIGHT_KEY, heights);
    paint(section);
  }

  for (const section of sections) {
    const handle = document.createElement("div");
    handle.className = "panel-resizer";
    handle.setAttribute("role", "separator");
    handle.setAttribute("aria-orientation", "horizontal");
    handle.setAttribute("aria-label", "拖动调整这一节的高度；双击恢复默认");
    handle.setAttribute("aria-valuemin", String(PANEL_LIMITS.min));
    handle.setAttribute("aria-valuemax", String(PANEL_LIMITS.max));
    handle.tabIndex = 0;
    handle.title = "拖动调整高度，双击恢复默认";
    section.appendChild(handle);
    handle.addEventListener("pointerdown", (event) => {
      if (event.button !== 0) return;
      const startY = event.clientY;
      const start = bodyHeight(section);
      const most = contentHeight(section);
      let last = start;
      pointerDrag(
        handle,
        event,
        (e) => {
          last = Math.min(nextHeight(start, e.clientY - startY), most);
          heights = withHeight(heights, section.dataset.panel, last);
          paint(section);
        },
        () => set(section, last),
      );
    });
    handle.addEventListener("dblclick", () => set(section, null));
    handle.addEventListener("focus", () => paint(section));
    handle.addEventListener("keydown", (event) => {
      const step = keyStep(event.key, event.shiftKey, true);
      if (step === null) return;
      event.preventDefault();
      set(section, fit(section, nextHeight(bodyHeight(section), step)));
    });
    paint(section);
  }
  return { sections };
}
