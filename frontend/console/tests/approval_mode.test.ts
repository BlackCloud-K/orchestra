import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import conversationView from "../../../tests/fixtures/console/conversation_view.json";
import { ConsoleApiFailure, consoleApi, setConsoleApiDeps } from "../src/api/consoleApi";
import ConsoleSettingsModal from "../src/components/ConsoleSettingsModal.vue";
import ConversationSettingsModal from "../src/components/ConversationSettingsModal.vue";
import type { ConversationView } from "../src/types/console";

function legacy() {
  return {
    findToken: vi.fn(async () => "t"),
    setToken: vi.fn(),
    forgetToken: vi.fn(),
    headers: vi.fn((extra?: Record<string, string>) => ({ ...(extra ?? {}) })),
    failureOf: vi.fn(async (response: Response) => new ConsoleApiFailure(`HTTP ${response.status}`)),
  };
}

function viewWith(approval: "manual" | "auto" | null): ConversationView {
  const base = conversationView as unknown as ConversationView;
  return {
    ...base,
    turns: [],
    approvals: [],
    delegations: [],
    conversation: { ...base.conversation, busy: false, approval, approval_effective: "auto" },
  };
}

describe("approval mode (T-158)", () => {
  afterEach(() => {
    setConsoleApiDeps(null);
  });

  it("offers manual, auto and follow-global with the current global value", () => {
    const wrapper = mount(ConversationSettingsModal, {
      props: {
        open: true,
        conversation: viewWith(null),
        projects: [],
        approvalDefault: "manual",
      },
    });
    const radios = wrapper.findAll<HTMLInputElement>("input[name='conv-approval']");
    expect(radios.map((r) => r.element.value)).toEqual(["manual", "auto", "follow"]);
    expect(radios[2]?.element.checked).toBe(true);
    expect(wrapper.text()).toContain("跟随全局（当前：手动）");
    expect(wrapper.text()).toContain("从下一轮生效");
    expect(wrapper.text()).toContain("推送、发布、删除目录仍会拒绝");
  });

  it("emits the choice only when it changed, and null for follow-global", async () => {
    const wrapper = mount(ConversationSettingsModal, {
      props: { open: true, conversation: viewWith("auto"), projects: [], approvalDefault: "auto" },
    });
    await wrapper.find("form").trigger("submit");
    expect(wrapper.emitted("setApproval")).toBeUndefined();
    expect(wrapper.emitted("save")).toHaveLength(1);

    await wrapper.find("input[value='manual']").setValue(true);
    await wrapper.find("form").trigger("submit");
    expect(wrapper.emitted("setApproval")?.[0]).toEqual(["C-0001", "manual"]);

    await wrapper.find("input[value='follow']").setValue(true);
    await wrapper.find("form").trigger("submit");
    expect(wrapper.emitted("setApproval")?.[1]).toEqual(["C-0001", null]);
  });

  it("lets the global default be changed from its own modal", async () => {
    const wrapper = mount(ConsoleSettingsModal, {
      props: { open: true, approvalDefault: "auto" },
    });
    const auto = wrapper.find<HTMLInputElement>("input[value='auto']");
    expect(auto.element.checked).toBe(true);
    expect(wrapper.text()).toContain("从下一轮生效");
    await wrapper.find("input[value='manual']").setValue(true);
    await wrapper.find("form").trigger("submit");
    expect(wrapper.emitted("save")?.[0]).toEqual(["manual"]);
  });

  it("calls the settings and approval routes", async () => {
    const calls: Array<{ url: string; method: string; body: string | null }> = [];
    const fetchFn = vi.fn(async (url: string | URL | Request, init?: RequestInit) => {
      calls.push({
        url: String(url),
        method: init?.method ?? "GET",
        body: typeof init?.body === "string" ? init.body : null,
      });
      if (init?.method === "PUT" && String(url).endsWith("/approval")) {
        return new Response(null, { status: 204 });
      }
      return new Response(JSON.stringify({ approval_default: "manual" }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      });
    });
    setConsoleApiDeps({ legacyApi: legacy(), fetchFn: fetchFn as unknown as typeof fetch });

    expect(await consoleApi.getSettings()).toEqual({ approval_default: "manual" });
    await consoleApi.putSettings({ approval_default: "manual" });
    await consoleApi.setConversationApproval("C-0001", null);
    await flushPromises();

    expect(calls).toEqual([
      { url: "/api/v1/console/settings", method: "GET", body: null },
      {
        url: "/api/v1/console/settings",
        method: "PUT",
        body: JSON.stringify({ approval_default: "manual" }),
      },
      {
        url: "/api/v1/console/conversations/C-0001/approval",
        method: "PUT",
        body: JSON.stringify({ mode: null }),
      },
    ]);
  });
});
