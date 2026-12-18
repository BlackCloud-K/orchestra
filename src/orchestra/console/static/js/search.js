// Ctrl+F search of the open conversation (T-075). It reads the rendered messages and never
// changes them: matches are marked with the CSS Custom Highlight API (`CSS.highlights`), so the
// Markdown, formulas and code highlighting stay as they were rendered. Without that API it only
// jumps to the match. A match inside a folded part (work notes, a report's detail) unfolds it.

import { findMatches, isSearchKey, keepIndex, stepIndex, summaryText } from "./search_model.js";

const HIT = "search-hit";
const CURRENT = "search-current";
const SKIPPED = "SCRIPT, STYLE, .katex-mathml";

function highlights() {
  try {
    return typeof CSS !== "undefined" && CSS.highlights && typeof Highlight === "function" ? CSS.highlights : null;
  } catch {
    return null;
  }
}

/** Every text node under `root` that is part of what the user reads (not formula duplicates). */
function textNodes(root) {
  const out = [];
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode: (node) => (node.parentElement?.closest(SKIPPED) ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT),
  });
  for (let node = walker.nextNode(); node; node = walker.nextNode()) out.push(node);
  return out;
}

/** Unfold what hides `node`: closed `<details>` and a report's hidden detail. */
function reveal(node) {
  for (let el = node.parentElement; el; el = el.parentElement) {
    if (el.tagName === "DETAILS" && !el.open) el.open = true;
    if (el.classList?.contains("report-detail") && el.hidden) el.hidden = false;
  }
}

/**
 * `els`: `{ root, bar, input, count, prev, next, close }` (the messages container and the bar's
 * parts); `ready()` runs before each search (fills lazily rendered report details);
 * `focusComposer()` gets the focus back when the bar closes.
 */
export function createSearch(els, { ready = () => {}, focusComposer = () => {} } = {}) {
  let ranges = [];
  let at = -1;
  let open = false;

  function paint() {
    els.count.textContent = summaryText(at, ranges.length, els.input.value);
    els.bar.classList.toggle("none", ranges.length === 0 && Boolean(els.input.value));
    const api = highlights();
    if (!api) return;
    api.delete(HIT);
    api.delete(CURRENT);
    if (!ranges.length) return;
    api.set(HIT, new Highlight(...ranges.filter((_, i) => i !== at)));
    if (at >= 0) api.set(CURRENT, new Highlight(ranges[at]));
  }

  function collect() {
    ranges = [];
    const query = els.input.value;
    if (!open || !query) return;
    ready();
    for (const node of textNodes(els.root)) {
      for (const m of findMatches(node.data, query)) {
        const range = document.createRange();
        range.setStart(node, m.start);
        range.setEnd(node, m.end);
        ranges.push(range);
      }
    }
  }

  function show() {
    const range = ranges[at];
    if (!range) return;
    reveal(range.startContainer);
    range.startContainer.parentElement?.scrollIntoView({ block: "center" });
  }

  /** Look again (the query changed, or messages arrived); `jump` goes to the first match. */
  function run(jump) {
    const previous = at;
    collect();
    at = jump ? stepIndex(-1, ranges.length, 1) : keepIndex(previous, ranges.length);
    paint();
    if (jump) show();
  }

  function step(direction) {
    if (!ranges.length) return;
    at = stepIndex(at, ranges.length, direction);
    paint();
    show();
  }

  function openBar() {
    open = true;
    els.bar.hidden = false;
    els.input.focus();
    els.input.select();
    if (els.input.value) run(true);
  }

  function closeBar() {
    if (!open) return;
    open = false;
    els.bar.hidden = true;
    ranges = [];
    at = -1;
    paint();
    focusComposer();
  }

  els.input.addEventListener("input", () => run(true));
  els.input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      event.preventDefault();
      step(event.shiftKey ? -1 : 1);
    } else if (event.key === "Escape") {
      event.preventDefault();
      closeBar();
    }
  });
  els.next.addEventListener("click", () => step(1));
  els.prev.addEventListener("click", () => step(-1));
  els.close.addEventListener("click", closeBar);
  // The browser's own find bar is replaced, also when the focus is in the message box.
  document.addEventListener(
    "keydown",
    (event) => {
      if (!isSearchKey(event)) return;
      event.preventDefault();
      event.stopPropagation();
      openBar();
    },
    true,
  );

  return {
    /** The messages changed: find again, keeping the position. */
    refresh() {
      if (open && els.input.value) run(false);
    },
    /** The conversation changed: nothing of the old one is left to match. */
    reset() {
      ranges = [];
      at = -1;
      if (open) run(false);
      else paint();
    },
    open: openBar,
    close: closeBar,
    isOpen: () => open,
  };
}
