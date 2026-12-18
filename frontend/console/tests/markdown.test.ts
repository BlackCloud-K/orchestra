import { mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import MarkdownContent from "../src/components/MarkdownContent.vue";
import { loadRenderModule, renderSafeText, setRenderModuleForTest } from "../src/utils/markdown";

describe("markdown rendering and XSS safety", () => {
  afterEach(() => {
    setRenderModuleForTest(null);
  });

  it("resolves the shared renderer from the page and shares concurrent loads", async () => {
    const page = document.createElement("base");
    page.href = "/v2/app.html";
    document.head.append(page);
    const renderer = { renderMarkdown: () => "<p>Hello</p>" };
    const loader = vi.fn(async () => renderer);
    try {
      const [first, second] = await Promise.all([
        loadRenderModule(loader),
        loadRenderModule(loader),
      ]);
      expect(loader).toHaveBeenCalledExactlyOnceWith(new URL("/render.js", location.origin).href);
      expect(first?.renderMarkdown).toBe(renderer.renderMarkdown);
      expect(second).toBe(first);
    } finally {
      page.remove();
    }
  });

  it("falls back to plain text mode when render.js is unavailable", () => {
    const result = renderSafeText("<script>alert(1)</script> 继续", null);
    expect(result.mode).toBe("text");
    expect(result.plainText).toBe("<script>alert(1)</script> 继续");
  });

  it("falls back to plain text mode if render.js throws", () => {
    const result = renderSafeText("hello", {
      renderMarkdown() {
        throw new Error("purify failed");
      },
    });
    expect(result.mode).toBe("text");
    expect(result.plainText).toBe("hello");
  });

  it("never executes or injects <script> elements in MarkdownContent", async () => {
    setRenderModuleForTest(null);
    const wrapper = mount(MarkdownContent, {
      props: {
        text: "<script>alert(1)</script> 继续",
      },
    });
    expect(wrapper.findAll("script")).toHaveLength(0);
    expect(wrapper.text()).toContain("<script>alert(1)</script> 继续");
  });

  it("uses render.js sanitized HTML when available", async () => {
    setRenderModuleForTest({
      renderMarkdown(raw: string) {
        return `<p>${raw.replace(/<script>.*?<\/script>/g, "")}</p>`;
      },
    });
    const wrapper = mount(MarkdownContent, {
      props: {
        text: "<script>alert(1)</script> 继续",
      },
    });
    await wrapper.vm.$nextTick();
    expect(wrapper.findAll("script")).toHaveLength(0);
    expect(wrapper.find(".orchestra-markdown").exists()).toBe(true);
    expect(wrapper.text()).toContain("继续");
  });
});
