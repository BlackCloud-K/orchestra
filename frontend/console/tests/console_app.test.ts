import { mount } from "@vue/test-utils";
import { beforeEach, describe, expect, it } from "vitest";
import approvalsPending from "../../../tests/fixtures/console/approvals_pending.json";
import conversationList from "../../../tests/fixtures/console/conversation_list.json";
import conversationView from "../../../tests/fixtures/console/conversation_view.json";
import App from "../src/App.vue";
import type {
  ApprovalView,
  ConversationSummary,
  ConversationView,
} from "../src/types/console";

describe("App.vue with W0 fixtures and empty production defaults", () => {
  beforeEach(() => {
    window.localStorage.clear();
    document.documentElement.removeAttribute("data-console-theme");
  });

  it("mounts cleanly with no fake data and right panel collapsed by default", () => {
    const wrapper = mount(App);
    expect(wrapper.text()).toContain("暂无项目目录");
    expect(wrapper.text()).toContain("暂无独立对话");
    expect(wrapper.find(".context-panel").exists()).toBe(false);
    expect(document.documentElement.getAttribute("data-console-theme")).toBe("warm");
  });

  it("renders W0 conversation_view fixture safely without leaking sealed content or executing scripts", async () => {
    const conv = conversationView as unknown as ConversationView;
    const list = conversationList as unknown as ConversationSummary[];
    const approvals = approvalsPending as unknown as ApprovalView[];

    const viewWithApprovals: ConversationView = {
      ...conv,
      approvals,
    };

    const wrapper = mount(App, {
      props: {
        projects: conv.project ? [conv.project] : [],
        conversations: list,
        activeConversation: viewWithApprovals,
        connection: "live",
        latestSeq: conv.latest_seq,
      },
    });

    // No script elements executed/injected
    expect(wrapper.findAll("script")).toHaveLength(0);
    expect(wrapper.text()).toContain("<script>alert(1)</script> 继续");

    // Sealed message shows placeholder and does not leak length
    expect(wrapper.find(".sealed-box").text()).toContain("回答已封存，等待揭晓");

    // Approval tray is visible even when right panel is collapsed
    expect(wrapper.find(".context-panel").exists()).toBe(false);
    expect(wrapper.find(".approval-tray").exists()).toBe(true);
    expect(wrapper.find(".approval-tray").text()).toContain("git status");

    const allowBtn = wrapper.find(".approval-tray .pill-btn.allow");
    await allowBtn.trigger("click");
    expect(wrapper.emitted("resolveApproval")?.[0]).toEqual([
      { approval: "C-0001.a1", optionId: "allow_once" },
    ]);

    // Toggle right panel open
    await wrapper.find("#panelBtn").trigger("click");
    expect(wrapper.find(".context-panel").exists()).toBe(true);
    expect(wrapper.find(".context-panel").text()).toContain("Q-7");
    expect(wrapper.find(".context-panel").text()).toContain("完成待取");
    expect(wrapper.find(".context-panel").text()).toContain("Q-6");
    expect(wrapper.find(".context-panel").text()).toContain("已交回");
  });

  it("does not repeat the provider name when no model is selected", () => {
    const conv = conversationView as unknown as ConversationView;
    const activeConversation = {
      ...conv,
      members: conv.members.map((m) => ({ ...m, model: null, effort: null })),
    };
    const wrapper = mount(App, { props: { activeConversation } });
    expect(wrapper.find(".msg-article .head strong").exists()).toBe(true);
    expect(wrapper.find(".msg-article .head .minor").exists()).toBe(false);
  });

  it("switches theme between warm and porcelain and persists to localStorage", async () => {
    const wrapper = mount(App);
    const themeBtn = wrapper.find("header .btn");
    expect(themeBtn.text()).toContain("暖纸");
    await themeBtn.trigger("click");
    expect(document.documentElement.getAttribute("data-console-theme")).toBe("porcelain");
    expect(window.localStorage.getItem("orchestra.v2.theme")).toBe("porcelain");
    expect(themeBtn.text()).toContain("白瓷");
  });
});
