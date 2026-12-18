// The only place where HTML strings enter the page. `render.js` (WP4.3) turns Markdown into
// sanitized HTML; when it is unavailable every text goes in through `textContent`.

let renderer = null;
let loading = null;

/** Load render.js once. Never rejects: a failure leaves the plain-text fallback in place. */
export function loadRenderer() {
  if (!loading) {
    loading = import("../render.js")
      .then((mod) => {
        if (typeof mod.renderMarkdown === "function" && librariesPresent()) {
          renderer = mod;
          addStylesheet("render.css");
        }
        return renderer !== null;
      })
      .catch(() => false);
  }
  return loading;
}

/** The five libraries render.js needs are plain `<script>` globals (see index.html). */
function librariesPresent() {
  const g = globalThis;
  return (
    typeof g.markdownit === "function" &&
    Boolean(g.DOMPurify) &&
    typeof g.DOMPurify.sanitize === "function"
  );
}

function addStylesheet(href) {
  const link = document.createElement("link");
  link.rel = "stylesheet";
  link.href = href;
  document.head.appendChild(link);
}

export function hasRenderer() {
  return renderer !== null;
}

/**
 * Show `text` in `node`: rendered Markdown when render.js is loaded, else escaped plain text.
 * `fetchBlob(path)` serves images that the sanitized output marks for hydration.
 */
export function setRich(node, text, fetchBlob) {
  const source = String(text ?? "");
  if (!renderer) {
    node.textContent = source;
    return;
  }
  let html;
  try {
    html = renderer.renderMarkdown(source);
  } catch {
    node.textContent = source;
    return;
  }
  node.innerHTML = html; // sanitized by renderMarkdown
  if (typeof renderer.hydrateImages === "function" && fetchBlob) {
    try {
      Promise.resolve(renderer.hydrateImages(node, fetchBlob)).catch(() => {});
    } catch {
      // images stay as placeholders; the text is already shown
    }
  }
}
