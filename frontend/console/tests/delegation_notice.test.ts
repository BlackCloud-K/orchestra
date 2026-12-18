import { mount } from "@vue/test-utils";
import { describe, expect, it } from "vitest";
import conversationView from "../../../tests/fixtures/console/conversation_view.json";
import ChatTimeline from "../src/components/ChatTimeline.vue";
import ComposerDock from "../src/components/ComposerDock.vue";
import type { ConversationView, MemberView, MessageView, Quote } from "../src/types/console";
import { groupMessagesByRound, noticeTitle } from "../src/utils/timeline";

const view = conversationView as unknown as ConversationView;

function notice(over: Partial<MessageView> = {}): MessageView {
  const fixture = view.messages.find((m) => m.author === "orchestra");
  if (!fixture) throw new Error("the fixture has a delegation notice");
  return { ...fixture, ...over };
}

describe("delegation notices (T-181)", () => {
  it("gives a notice its own line in the round, apart from the member answers", () => {
    const groups = groupMessagesByRound(view.messages, view.turns);
    const last = groups[groups.length - 1]!;
    expect(last.round).toBe(4);
    expect(last.userMessage).toBeNull();
    expect(last.notices.map((m) => m.id)).toEqual(["C-0001.n6"]);
    expect(last.memberMessages).toEqual([]);
  });

  it("says who finished what for whom", () => {
    const members = view.members as MemberView[];
    const claude = members.find((m) => m.vendor === "claude")!;
    expect(noticeTitle(notice(), members)).toBe(
      `Codex 完成了 ${claude.name ?? "Claude"} 派出的 Q-021`,
    );
    const failed = notice({
      notice: {
        member: claude.id,
        items: [
          { ask: "Q-1", target: "agy", status: "failed" },
          { ask: "Q-2", target: "codex", status: "cancelled" },
          { ask: "Q-3", target: "codex", status: "partial" },
          { ask: "Q-4", target: "codex", status: "succeeded" },
        ],
      },
    });
    const title = noticeTitle(failed, members);
    expect(title).toContain("Gemini 未能完成");
    expect(title).toContain("被取消了");
    expect(title).toContain("部分完成了");
    expect(title).toContain("等 4 项");
    expect(title).not.toContain("Q-4");
  });

  it("shows the notice as a collapsed system message with its time", () => {
    const wrapper = mount(ChatTimeline, {
      props: {
        hasConversation: true,
        members: view.members,
        messages: view.messages,
        turns: view.turns,
        collapsedMessages: new Set<string>(),
        streamingByTurn: new Map(),
      },
    });
    const card = wrapper.get("details.delegation-notice");
    expect(card.attributes("open")).toBeUndefined();
    expect(card.get("summary").text()).toContain("Codex 完成了");
    expect(card.get("summary").text()).toContain("Q-021");
    expect(card.get(".delegation-notice-body").text()).toContain("Q-021 ok");
    // No user message opened this round: the notice carries the round's time.
    const seps = wrapper.findAll(".date-sep");
    expect(seps[seps.length - 1]!.attributes("title")).toBe("第 4 轮");
    expect(seps[seps.length - 1]!.text()).not.toBe("");
    // It is not an answer of a member: no fold button, no member article for it.
    expect(wrapper.find("#msg-C-0001\\.n6.msg-article").exists()).toBe(false);
  });
});

describe("quoting a delegation notice (T-186)", () => {
  const members = view.members as MemberView[];
  const owner = members.find((m) => m.vendor === "claude")!;
  const other = members.find((m) => m.id !== owner.id)!;
  const quote = (message: string, author: string): Quote => ({
    message,
    author,
    round: 4,
    start: null,
    end: null,
    excerpt: "Q-021 ok",
  });
  const noticeOwner = (q: Quote): string | null => (q.message === "C-0001.n6" ? owner.id : null);

  function dock(recipients: string[], quotes: Quote[]) {
    return mount(ComposerDock, {
      props: {
        members,
        busy: false,
        pendingQuotes: quotes,
        pendingAttachments: [],
        externalRecipients: recipients,
        noticeOwner,
      },
    });
  }

  it("warns when the notice goes to a member other than its owner", () => {
    const hint = dock([other.id], [quote("C-0001.n6", "orchestra")]).find(".notice-quote-hint");
    expect(hint.exists()).toBe(true);
    expect(hint.text()).toContain("通知全文");
  });

  it("stays quiet when only the owner gets it, or the quote is an ordinary message", () => {
    expect(dock([owner.id], [quote("C-0001.n6", "orchestra")]).find(".notice-quote-hint").exists()).toBe(false);
    expect(dock([other.id], [quote("C-0001.m1", other.id)]).find(".notice-quote-hint").exists()).toBe(false);
  });
});
