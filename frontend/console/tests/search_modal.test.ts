import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { consoleApi } from "../src/api/consoleApi";
import SearchModal from "../src/components/SearchModal.vue";
import type { ConversationSummary, SearchResult } from "../src/types/console";

const conversations: ConversationSummary[] = [
  { id: "C-0001", title: "Release notes", latest_seq: 3 } as ConversationSummary,
  { id: "C-0002", title: "Other", latest_seq: 2 } as ConversationSummary,
];

const result: SearchResult = {
  query: "notes",
  conversations: [],
  more_messages: false,
  messages: [
    {
      conversation: "C-0002",
      conversation_title: "Other",
      message: "C-0002.n3",
      seq: 9,
      round: 2,
      author: "user",
      author_label: "用户",
      before: "write the ",
      match: "notes",
      after: " today",
    },
  ],
};

function open() {
  return mount(SearchModal, { props: { open: true, conversations, projects: [] } });
}

describe("chat search (T-176)", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });

  it("waits for a pause in typing before asking the service", async () => {
    const spy = vi.spyOn(consoleApi, "searchConsole").mockResolvedValue(result);
    const wrapper = open();
    const input = wrapper.get("input");
    await input.setValue("n");
    await input.setValue("no");
    await input.setValue("notes");
    vi.advanceTimersByTime(100);
    expect(spy).not.toHaveBeenCalled();
    vi.advanceTimersByTime(300);
    await flushPromises();
    expect(spy).toHaveBeenCalledTimes(1);
    expect(spy.mock.calls[0]?.[0]).toBe("notes");
  });

  it("shows title matches and message matches with the keyword highlighted", async () => {
    vi.spyOn(consoleApi, "searchConsole").mockResolvedValue(result);
    const wrapper = open();
    await wrapper.get("input").setValue("notes");
    vi.advanceTimersByTime(300);
    await flushPromises();
    const titles = wrapper.findAll("[data-testid='search-conversation']");
    expect(titles).toHaveLength(1);
    expect(titles[0]?.text()).toContain("Release notes");
    expect(titles[0]?.get("[data-testid='search-mark']").text()).toBe("notes");
    const messages = wrapper.findAll("[data-testid='search-message']");
    expect(messages).toHaveLength(1);
    expect(messages[0]?.text()).toContain("write the notes today");
    expect(messages[0]?.text()).toContain("Other");
    expect(messages[0]?.get("[data-testid='search-mark']").text()).toBe("notes");
  });

  it("opens the conversation and names the message when a message result is clicked", async () => {
    vi.spyOn(consoleApi, "searchConsole").mockResolvedValue(result);
    const wrapper = open();
    await wrapper.get("input").setValue("notes");
    vi.advanceTimersByTime(300);
    await flushPromises();
    await wrapper.get("[data-testid='search-message']").trigger("click");
    expect(wrapper.emitted("selectMessage")).toEqual([["C-0002", "C-0002.n3"]]);
    expect(wrapper.emitted("close")).toHaveLength(1);
  });

  it("opens a title result without a message", async () => {
    vi.spyOn(consoleApi, "searchConsole").mockResolvedValue(result);
    const wrapper = open();
    await wrapper.get("[data-testid='search-conversation']").trigger("click");
    expect(wrapper.emitted("select")).toEqual([["C-0001"]]);
  });

  it("does not ask for an empty keyword and ignores an answer to an older keyword", async () => {
    let release: (r: SearchResult) => void = () => undefined;
    const spy = vi.spyOn(consoleApi, "searchConsole").mockImplementation(
      () => new Promise<SearchResult>((resolve) => (release = resolve)),
    );
    const wrapper = open();
    await wrapper.get("input").setValue("   ");
    vi.advanceTimersByTime(500);
    expect(spy).not.toHaveBeenCalled();
    await wrapper.get("input").setValue("notes");
    vi.advanceTimersByTime(300);
    await wrapper.get("input").setValue("");
    release(result);
    await flushPromises();
    expect(wrapper.findAll("[data-testid='search-message']")).toHaveLength(0);
  });

  it("shows the failure in place and keeps the title results", async () => {
    vi.spyOn(consoleApi, "searchConsole").mockRejectedValue(new Error("boom"));
    const wrapper = open();
    await wrapper.get("input").setValue("notes");
    vi.advanceTimersByTime(300);
    await flushPromises();
    expect(wrapper.get("[role='alert']").text()).toContain("boom");
    expect(wrapper.findAll("[data-testid='search-conversation']")).toHaveLength(1);
  });
});
