import { mount } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import ChatTimeline from "../src/components/ChatTimeline.vue";
import RightContextPanel from "../src/components/RightContextPanel.vue";
import type { DelegationView, MemberView } from "../src/types/console";

function member(id: string): MemberView {
  return {
    id,
    vendor: "claude",
    model: null,
    effort: null,
    name: null,
    status: "idle",
    reason: null,
    resets_at: null,
    generation: 1,
    delegate: "available",
  };
}

function delegation(id: string): DelegationView {
  return {
    ask_id: id,
    parent: { member: "m0", turn: null },
    target: "codex",
    status: "done_unclaimed",
    model: null,
  };
}

function setMetrics(el: HTMLElement, scrollHeight: number, clientHeight: number, top: number): void {
  Object.defineProperty(el, "scrollHeight", { configurable: true, value: scrollHeight });
  Object.defineProperty(el, "clientHeight", { configurable: true, value: clientHeight });
  el.scrollTop = top;
}

function timeline() {
  return mount(ChatTimeline, {
    props: {
      hasConversation: true,
      members: [],
      messages: [],
      turns: [],
      collapsedMessages: new Set<string>(),
      streamingByTurn: new Map(),
    },
  });
}

describe("jump to latest", () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows only when scrolled away from the bottom and scrolls to the end on click", async () => {
    const wrapper = timeline();
    const flow = wrapper.find(".flow").element as HTMLElement;
    const scrollTo = vi.fn();
    flow.scrollTo = scrollTo as unknown as typeof flow.scrollTo;

    expect(wrapper.find(".jump-latest").exists()).toBe(false);

    setMetrics(flow, 3000, 600, 100);
    await wrapper.find(".flow").trigger("scroll");
    expect(wrapper.find(".jump-latest").exists()).toBe(true);

    await wrapper.find(".jump-latest").trigger("click");
    expect(scrollTo).toHaveBeenCalledWith({ top: 3000, behavior: "smooth" });
    expect(wrapper.find(".jump-latest").exists()).toBe(false);

    setMetrics(flow, 3000, 600, 2400);
    await wrapper.find(".flow").trigger("scroll");
    expect(wrapper.find(".jump-latest").exists()).toBe(false);
  });

  it("does not pull a reader of history down when new content arrives", async () => {
    const wrapper = timeline();
    const flow = wrapper.find(".flow").element as HTMLElement;
    const scrollTo = vi.fn();
    flow.scrollTo = scrollTo as unknown as typeof flow.scrollTo;

    setMetrics(flow, 3000, 600, 100);
    await wrapper.find(".flow").trigger("scroll");
    await wrapper.setProps({ turns: [], streamingByTurn: new Map([["t", { text: "more" } as never]]) });
    await new Promise((r) => setTimeout(r, 0));
    expect(scrollTo).not.toHaveBeenCalled();
    expect(wrapper.find(".jump-latest").exists()).toBe(true);
  });

  it("follows new content while the reader is at the bottom", async () => {
    const wrapper = timeline();
    const flow = wrapper.find(".flow").element as HTMLElement;
    const scrollTo = vi.fn();
    flow.scrollTo = scrollTo as unknown as typeof flow.scrollTo;

    setMetrics(flow, 3000, 600, 2400);
    await wrapper.find(".flow").trigger("scroll");
    await wrapper.setProps({ streamingByTurn: new Map([["t", { text: "more" } as never]]) });
    await new Promise((r) => setTimeout(r, 0));
    expect(scrollTo).toHaveBeenCalledWith({ top: 3000, behavior: "auto" });
  });
});

describe("right panel sections", () => {
  it("has fixed-height member and delegation scroll areas and a pinned footer", () => {
    const wrapper = mount(RightContextPanel, {
      props: {
        show: true,
        members: ["a", "b", "c", "d", "e"].map(member),
        delegations: [delegation("x1"), delegation("x2")],
        project: null,
      },
    });
    const sections = wrapper.findAll(".context-panel > .context-section");
    expect(sections.map((s) => s.attributes("data-section"))).toEqual([
      "members",
      "delegations",
      "workdir",
    ]);
    expect(wrapper.find('[data-section="members"] .ctx-scroll').findAll(".person")).toHaveLength(5);
    expect(wrapper.find('[data-section="delegations"] .ctx-scroll').exists()).toBe(true);
    // Titles and buttons sit outside the scrolling areas.
    expect(wrapper.find('[data-section="delegations"] .ctx-head').text()).toContain("展开");
    expect(wrapper.find('[data-section="delegations"] .ctx-scroll').text()).not.toContain("展开");
    expect(wrapper.find('[data-section="workdir"]').text()).toContain("工作目录");
  });
});
