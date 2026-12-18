import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { setConsoleApiDeps, type LegacyApiModule } from "../src/api/consoleApi";
import ComposerDock from "../src/components/ComposerDock.vue";
import MessageItem from "../src/components/MessageItem.vue";
import ModelEffortSelect from "../src/components/ModelEffortSelect.vue";
import NewConversationModal from "../src/components/NewConversationModal.vue";
import RightContextPanel from "../src/components/RightContextPanel.vue";
import SelectMenu from "../src/components/SelectMenu.vue";
import { useConsoleController } from "../src/composables/useConsoleController";
import type {
  MemberView,
  MessageView,
  ModelDirectoryView,
  PendingAttachment,
} from "../src/types/console";
import { compactFileName, filesFromTransfer, isImageName } from "../src/utils/attachments";
import { moveNextTo, resolveOrder } from "../src/utils/recipients";

function member(id: string, vendor: MemberView["vendor"], extra: Partial<MemberView> = {}): MemberView {
  return {
    id,
    vendor,
    model: null,
    effort: null,
    name: null,
    status: "idle",
    reason: null,
    resets_at: null,
    generation: 1,
    delegate: "available",
    ...extra,
  };
}

const THREE: MemberView[] = [
  member("C.m1", "claude"),
  member("C.m2", "codex"),
  member("C.m3", "agy"),
];

const DIRECTORY: ModelDirectoryView = {
  generated_at: "2026-12-15T08:00:00Z",
  pools: [],
  vendors: [
    {
      vendor: "claude",
      default_model: "claude-sonnet-4-5",
      default_problem: null,
      list_error: null,
      models: [
        {
          key: "balanced", id: "claude-sonnet-4-5", name: "Sonnet", traits: null,
          efforts: ["low", "high"], default_effort: "low", is_default: true,
          cautious: false, availability: "available",
        },
        {
          key: "deep", id: "claude-opus-4", name: "Opus", traits: null,
          efforts: ["high", "max"], default_effort: "high", is_default: false,
          cautious: false, availability: "available",
        },
      ],
    },
    {
      vendor: "codex",
      default_model: null,
      default_problem: null,
      list_error: null,
      models: [
        {
          key: "gpt5", id: "gpt-5", name: "GPT-5", traits: null,
          efforts: ["medium"], default_effort: null, is_default: false,
          cautious: false, availability: "available",
        },
      ],
    },
  ],
};

function mountDock(props: Record<string, unknown> = {}) {
  return mount(ComposerDock, {
    attachTo: document.body,
    props: {
      members: THREE,
      busy: false,
      pendingQuotes: [],
      pendingAttachments: [],
      modelDirectory: DIRECTORY,
      ...props,
    },
  });
}

function stubRects(wrapper: ReturnType<typeof mountDock>): void {
  // jsdom has no layout: place the three chips side by side, 100px wide each.
  wrapper.findAll(".chip").forEach((chip, idx) => {
    chip.element.getBoundingClientRect = () =>
      ({ left: idx * 100, top: 0, width: 100, height: 30, right: idx * 100 + 100, bottom: 30, x: idx * 100, y: 0 }) as DOMRect;
  });
}

function pointer(wrapper: ReturnType<typeof mountDock>, idx: number, type: string, x: number) {
  return wrapper.findAll(".chip")[idx]!.trigger(type, {
    pointerId: 1, pointerType: "mouse", button: 0, clientX: x, clientY: 15,
  });
}

afterEach(() => {
  document.body.innerHTML = "";
});

describe("recipient chips: order, click and drag", () => {
  it("keeps the speaking order in the chip order and shows no numbers", async () => {
    const wrapper = mountDock({ externalRecipients: ["C.m2", "C.m1"] });
    expect(wrapper.findAll(".chip").map((c) => c.attributes("data-member-id"))).toEqual([
      "C.m2", "C.m1", "C.m3",
    ]);
    expect(wrapper.find(".order-badge").exists()).toBe(false);
    expect(wrapper.find('button[aria-label="前移"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("drags a chip past the threshold to reorder and does not open the popover", async () => {
    const wrapper = mountDock();
    stubRects(wrapper);
    await pointer(wrapper, 0, "pointerdown", 50);
    await pointer(wrapper, 0, "pointermove", 290);
    expect(wrapper.find(".chip-slot.drop-after").exists()).toBe(true);
    await pointer(wrapper, 0, "pointerup", 290);
    await wrapper.findAll(".chip")[0]!.trigger("click");

    expect(wrapper.find(".member-popover").exists()).toBe(false);
    expect(wrapper.emitted("updateRecipients")).toBeUndefined();
    await wrapper.find("textarea").setValue("hi");
    await wrapper.find(".send-btn").trigger("click");
    // Only the first member is addressed, wherever it sits in the row.
    expect(wrapper.emitted("submit")?.[0]?.[0]).toMatchObject({ recipients: ["C.m1"], mode: "single" });
    expect(wrapper.findAll(".chip").map((c) => c.attributes("data-member-id"))).toEqual([
      "C.m2", "C.m3", "C.m1",
    ]);
    wrapper.unmount();
  });

  it("treats a tiny pointer movement as a click that opens the popover", async () => {
    const wrapper = mountDock();
    stubRects(wrapper);
    await pointer(wrapper, 1, "pointerdown", 150);
    await pointer(wrapper, 1, "pointermove", 152);
    await pointer(wrapper, 1, "pointerup", 152);
    await wrapper.findAll(".chip")[1]!.trigger("click");
    expect(wrapper.find(".member-popover").exists()).toBe(true);
    expect(wrapper.find(".chip-slot.drop-after, .chip-slot.drop-before").exists()).toBe(false);
    wrapper.unmount();
  });

  it("emits order and recipients separately in external mode and supports the keyboard", async () => {
    const wrapper = mountDock({ externalRecipients: ["C.m1", "C.m2"], externalOrder: null });
    await wrapper.findAll(".chip")[1]!.trigger("keydown", { key: "ArrowLeft", altKey: true });
    expect(wrapper.emitted("updateOrder")?.[0]?.[0]).toEqual(["C.m2", "C.m1", "C.m3"]);
    expect(wrapper.emitted("updateRecipients")?.[0]?.[0]).toEqual(["C.m2", "C.m1"]);
    // Plain arrow keys never reorder.
    await wrapper.findAll(".chip")[1]!.trigger("keydown", { key: "ArrowLeft" });
    expect(wrapper.emitted("updateOrder")).toHaveLength(1);
    wrapper.unmount();
  });

  it("lets random and blind modes drag too, with the same selected styling", async () => {
    const wrapper = mountDock({
      externalRecipients: ["C.m1", "C.m2"], externalMode: "blind",
    });
    stubRects(wrapper);
    expect(wrapper.findAll(".chip.selected")).toHaveLength(2);
    await pointer(wrapper, 0, "pointerdown", 50);
    await pointer(wrapper, 0, "pointermove", 160);
    await pointer(wrapper, 0, "pointerup", 160);
    expect(wrapper.emitted("updateOrder")?.[0]?.[0]).toEqual(["C.m2", "C.m1", "C.m3"]);
    wrapper.unmount();
  });

  it("pure helpers: moveNextTo and resolveOrder", () => {
    expect(moveNextTo(["a", "b", "c"], "a", "c", "after")).toEqual(["b", "c", "a"]);
    expect(moveNextTo(["a", "b", "c"], "c", "a", "before")).toEqual(["c", "a", "b"]);
    expect(resolveOrder(THREE, ["C.m3", "gone"], [])).toEqual(["C.m3", "C.m1", "C.m2"]);
  });
});

describe("member popover", () => {
  it("changes model and effort from the vendor-filtered menus and clears a stale effort", async () => {
    const wrapper = mountDock({
      members: [member("C.m1", "claude", { model: "claude-sonnet-4-5", effort: "low" }), THREE[1]!],
    });
    await wrapper.findAll(".chip")[0]!.trigger("click");
    await wrapper.get("#chip-C\\.m1-model").trigger("click");
    const labels = wrapper.findAll('[role="option"]').map((o) => o.text());
    expect(labels).toEqual(["跟随默认 · Sonnet", "Sonnet", "Opus"]); // no GPT-5 from another vendor
    await wrapper.findAll('[role="option"]')[2]!.trigger("click");
    // "low" is not offered by Opus, so it resets to the default together with the model.
    expect(wrapper.emitted("updateMember")?.[0]?.[0]).toEqual({
      memberId: "C.m1", model: "claude-opus-4", effort: null,
    });
    wrapper.unmount();
  });

  it("renames a member and closes on Escape", async () => {
    const wrapper = mountDock();
    await wrapper.findAll(".chip")[0]!.trigger("click");
    const input = wrapper.get('.member-popover input[type="text"]');
    await input.setValue("架构师");
    await input.trigger("keydown", { key: "Enter" });
    expect(wrapper.emitted("updateMember")?.[0]?.[0]).toEqual({ memberId: "C.m1", name: "架构师" });
    await wrapper.get(".member-popover").trigger("keydown", { key: "Escape" });
    expect(wrapper.find(".member-popover").exists()).toBe(false);
    wrapper.unmount();
  });
});

describe("SelectMenu", () => {
  const options = [
    { value: "", label: "跟随默认" },
    { value: "a", label: "Alpha" },
    { value: "b", label: "Beta" },
  ];

  it("supports keyboard selection, Escape and aria state", async () => {
    const wrapper = mount(SelectMenu, {
      attachTo: document.body,
      props: { modelValue: "", options, label: "型号" },
    });
    const trigger = wrapper.get("button");
    expect(trigger.attributes("aria-expanded")).toBe("false");
    await trigger.trigger("keydown", { key: "ArrowDown" });
    expect(trigger.attributes("aria-expanded")).toBe("true");
    await trigger.trigger("keydown", { key: "ArrowDown" });
    await trigger.trigger("keydown", { key: "Enter" });
    expect(wrapper.emitted("update:modelValue")?.[0]).toEqual(["a"]);
    await trigger.trigger("keydown", { key: "ArrowDown" });
    await trigger.trigger("keydown", { key: "Escape" });
    expect(wrapper.find('[role="listbox"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("closes when the pointer goes down outside", async () => {
    const wrapper = mount(SelectMenu, {
      attachTo: document.body,
      props: { modelValue: "b", options, label: "型号" },
    });
    await wrapper.get("button").trigger("click");
    expect(wrapper.find('[role="listbox"]').exists()).toBe(true);
    document.body.dispatchEvent(new Event("pointerdown", { bubbles: true }));
    await flushPromises();
    expect(wrapper.find('[role="listbox"]').exists()).toBe(false);
    wrapper.unmount();
  });

  it("ModelEffortSelect lists only efforts of the chosen model and keeps unknown values visible", async () => {
    const wrapper = mount(ModelEffortSelect, {
      attachTo: document.body,
      props: {
        vendor: "claude", directory: DIRECTORY, model: "claude-opus-4", effort: "xhigh",
        idPrefix: "t",
      },
    });
    await wrapper.get("#t-effort").trigger("click");
    expect(wrapper.findAll('[role="option"]').map((o) => o.text())).toEqual([
      "跟随默认 · high", "high", "max", "xhigh",
    ]);
    wrapper.unmount();
  });
});

describe("new conversation defaults", () => {
  it("creates Claude, Codex and Gemini members without model or effort", async () => {
    const wrapper = mount(NewConversationModal, { props: { open: false, projects: [] } });
    await wrapper.setProps({ open: true });
    await wrapper.get("form").trigger("submit");
    const [, members] = wrapper.emitted("submit")![0] as unknown as [unknown, Array<Record<string, unknown>>];
    expect(members).toEqual([{ vendor: "claude" }, { vendor: "codex" }, { vendor: "agy" }]);
  });

  it("lets the user untick a vendor", async () => {
    const wrapper = mount(NewConversationModal, { props: { open: false, projects: [] } });
    await wrapper.setProps({ open: true });
    await wrapper.findAll("button.pill-btn")[1]!.trigger("click"); // Codex
    await wrapper.get("form").trigger("submit");
    const [, members] = wrapper.emitted("submit")![0] as unknown as [unknown, Array<{ vendor: string }>];
    expect(members.map((m) => m.vendor)).toEqual(["claude", "agy"]);
  });

  it("a three-member conversation addresses only the first member by default", async () => {
    const wrapper = mountDock();
    expect(wrapper.findAll(".chip.selected")).toHaveLength(1);
    await wrapper.find("textarea").setValue("hello");
    await wrapper.find(".send-btn").trigger("click");
    expect(wrapper.emitted("submit")?.[0]?.[0]).toMatchObject({ recipients: ["C.m1"] });
    wrapper.unmount();
  });
});

describe("composer layout", () => {
  it("has no workspace element under the input", () => {
    const wrapper = mountDock();
    expect(wrapper.text()).not.toContain("独立工作区");
    expect(wrapper.find(".base .btn").exists()).toBe(false);
    wrapper.unmount();
  });

  it("right panel keeps status and delegations but no model settings or resend button", () => {
    const wrapper = mount(RightContextPanel, {
      props: { show: true, members: THREE, delegations: [], project: null },
    });
    expect(wrapper.text()).not.toContain("补送历史");
    expect(wrapper.text()).not.toContain("设置");
    expect(wrapper.text()).toContain("工作目录");
    expect(wrapper.text()).toContain("独立工作区");
  });
});

describe("attachments", () => {
  it("compacts long names keeping the extension, and hides image names", () => {
    const long = "a-very-long-quarterly-financial-report-final-v3.pdf";
    const short = compactFileName(long);
    expect(short.length).toBeLessThanOrEqual(21);
    expect(short.endsWith(".pdf")).toBe(true);
    expect(compactFileName("note.txt")).toBe("note.txt");
    expect(isImageName("Screen Shot.PNG")).toBe(true);
    expect(isImageName("report.pdf")).toBe(false);

    const attachments: PendingAttachment[] = [
      { id: "U-1", name: long },
      { id: "U-2", name: "holiday-photo.png" },
    ];
    const wrapper = mountDock({ pendingAttachments: attachments });
    const items = wrapper.findAll(".attach-item");
    expect(items).toHaveLength(2);
    expect(items[0]!.text()).toBe(short);
    expect(items[0]!.attributes("title")).toBe(long);
    expect(items[1]!.text()).toBe("");
    expect(items[1]!.classes()).toContain("is-image");
    wrapper.unmount();
  });

  it("removes one attachment on its own", async () => {
    const wrapper = mountDock({
      pendingAttachments: [{ id: "U-1", name: "a.txt" }, { id: "U-2", name: "b.txt" }],
    });
    await wrapper.findAll(".attach-remove")[1]!.trigger("click");
    expect(wrapper.emitted("removeAttachment")?.[0]).toEqual([1]);
    wrapper.unmount();
  });

  it("uploads dropped files and shows the drop hint while dragging", async () => {
    const wrapper = mountDock();
    const file = new File(["x"], "x.txt", { type: "text/plain" });
    const dataTransfer = { types: ["Files"], files: [file], items: [] };
    const composer = wrapper.get(".composer");
    await composer.trigger("dragenter", { dataTransfer });
    expect(wrapper.find(".drop-hint").exists()).toBe(true);
    await composer.trigger("drop", { dataTransfer });
    expect(wrapper.find(".drop-hint").exists()).toBe(false);
    expect(wrapper.emitted("uploadFiles")?.[0]?.[0]).toEqual([file]);
    wrapper.unmount();
  });

  it("ignores drags that carry no files", async () => {
    const wrapper = mountDock();
    await wrapper.get(".composer").trigger("dragenter", { dataTransfer: { types: ["text/plain"], files: [], items: [] } });
    expect(wrapper.find(".drop-hint").exists()).toBe(false);
    wrapper.unmount();
  });

  it("uploads a pasted screenshot but leaves plain text pastes alone", async () => {
    const wrapper = mountDock();
    const shot = new File(["png"], "image.png", { type: "image/png" });
    await wrapper.get("textarea").trigger("paste", {
      clipboardData: { files: [], items: [{ kind: "file", getAsFile: () => shot }] },
    });
    expect(wrapper.emitted("uploadFiles")?.[0]?.[0]).toEqual([shot]);
    await wrapper.get("textarea").trigger("paste", {
      clipboardData: { files: [], items: [{ kind: "string", getAsFile: () => null }] },
    });
    expect(wrapper.emitted("uploadFiles")).toHaveLength(1);
    expect(filesFromTransfer(null)).toEqual([]);
    wrapper.unmount();
  });

  it("shows the upload failure reason in place", async () => {
    const wrapper = mountDock({ attachmentError: "「big.zip」上传失败：文件超过大小上限" });
    expect(wrapper.get(".attach-error").text()).toContain("文件超过大小上限");
    await wrapper.get(".attach-error button").trigger("click");
    expect(wrapper.emitted("dismissAttachmentError")).toHaveLength(1);
    wrapper.unmount();
  });
});

describe("copy answer", () => {
  const message: MessageView = {
    id: "C.n1", seq: 1, author: "C.m1", round: 1, text: "## 标题\n\n- **粗体**", chars: 10,
    quotes: [], attachments: [], recipients: [], mode: null, turn: "C.t1", sealed: false,
    revealed_seq: null,
  };

  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("writes the original Markdown and shows brief feedback", async () => {
    const writeText = vi.fn(async () => undefined);
    vi.stubGlobal("navigator", { clipboard: { writeText } });
    const wrapper = mount(MessageItem, { props: { message, members: THREE } });
    await wrapper.get(".copy-btn").trigger("click");
    await flushPromises();
    expect(writeText).toHaveBeenCalledExactlyOnceWith("## 标题\n\n- **粗体**");
    expect(wrapper.get(".copy-btn").text()).toContain("已复制");
    vi.advanceTimersByTime(2000);
    await flushPromises();
    expect(wrapper.get(".copy-btn").text()).not.toContain("已复制");
  });

  it("hides the copy button while the answer is sealed", () => {
    const wrapper = mount(MessageItem, {
      props: { message: { ...message, sealed: true }, members: THREE },
    });
    expect(wrapper.find(".copy-btn").exists()).toBe(false);
  });
});

describe("per-conversation recipient memory", () => {
  function legacy(): LegacyApiModule {
    return {
      findToken: vi.fn(async () => "t"),
      setToken: vi.fn(),
      forgetToken: vi.fn(),
      headers: vi.fn(() => ({})),
      failureOf: vi.fn(async (response: Response) => new Error(`HTTP ${response.status}`)),
    } as unknown as LegacyApiModule;
  }
  const view = {
    conversation: { id: "C", title: "t", project: null, hidden: false, busy: false, latest_seq: 1 },
    project: null,
    members: THREE,
    messages: [], turns: [], delegations: [], approvals: [], latest_seq: 1,
  };

  beforeEach(() => window.localStorage.clear());
  afterEach(() => setConsoleApiDeps(null));

  function install(uploadResponse?: () => Response) {
    const json = (p: unknown, status = 200) =>
      new Response(JSON.stringify(p), { status, headers: { "Content-Type": "application/json" } });
    setConsoleApiDeps({
      legacyApi: legacy(),
      fetchFn: vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        const url = String(input);
        if (url.endsWith("/projects")) return json([]);
        if (url.endsWith("/conversations")) return json([view.conversation]);
        if (url.includes("/conversations/C")) return json(view);
        if (url.endsWith("/uploads") && init?.method === "POST" && uploadResponse) return uploadResponse();
        if (url.includes("/stream")) {
          return new Response("", { status: 200, headers: { "Content-Type": "text/event-stream" } });
        }
        return json({});
      }),
    });
  }

  it("restores the chosen recipients and order after a reload", async () => {
    install();
    const first = useConsoleController();
    await first.init();
    expect(first.draftRecipients.value).toBeNull();
    first.setDraftOrder(["C.m3", "C.m1", "C.m2"]);
    first.setDraftRecipients(["C.m3", "C.m2"]);

    const second = useConsoleController();
    await second.init();
    expect(second.draftRecipients.value).toEqual(["C.m3", "C.m2"]);
    expect(second.draftOrder.value).toEqual(["C.m3", "C.m1", "C.m2"]);
  });

  it("reports an upload failure beside the attachments, not in the global banner", async () => {
    install(() =>
      new Response(JSON.stringify({ code: "too_large", reason: "文件超过大小上限", hint: "请压缩后再试" }), {
        status: 413, headers: { "Content-Type": "application/json" },
      }),
    );
    const ctrl = useConsoleController();
    await ctrl.init();
    await ctrl.uploadFiles([new File(["x"], "big.zip")]);
    expect(ctrl.attachmentError.value).toContain("big.zip");
    expect(ctrl.errorBanner.value).toBeNull();
    expect(ctrl.uploadingCount.value).toBe(0);
    ctrl.clearAttachmentError();
    expect(ctrl.attachmentError.value).toBeNull();
  });
});
