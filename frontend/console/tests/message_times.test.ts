import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { consoleApi } from "../src/api/consoleApi";
import ChatTimeline from "../src/components/ChatTimeline.vue";
import SearchModal from "../src/components/SearchModal.vue";
import type { MessageView, Quote, SearchResult } from "../src/types/console";
import { formatMessageTime, messageTimeOrRound } from "../src/utils/time";

/** An ISO instant for a local wall-clock time, so the tests do not depend on the zone. */
function local(y: number, mo: number, d: number, h: number, mi: number): string {
  return new Date(y, mo - 1, d, h, mi).toISOString();
}

const NOW = new Date(2026, 11, 16, 15, 30);

describe("formatMessageTime (T-180)", () => {
  it("shows only the time for today, zero-padded, 24-hour", () => {
    expect(formatMessageTime(local(2026, 12, 16, 9, 5), NOW)).toBe("09:05");
    expect(formatMessageTime(local(2026, 12, 16, 23, 59), NOW)).toBe("23:59");
  });

  it("adds the date earlier this year", () => {
    expect(formatMessageTime(local(2026, 12, 3, 14, 5), NOW)).toBe("12月3日 14:05");
    expect(formatMessageTime(local(2026, 1, 20, 0, 0), NOW)).toBe("1月20日 00:00");
  });

  it("adds the year for earlier years", () => {
    expect(formatMessageTime(local(2025, 12, 3, 14, 5), NOW)).toBe("2025年12月3日 14:05");
  });

  it("changes after midnight when now moves on", () => {
    const at = local(2026, 12, 16, 23, 50);
    expect(formatMessageTime(at, new Date(2026, 11, 16, 23, 55))).toBe("23:50");
    expect(formatMessageTime(at, new Date(2026, 11, 17, 0, 5))).toBe("12月16日 23:50");
    const lastYear = local(2026, 12, 31, 23, 50);
    expect(formatMessageTime(lastYear, new Date(2027, 0, 1, 0, 5))).toBe("2026年12月31日 23:50");
  });

  it("returns null for empty or invalid values and falls back to the round", () => {
    expect(formatMessageTime(null, NOW)).toBeNull();
    expect(formatMessageTime(undefined, NOW)).toBeNull();
    expect(formatMessageTime("nonsense", NOW)).toBeNull();
    expect(messageTimeOrRound(null, 3, NOW)).toBe("第 3 轮");
    expect(messageTimeOrRound(local(2026, 12, 16, 9, 5), 3, NOW)).toBe("09:05");
  });
});

function message(over: Partial<MessageView> & Pick<MessageView, "id" | "round">): MessageView {
  return {
    seq: 1,
    author: "user",
    text: "hello",
    chars: 5,
    quotes: [],
    attachments: [],
    recipients: [],
    mode: null,
    turn: null,
    sealed: false,
    revealed_seq: null,
    ...over,
  };
}

function timeline(messages: MessageView[]) {
  return mount(ChatTimeline, {
    props: {
      hasConversation: true,
      members: [],
      messages,
      turns: [],
      collapsedMessages: new Set<string>(),
      streamingByTurn: new Map(),
    },
  });
}

describe("chat timeline times (T-180)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date(2026, 11, 16, 15, 30));
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("labels each round with its user message time and keeps the round in the title", () => {
    const wrapper = timeline([
      message({ id: "C.n1", round: 1, at: local(2026, 12, 3, 14, 5) }),
      message({ id: "C.n2", round: 2, at: local(2026, 12, 16, 9, 7) }),
      message({ id: "C.n3", round: 3 }),
    ]);
    const seps = wrapper.findAll(".date-sep");
    expect(seps.map((s) => s.text())).toEqual(["12月3日 14:05", "09:07", "第 3 轮"]);
    expect(seps[0]?.attributes("title")).toBe("第 1 轮");
  });

  it("shows the quoted message time in the quote pill", () => {
    const quote: Quote = {
      message: "C.n1",
      author: "user",
      round: 1,
      start: null,
      end: null,
      excerpt: "摘录",
    };
    const wrapper = timeline([
      message({ id: "C.n1", round: 1, at: local(2025, 12, 3, 14, 5) }),
      message({ id: "C.n2", round: 2, at: local(2026, 12, 16, 9, 7), quotes: [quote] }),
    ]);
    const pill = wrapper.get(".question-meta .quote-pill");
    expect(pill.text()).toContain("2025年12月3日 14:05");
    expect(pill.text()).not.toContain("第 1 轮");
  });
});

describe("search result times (T-180)", () => {
  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("shows the time of a hit, or its round when it has none", async () => {
    const result: SearchResult = {
      query: "n",
      conversations: [],
      more_messages: false,
      messages: [
        {
          conversation: "C-1",
          conversation_title: "T",
          message: "C-1.n1",
          seq: 1,
          round: 2,
          at: local(2020, 5, 6, 7, 8),
          author: "user",
          author_label: "用户",
          before: "",
          match: "n",
          after: "",
        },
        {
          conversation: "C-1",
          conversation_title: "T",
          message: "C-1.n2",
          seq: 2,
          round: 4,
          author: "user",
          author_label: "用户",
          before: "",
          match: "n",
          after: "",
        },
      ],
    };
    vi.spyOn(consoleApi, "searchConsole").mockResolvedValue(result);
    vi.useFakeTimers();
    const wrapper = mount(SearchModal, { props: { open: true, conversations: [], projects: [] } });
    await wrapper.get("input").setValue("n");
    vi.advanceTimersByTime(400);
    await flushPromises();
    vi.useRealTimers();
    const rows = wrapper.findAll("[data-testid=search-message]").map((r) => r.text());
    expect(rows[0]).toContain("2020年5月6日 07:08");
    expect(rows[1]).toContain("第 4 轮");
  });
});
