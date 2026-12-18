/**
 * Orchestra Markdown rendering and sanitization pipeline (CON-02, NFR-10).
 *
 * Required global scripts (load before importing this ES module):
 *   <link rel="stylesheet" href="/vendor/highlight/github.min.css">
 *   <link rel="stylesheet" href="/vendor/katex/katex.min.css">
 *   <link rel="stylesheet" href="/vendor/texmath.css">
 *   <link rel="stylesheet" href="/render.css">
 *   <script src="/vendor/markdown-it.min.js"></script>
 *   <script src="/vendor/highlight/highlight.min.js"></script>
 *   <script src="/vendor/katex/katex.min.js"></script>
 *   <script src="/vendor/texmath.js"></script>
 *   <script src="/vendor/purify.min.js"></script>
 */

let _mdInstance = null;
let _purifyConfigured = false;

function escapeHtml(text) {
  return String(text)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

/**
 * Normalize a Markdown image source path and accept only relative paths under `.orchestra/`.
 * Rejects `..` traversal escaping `.orchestra/`, absolute paths, Windows drive paths,
 * and URI schemes (`http:`, `https:`, `data:`, `file:`, `javascript:`, etc.).
 *
 * @param {string} rawSrc
 * @returns {string | null}
 */
export function normalizeOrchestraImagePath(rawSrc) {
  if (typeof rawSrc !== "string") {
    return null;
  }
  const trimmed = rawSrc.trim();
  if (!trimmed) {
    return null;
  }

  // Reject any URI scheme (http:, https:, data:, file:, javascript:, etc.)
  if (/^[a-zA-Z][a-zA-Z0-9+.-]*:/.test(trimmed)) {
    return null;
  }

  const slashNormalized = trimmed.replace(/\\/g, "/");

  // Reject absolute or UNC paths
  if (slashNormalized.startsWith("/")) {
    return null;
  }

  const stack = [];
  for (const segment of slashNormalized.split("/")) {
    if (segment === "" || segment === ".") {
      continue;
    }
    if (segment === "..") {
      if (stack.length === 0) {
        return null;
      }
      stack.pop();
      continue;
    }
    stack.push(segment);
  }

  if (stack.length < 2 || stack[0] !== ".orchestra") {
    return null;
  }
  return stack.join("/");
}

function getMarkdownRenderer() {
  if (_mdInstance) {
    return _mdInstance;
  }

  const markdownit = globalThis.markdownit;
  if (typeof markdownit !== "function") {
    throw new Error("markdown-it is not loaded. Include /vendor/markdown-it.min.js before render.js.");
  }

  const hljs = globalThis.hljs;
  const md = markdownit({
    html: false,
    linkify: true,
    typographer: false,
    highlight(str, lang) {
      if (hljs && lang && typeof hljs.getLanguage === "function" && hljs.getLanguage(lang)) {
        try {
          const highlighted = hljs.highlight(str, { language: lang, ignoreIllegals: true }).value;
          return `<pre class="hljs"><code class="language-${escapeHtml(lang)}">${highlighted}</code></pre>`;
        } catch {
          // Fall through to escaped plain code block
        }
      }
      const cls = lang ? ` class="language-${escapeHtml(lang)}"` : "";
      return `<pre class="hljs"><code${cls}>${escapeHtml(str)}</code></pre>`;
    },
  });

  const texmath = globalThis.texmath;
  const katex = globalThis.katex;
  if (typeof texmath === "function" && katex && typeof katex.renderToString === "function") {
    md.use(texmath, {
      engine: katex,
      delimiters: "dollars",
      katexOptions: { throwOnError: false },
    });
  }

  // Force target="_blank" and rel="noopener noreferrer" on all links
  const defaultLinkOpen =
    md.renderer.rules.link_open ||
    ((tokens, idx, options, _env, self) => self.renderToken(tokens, idx, options));

  md.renderer.rules.link_open = (tokens, idx, options, env, self) => {
    tokens[idx].attrSet("target", "_blank");
    tokens[idx].attrSet("rel", "noopener noreferrer");
    return defaultLinkOpen(tokens, idx, options, env, self);
  };

  // Restrict images to relative paths under .orchestra/, emitted without `src`
  md.renderer.rules.image = (tokens, idx, _options, _env, self) => {
    const token = tokens[idx];
    const src = token.attrGet("src") || "";
    const alt = token.children ? self.renderInlineAsText(token.children, _options, _env) : token.content || "";
    const normalized = normalizeOrchestraImagePath(src);
    if (!normalized) {
      const label = alt || src || "invalid";
      return `<span class="orchestra-rejected-image" role="img" aria-label="${escapeHtml(label)}">[已拒绝的图片: ${escapeHtml(label)}]</span>`;
    }
    return `<img data-orchestra-src="${escapeHtml(normalized)}" alt="${escapeHtml(alt)}" class="orchestra-image">`;
  };

  _mdInstance = md;
  return _mdInstance;
}

function getPurifier() {
  const DOMPurify = globalThis.DOMPurify;
  if (!DOMPurify || typeof DOMPurify.sanitize !== "function") {
    throw new Error("DOMPurify is not loaded. Include /vendor/purify.min.js before render.js.");
  }
  if (!_purifyConfigured) {
    DOMPurify.addHook("afterSanitizeAttributes", (node) => {
      if (node.tagName === "A") {
        node.setAttribute("target", "_blank");
        node.setAttribute("rel", "noopener noreferrer");
      }
      if (node.tagName === "IMG") {
        const src = node.getAttribute("src");
        if (src && !src.startsWith("blob:")) {
          node.removeAttribute("src");
        }
      }
    });
    _purifyConfigured = true;
  }
  return DOMPurify;
}

/**
 * Render Markdown text to sanitized HTML (CON-02, NFR-10).
 *
 * @param {string} text
 * @returns {string}
 */
export function renderMarkdown(text) {
  const source = typeof text === "string" ? text : String(text ?? "");
  const md = getMarkdownRenderer();
  const purify = getPurifier();
  const rawHtml = md.render(source);
  return purify.sanitize(rawHtml, {
    ADD_ATTR: ["data-orchestra-src", "target", "rel"],
    ALLOW_DATA_ATTR: false,
  });
}

/**
 * Hydrate `<img data-orchestra-src="...">` elements inside `root` using `fetchBlob(path)`.
 *
 * @param {Element} root
 * @param {(path: string) => Promise<Blob>} fetchBlob
 * @returns {Promise<void>}
 */
export async function hydrateImages(root, fetchBlob) {
  if (!root || typeof root.querySelectorAll !== "function") {
    return;
  }
  const images = Array.from(root.querySelectorAll("img[data-orchestra-src]"));
  await Promise.allSettled(
    images.map(async (img) => {
      if (img.dataset.orchestraHydrated === "true") {
        return;
      }
      const path = img.getAttribute("data-orchestra-src");
      if (!path) {
        return;
      }
      const normalized = normalizeOrchestraImagePath(path);
      if (!normalized) {
        img.removeAttribute("data-orchestra-src");
        return;
      }
      try {
        const blob = await fetchBlob(normalized);
        if (!(blob instanceof Blob)) {
          return;
        }
        const blobUrl = URL.createObjectURL(blob);
        img.setAttribute("src", blobUrl);
        img.dataset.orchestraHydrated = "true";
      } catch (err) {
        console.warn(`Failed to hydrate image ${normalized}:`, err);
      }
    }),
  );
}
