import { mount } from "@vue/test-utils";
import { describe, expect, it, vi } from "vitest";
import ChatTimeline from "../src/components/ChatTimeline.vue";
import type { MessageView } from "../src/types/console";

const message = {
  id: "C-0001.n1",
  seq: 2,
  author: "user",
  round: 1,
  text: "hello needle",
  chars: 12,
  recipients: [],
  mode: "single",
  quotes: [],
  attachments: [],
} as unknown as MessageView;

describe("scroll to a searched message (T-176)", () => {
  it("scrolls to and highlights the message named by the focus target", async () => {
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    const wrapper = mount(ChatTimeline, {
      props: {
        hasConversation: true,
        members: [],
        messages: [message],
        turns: [],
        collapsedMessages: new Set<string>(),
        streamingByTurn: new Map(),
      },
    });
    expect(scroll).not.toHaveBeenCalled();
    await wrapper.setProps({ focusTarget: { id: "C-0001.n1", n: 1 } });
    await new Promise((r) => setTimeout(r, 0));
    expect(scroll).toHaveBeenCalledTimes(1);
    expect(wrapper.find(".msg-highlight").exists()).toBe(true);
  });

  it("keeps a target that arrives before its conversation and shows it once loaded", async () => {
    const scroll = vi.fn();
    Element.prototype.scrollIntoView = scroll;
    const wrapper = mount(ChatTimeline, {
      props: {
        hasConversation: true,
        members: [],
        messages: [],
        turns: [],
        collapsedMessages: new Set<string>(),
        streamingByTurn: new Map(),
      },
    });
    await wrapper.setProps({ focusTarget: { id: "C-0001.n1", n: 1 } });
    await new Promise((r) => setTimeout(r, 0));
    expect(scroll).not.toHaveBeenCalled();
    const flow = wrapper.find(".flow").element as HTMLElement;
    const toBottom = vi.fn();
    flow.scrollTo = toBottom as unknown as typeof flow.scrollTo;
    await wrapper.setProps({ messages: [message] });
    await new Promise((r) => setTimeout(r, 0));
    expect(scroll).toHaveBeenCalledTimes(1);
    expect(wrapper.find(".msg-highlight").exists()).toBe(true);
    // Opening the conversation must not then pull the view to the bottom.
    expect(toBottom).not.toHaveBeenCalled();
  });

  it("is not pulled back to the bottom by the scroll and content changes that follow a focus", async () => {
    Element.prototype.scrollIntoView = vi.fn();
    const wrapper = mount(ChatTimeline, {
      props: {
        hasConversation: true,
        members: [],
        messages: [message],
        turns: [],
        collapsedMessages: new Set<string>(),
        streamingByTurn: new Map(),
      },
    });
    const flow = wrapper.find(".flow").element as HTMLElement;
    const toBottom = vi.fn();
    flow.scrollTo = toBottom as unknown as typeof flow.scrollTo;
    await wrapper.setProps({ focusTarget: { id: "C-0001.n1", n: 1 } });
    await new Promise((r) => setTimeout(r, 0));
    // The smooth scroll starts at the bottom, so its first scroll event reads "at the bottom".
    await wrapper.find(".flow").trigger("scroll");
    await wrapper.setProps({ messages: [message, { ...message, id: "C-0001.n2", seq: 3 }] });
    await new Promise((r) => setTimeout(r, 0));
    expect(toBottom).not.toHaveBeenCalled();
  });
});

