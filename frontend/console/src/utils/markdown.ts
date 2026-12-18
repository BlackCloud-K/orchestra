export interface RenderModule {
  renderMarkdown(text: string): string;
  hydrateImages?: (root: Element, fetchBlob: (path: string) => Promise<Blob>) => Promise<void>;
}

export interface RenderedContent {
  mode: "html" | "text";
  html: string;
  plainText: string;
}

let cachedRenderer: RenderModule | null = null;
let rendererPromise: Promise<RenderModule | null> | null = null;

declare global {
  interface Window {
    __orchestraRenderModule?: RenderModule;
  }
}

export function getCachedRenderModule(): RenderModule | null {
  return cachedRenderer;
}

export function setRenderModuleForTest(mod: RenderModule | null): void {
  cachedRenderer = mod;
  rendererPromise = null;
}

export async function loadRenderModule(
  importModule: (url: string) => Promise<Partial<RenderModule>> =
    (url) => import(/* @vite-ignore */ url),
): Promise<RenderModule | null> {
  if (cachedRenderer) return cachedRenderer;
  if (window.__orchestraRenderModule) {
    cachedRenderer = window.__orchestraRenderModule;
    return cachedRenderer;
  }
  if (!rendererPromise) {
    // Use the page URL because the built JavaScript lives a level deeper in v2/assets.
    const runtimePath = new URL("../render.js", document.baseURI).href;
    rendererPromise = importModule(runtimePath)
      .then((mod) => {
        if (typeof mod.renderMarkdown === "function") {
          cachedRenderer = {
            renderMarkdown: mod.renderMarkdown,
            hydrateImages: mod.hydrateImages,
          };
        }
        return cachedRenderer;
      })
      .catch(() => null);
  }
  return rendererPromise;
}

/**
 * Render model/user markdown through render.js (DOMPurify-sanitized).
 * Falls back strictly to plain textContent mode if render.js or vendor globals fail.
 */
export function renderSafeText(text: string, renderer: RenderModule | null = cachedRenderer): RenderedContent {
  const plainText = typeof text === "string" ? text : String(text ?? "");
  if (!plainText) {
    return { mode: "text", html: "", plainText: "" };
  }
  if (renderer) {
    try {
      const sanitized = renderer.renderMarkdown(plainText);
      if (typeof sanitized === "string") {
        return { mode: "html", html: sanitized, plainText };
      }
    } catch {
      // Fall through to safe textContent fallback
    }
  }
  return { mode: "text", html: "", plainText };
}
