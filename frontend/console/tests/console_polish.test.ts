import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  ConsoleApiFailure,
  setConsoleApiDeps,
  type LegacyApiModule,
} from "../src/api/consoleApi";
import ConversationItem from "../src/components/ConversationItem.vue";
import MemberModal from "../src/components/MemberModal.vue";
import ModelEffortSelect from "../src/components/ModelEffortSelect.vue";
import NewConversationModal from "../src/components/NewConversationModal.vue";
import QuotaModal from "../src/components/QuotaModal.vue";
import RecipientChips from "../src/components/RecipientChips.vue";
import RightContextPanel from "../src/components/RightContextPanel.vue";
import LiveConsoleApp from "../src/LiveConsoleApp.vue";
import type {
  ConversationSummary,
  ConversationView,
  MemberView,
  ModelDirectoryView,
  VendorQuotaInfo,
} from "../src/types/console";
import {
  defaultEffortLabel,
  defaultModelLabel,
  resolveMemberSettings,
  vendorDirectory,
} from "../src/utils/modelOptions";

function member(id: string, vendor: MemberView["vendor"], extra: Partial<MemberView> = {}): MemberView {
  return {
    id, vendor, model: null, effort: null, name: null, status: "idle", reason: null,
    resets_at: null, generation: 1, delegate: "unverified", ...extra,
  };
}

function model(id: string, name: string, extra: Record<string, unknown> = {}) {
  return {
    key: id, id, name, traits: null, efforts: ["low", "high"], default_effort: "low",
    is_default: false, cautious: false, availability: "available", ...extra,
  };
}

const DIRECTORY: ModelDirectoryView = {
  generated_at: "2026-12-15T08:00:00Z",
  pools: [],
  vendors: [
    {
      vendor: "claude", default_model: "sonnet-id", default_problem: null, list_error: null,
      models: [model("sonnet-id", "Sonnet"), model("opus-id", "Opus", { cautious: true })],
    },
    {
      vendor: "codex", default_model: null, default_problem: null, list_error: null,
      models: [model("gpt-5", "GPT-5", { default_effort: null })],
    },
  ],
};

const QUOTAS: VendorQuotaInfo[] = [
  {
    vendor: "claude", displayName: "Claude", defaultModel: "sonnet-id", availableModels: [],
    capability: "unverified", fiveHourUsedPct: null, fiveHourResetsAt: null,
    weeklyUsedPct: null, weeklyResetsAt: null, estimated: false,
  },
];

afterEach(() => {
  document.body.innerHTML = "";
});

describe("default value labels", () => {
  it("names what the defaults resolve to and never invents a model", () => {
    const claude = vendorDirectory(DIRECTORY, "claude");
    const codex = vendorDirectory(DIRECTORY, "codex");
    expect(defaultModelLabel(claude)).toBe("Sonnet");
    expect(defaultEffortLabel(claude, null)).toBe("low");
    expect(defaultModelLabel(codex)).toBe("CLI 自带默认");
    expect(defaultEffortLabel(codex, null)).toBe("CLI 自带默认");
    expect(defaultModelLabel(undefined)).toBe("CLI 自带默认");
    expect(resolveMemberSettings(claude, { model: null, effort: null })).toEqual({
      model: "Sonnet", effort: "low",
    });
    expect(resolveMemberSettings(claude, { model: "opus-id", effort: "max" })).toEqual({
      model: "Opus", effort: "max",
    });
  });

  it("shows the vendor's default effort where the model lists it", () => {
    const withEffort: ModelDirectoryView = {
      ...DIRECTORY,
      vendors: [{ ...DIRECTORY.vendors[0]!, default_effort: "high" }, DIRECTORY.vendors[1]!],
    };
    const claude = vendorDirectory(withEffort, "claude");
    expect(defaultEffortLabel(claude, null)).toBe("high");
    expect(defaultEffortLabel(claude, "opus-id")).toBe("high");
    const unsupported = vendorDirectory(
      { ...withEffort, vendors: [{ ...withEffort.vendors[0]!, default_effort: "max" }] },
      "claude",
    );
    expect(defaultEffortLabel(unsupported, null)).toBe("low"); // falls back silently
    const wrapper = mount(ModelEffortSelect, {
      attachTo: document.body,
      props: { vendor: "claude", directory: withEffort, model: null, effort: null, idPrefix: "t" },
    });
    expect(wrapper.get("#t-effort").text()).toContain("跟随默认 · high");
    wrapper.unmount();
  });

  it("shows the resolved value in the follow-default entry and when it is selected", async () => {
    const wrapper = mount(ModelEffortSelect, {
      attachTo: document.body,
      props: { vendor: "claude", directory: DIRECTORY, model: null, effort: null, idPrefix: "t" },
    });
    expect(wrapper.get("#t-model").text()).toContain("跟随默认 · Sonnet");
    expect(wrapper.get("#t-effort").text()).toContain("跟随默认 · low");
    wrapper.unmount();
  });
});

describe("model and quota page", () => {
  function mountQuota(extra: Record<string, unknown> = {}) {
    return mount(QuotaModal, {
      attachTo: document.body,
      props: { open: true, quotas: QUOTAS, directory: DIRECTORY, ...extra },
    });
  }

  it("does not show the unverified capability", () => {
    const wrapper = mountQuota();
    expect(wrapper.text()).not.toContain("未验证");
    expect(wrapper.text()).not.toContain("能力");
    wrapper.unmount();
  });

  it("offers 'no default' first and clears the default with null", async () => {
    const wrapper = mountQuota();
    await wrapper.get("#default-model-claude").trigger("click");
    const options = wrapper.findAll('[role="option"]');
    expect(options[0]!.text()).toBe("不设置（用 CLI 自带默认）");
    await options[0]!.trigger("click");
    expect(wrapper.emitted("setDefault")).toEqual([["claude", null, false, null]]);
    wrapper.unmount();
  });

  it("sets a normal model directly", async () => {
    const wrapper = mountQuota({
      directory: {
        ...DIRECTORY,
        vendors: [{ ...DIRECTORY.vendors[0]!, default_model: null }, DIRECTORY.vendors[1]!],
      },
    });
    await wrapper.get("#default-model-claude").trigger("click");
    await wrapper.findAll('[role="option"]')[1]!.trigger("click");
    expect(wrapper.emitted("setDefault")).toEqual([["claude", "sonnet-id", false, null]]);
    wrapper.unmount();
  });

  it("asks before a cautious model and sends confirm_cautious only after the yes", async () => {
    const wrapper = mountQuota();
    await wrapper.get("#default-model-claude").trigger("click");
    const options = wrapper.findAll('[role="option"]');
    expect(options[2]!.text()).toContain("昂贵");
    await options[2]!.trigger("click");
    expect(wrapper.emitted("setDefault")).toBeUndefined();
    expect(wrapper.find('[role="alertdialog"]').exists()).toBe(true);
    const confirm = wrapper.findAll('[role="alertdialog"] button').find((b) => b.text().includes("确认"));
    await confirm!.trigger("click");
    expect(wrapper.emitted("setDefault")).toEqual([["claude", "opus-id", true, null]]);
    wrapper.unmount();
  });

  it("sets and clears the default effort, keeping the model", async () => {
    const wrapper = mountQuota();
    await wrapper.get("#default-effort-claude").trigger("click");
    const options = wrapper.findAll('[role="option"]');
    expect(options.map((o) => o.text())).toEqual(["CLI 自带默认", "low", "high"]);
    await options[2]!.trigger("click");
    expect(wrapper.emitted("setDefault")).toEqual([["claude", "sonnet-id", false, "high"]]);
    wrapper.unmount();
    const saved = mountQuota({
      directory: {
        ...DIRECTORY,
        vendors: [{ ...DIRECTORY.vendors[0]!, default_effort: "high" }, DIRECTORY.vendors[1]!],
      },
    });
    expect(saved.text()).toMatch(/sonnet-id\s*·\s*high/);
    await saved.get("#default-effort-claude").trigger("click");
    await saved.findAll('[role="option"]')[0]!.trigger("click");
    expect(saved.emitted("setDefault")).toEqual([["claude", "sonnet-id", false, null]]);
    saved.unmount();
  });

  it("keeps the saved effort when the new model lists it and drops it otherwise", async () => {
    const wrapper = mountQuota({
      directory: {
        ...DIRECTORY,
        vendors: [
          {
            ...DIRECTORY.vendors[0]!,
            default_effort: "high",
            models: [
              model("sonnet-id", "Sonnet"),
              model("haiku-id", "Haiku", { efforts: ["low"] }),
              model("mid-id", "Mid", { efforts: ["low", "high"] }),
            ],
          },
          DIRECTORY.vendors[1]!,
        ],
      },
    });
    await wrapper.get("#default-model-claude").trigger("click");
    await wrapper.findAll('[role="option"]')[2]!.trigger("click"); // Haiku: no high
    await wrapper.get("#default-model-claude").trigger("click");
    await wrapper.findAll('[role="option"]')[3]!.trigger("click"); // Mid: has high
    expect(wrapper.emitted("setDefault")).toEqual([
      ["claude", "haiku-id", false, null],
      ["claude", "mid-id", false, "high"],
    ]);
    wrapper.unmount();
  });

  it("cancelling the cautious prompt changes nothing, and failures are shown", async () => {
    const wrapper = mountQuota({ defaultError: "该型号需要确认" });
    expect(wrapper.get('[role="alert"]').text()).toBe("该型号需要确认");
    await wrapper.get("#default-model-claude").trigger("click");
    await wrapper.findAll('[role="option"]')[2]!.trigger("click");
    const cancel = wrapper.findAll('[role="alertdialog"] button').find((b) => b.text() === "取消");
    await cancel!.trigger("click");
    expect(wrapper.find('[role="alertdialog"]').exists()).toBe(false);
    expect(wrapper.emitted("setDefault")).toBeUndefined();
    wrapper.unmount();
  });
});

describe("recipient chip checkboxes", () => {
  const members = [member("C.m1", "claude"), member("C.m2", "codex")];

  function mountChips(selected: string[] = ["C.m1"]) {
    return mount(RecipientChips, {
      attachTo: document.body,
      props: { members, order: ["C.m1", "C.m2"], selected, directory: DIRECTORY },
    });
  }

  it("toggles a recipient with its checkbox without opening the settings", async () => {
    const wrapper = mountChips();
    const boxes = wrapper.findAll("input.chip-check");
    expect(boxes.map((b) => (b.element as HTMLInputElement).checked)).toEqual([true, false]);
    expect(boxes[1]!.attributes("aria-label")).toBe("本条消息发给 Codex");
    await boxes[1]!.setValue(true);
    expect(wrapper.emitted("change")?.[0]?.[0]).toEqual({
      order: ["C.m1", "C.m2"], selected: ["C.m1", "C.m2"],
    });
    expect(wrapper.find(".member-popover").exists()).toBe(false);
    wrapper.unmount();
  });

  it("opens the settings from the name by click or keyboard", async () => {
    const wrapper = mountChips();
    await wrapper.findAll(".chip-name")[0]!.trigger("click");
    expect(wrapper.find(".member-popover").exists()).toBe(true);
    await wrapper.findAll(".chip-name")[0]!.trigger("keydown", { key: "Escape" });
    expect(wrapper.find(".member-popover").exists()).toBe(false);
    await wrapper.findAll(".chip-name")[1]!.trigger("keydown", { key: "Enter" });
    expect(wrapper.find(".member-popover").exists()).toBe(true);
    wrapper.unmount();
  });

  it("keeps the popover checkbox in step with the chip checkbox", async () => {
    const wrapper = mountChips();
    await wrapper.findAll(".chip-name")[1]!.trigger("click");
    const popoverBox = wrapper.get(".popover-check input").element as HTMLInputElement;
    expect(popoverBox.checked).toBe(false);
    await wrapper.setProps({ selected: ["C.m1", "C.m2"] });
    expect((wrapper.get(".popover-check input").element as HTMLInputElement).checked).toBe(true);
    await wrapper.get(".popover-check input").setValue(false);
    expect(wrapper.emitted("change")?.[0]?.[0]).toEqual({
      order: ["C.m1", "C.m2"], selected: ["C.m1"],
    });
    wrapper.unmount();
  });
});

describe("new conversation with a new project", () => {
  const projects = [{ id: "P1", title: "Alpha", path: "D:\\alpha" }];

  it("shows the project fields when 'new project' is chosen and emits the project body", async () => {
    const wrapper = mount(NewConversationModal, { props: { open: false, projects } });
    await wrapper.setProps({ open: true });
    const select = wrapper.get("#new-conv-project");
    expect(select.findAll("option").at(-1)!.text()).toBe("＋ 新建项目…");
    expect(wrapper.find("#new-conv-path").exists()).toBe(false);
    await select.setValue("__new__");
    expect(wrapper.find("#new-conv-path").exists()).toBe(true);
    expect(wrapper.find('[data-testid="new-project-browse"]').exists()).toBe(true);
    // No path yet: creating is blocked.
    expect(wrapper.get('button[type="submit"]').attributes("disabled")).toBeDefined();
    await wrapper.get("#new-conv-path").setValue("  D:\\new  ");
    await wrapper.get("#new-conv-project-name").setValue("Fresh");
    await wrapper.get("form").trigger("submit");
    const [body, , project] = wrapper.emitted("submit")![0] as unknown as [
      { project: string | null }, unknown, { path: string; title: string | null },
    ];
    expect(body.project).toBeNull();
    expect(project).toEqual({ path: "D:\\new", title: "Fresh" });
  });

  it("fills the path from the folder picker", async () => {
    const fetchFn = vi.fn(async () =>
      new Response(JSON.stringify({ path: "D:\\picked" }), {
        headers: { "Content-Type": "application/json" },
      }));
    setConsoleApiDeps({ legacyApi: legacyMock(), fetchFn });
    const wrapper = mount(NewConversationModal, { props: { open: false, projects } });
    await wrapper.setProps({ open: true });
    await wrapper.get("#new-conv-project").setValue("__new__");
    await wrapper.get('[data-testid="new-project-browse"]').trigger("click");
    await flushPromises();
    expect((wrapper.get("#new-conv-path").element as HTMLInputElement).value).toBe("D:\\picked");
    setConsoleApiDeps(null);
  });

  it("opened beside a project, names the project in text and has no project choice", async () => {
    const wrapper = mount(NewConversationModal, {
      props: { open: false, projects, defaultProjectId: "P1" },
    });
    await wrapper.setProps({ open: true });
    expect(wrapper.find("#new-conv-project").exists()).toBe(false);
    expect(wrapper.get('[data-testid="locked-project"]').text()).toContain("Alpha");
    await wrapper.get("form").trigger("submit");
    expect(wrapper.emitted("submit")![0]![0]).toMatchObject({ project: "P1" });
    expect((wrapper.emitted("submit")![0] as unknown[])[2]).toBeUndefined();
  });

  it("shows why creating failed", async () => {
    const wrapper = mount(NewConversationModal, {
      props: { open: true, projects, error: "目录不存在" },
    });
    expect(wrapper.get('[role="alert"]').text()).toContain("目录不存在");
  });
});

describe("right panel members", () => {
  it("shows vendor, model and effort from the defaults, no unverified, and a settings button", async () => {
    const wrapper = mount(RightContextPanel, {
      props: {
        show: true,
        members: [member("C.m1", "claude"), member("C.m2", "codex", { model: "gpt-5", effort: "high" })],
        delegations: [],
        project: null,
        directory: DIRECTORY,
      },
    });
    const text = wrapper.text();
    expect(text).toContain("Claude · Sonnet · low");
    expect(text).toContain("Codex · GPT-5 · high");
    expect(text).not.toContain("未验证");
    expect(text).toContain("空闲");
    const buttons = wrapper.findAll(".member-settings-btn");
    expect(buttons).toHaveLength(2);
    expect(buttons[0]!.attributes("aria-label")).toBe("Claude 设置");
    await buttons[1]!.trigger("click");
    expect(wrapper.emitted("editMember")).toEqual([["C.m2"]]);
  });

  it("says the CLI default when Orchestra knows nothing", () => {
    const wrapper = mount(RightContextPanel, {
      props: { show: true, members: [member("C.m1", "claude")], delegations: [], project: null },
    });
    expect(wrapper.text()).toContain("Claude · CLI 自带默认 · CLI 自带默认");
  });

  it("MemberModal in edit mode keeps typed values when the member refreshes", async () => {
    const wrapper = mount(MemberModal, {
      props: { open: false, editingMember: member("C.m1", "claude", { name: "A" }), directory: DIRECTORY },
    });
    await wrapper.setProps({ open: true });
    await wrapper.get("#member-name-input").setValue("B");
    await wrapper.setProps({ editingMember: member("C.m1", "claude", { name: "A", generation: 2 }) });
    expect((wrapper.get("#member-name-input").element as HTMLInputElement).value).toBe("B");
    await wrapper.get("form").trigger("submit");
    expect(wrapper.emitted("update")?.[0]?.[0]).toMatchObject({ memberId: "C.m1", name: "B" });
  });
});

describe("conversation menu", () => {
  const conv: ConversationSummary = {
    id: "C-1", title: "旧标题", project: null, hidden: false, busy: false, latest_seq: 1,
  };

  function mountItem(actions: Record<string, ReturnType<typeof vi.fn>>) {
    return mount(ConversationItem, {
      attachTo: document.body,
      props: { conversation: conv, selected: false, actions: actions as never },
    });
  }

  const ok = () => vi.fn(async () => null as string | null);

  it("renames in place: Enter saves, composing Enter does not, Escape cancels", async () => {
    const rename = ok();
    const wrapper = mountItem({ rename, suggestTitle: ok(), remove: ok() });
    await wrapper.get(".conv-menu-btn").trigger("click");
    const items = wrapper.findAll('[role="menuitem"]');
    expect(items.map((i) => i.text())).toEqual(["重命名", "AI 命名", "删除"]);
    await items[0]!.trigger("click");
    const input = wrapper.get("input.conv-rename");
    expect((input.element as HTMLInputElement).value).toBe("旧标题");
    await input.setValue("新标题");
    await input.trigger("keydown", { key: "Enter", isComposing: true });
    expect(rename).not.toHaveBeenCalled();
    await input.trigger("keydown", { key: "Enter" });
    await flushPromises();
    expect(rename).toHaveBeenCalledWith("C-1", "新标题");
    expect(wrapper.find("input.conv-rename").exists()).toBe(false);

    await wrapper.get(".conv-menu-btn").trigger("click");
    await wrapper.findAll('[role="menuitem"]')[0]!.trigger("click");
    await wrapper.get("input.conv-rename").trigger("keydown", { key: "Escape" });
    expect(wrapper.find("input.conv-rename").exists()).toBe(false);
    expect(rename).toHaveBeenCalledTimes(1);
    wrapper.unmount();
  });

  it("shows progress and the backend reason for AI naming", async () => {
    let finish!: (v: string | null) => void;
    const suggestTitle = vi.fn(() => new Promise<string | null>((r) => { finish = r; }));
    const wrapper = mountItem({ rename: ok(), suggestTitle, remove: ok() });
    await wrapper.get(".conv-menu-btn").trigger("click");
    await wrapper.findAll('[role="menuitem"]')[1]!.trigger("click");
    expect(wrapper.get('[role="status"]').text()).toContain("AI 命名中");
    finish("没有可用的成员");
    await flushPromises();
    expect(wrapper.find('[role="status"]').exists()).toBe(false);
    expect(wrapper.get('[role="alert"]').text()).toContain("没有可用的成员");
    wrapper.unmount();
  });

  it("confirms in place before deleting and shows a refusal", async () => {
    const remove = vi.fn(async () => "成员正在工作。请先停止" as string | null);
    const wrapper = mountItem({ rename: ok(), suggestTitle: ok(), remove });
    await wrapper.get(".conv-menu-btn").trigger("click");
    await wrapper.findAll('[role="menuitem"]')[2]!.trigger("click");
    expect(remove).not.toHaveBeenCalled();
    expect(wrapper.get('[role="alertdialog"]').text()).toContain("旧标题");
    await wrapper.get('[role="alertdialog"] .danger').trigger("click");
    await flushPromises();
    expect(remove).toHaveBeenCalledWith("C-1");
    expect(wrapper.get('[role="alert"]').text()).toContain("成员正在工作");
    wrapper.unmount();
  });

  it("has no menu without actions and Escape closes the menu", async () => {
    const bare = mount(ConversationItem, { props: { conversation: conv, selected: false } });
    expect(bare.find(".conv-menu-btn").exists()).toBe(false);
    const wrapper = mountItem({ rename: ok(), suggestTitle: ok(), remove: ok() });
    await wrapper.get(".conv-menu-btn").trigger("click");
    await wrapper.get('[role="menu"]').trigger("keydown", { key: "Escape" });
    expect(wrapper.find('[role="menu"]').exists()).toBe(false);
    wrapper.unmount();
  });
});

function legacyMock(): LegacyApiModule {
  return {
    findToken: vi.fn(async () => "test-token"),
    setToken: vi.fn(),
    forgetToken: vi.fn(),
    headers: vi.fn((extra?: Record<string, string>) => ({
      Authorization: "Bearer test-token",
      "X-Orchestra-Entry": "console",
      ...(extra ?? {}),
    })),
    failureOf: vi.fn(async (response: Response) => {
      const body = (await response.json()) as { code?: string; reason?: string; hint?: string };
      return new ConsoleApiFailure(
        body.hint ? `${body.reason}。${body.hint}` : (body.reason ?? `HTTP ${response.status}`),
        { status: response.status, code: body.code ?? "", hint: body.hint ?? "" },
      );
    }),
  };
}

function json(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status, headers: { "Content-Type": "application/json" },
  });
}

function view(id: string, title: string, members: MemberView[] = []): ConversationView {
  return {
    conversation: { id, title, project: null, hidden: false, busy: false, latest_seq: 3 },
    project: null,
    members,
    messages: [],
    turns: [],
    delegations: [],
    approvals: [],
    latest_seq: 3,
  };
}

interface Call { method: string; url: string; body: unknown }

describe("live console wiring", () => {
  let calls: Call[];
  let routes: (call: Call) => Response | undefined;
  let convs: ConversationSummary[];
  let projects: Array<{ id: string; title: string; path: string }>;

  beforeEach(() => {
    window.localStorage.clear();
    calls = [];
    convs = [view("C-1", "第一个").conversation, view("C-2", "第二个").conversation];
    projects = [];
    routes = () => undefined;
    const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = init?.method ?? "GET";
      const call: Call = {
        method, url, body: typeof init?.body === "string" ? JSON.parse(init.body) : undefined,
      };
      calls.push(call);
      const custom = routes(call);
      if (custom) return custom;
      if (url.includes("/stream")) {
        return new Response("", { status: 200, headers: { "Content-Type": "text/event-stream" } });
      }
      if (url.endsWith("/api/v1/models")) return json(DIRECTORY);
      if (url.endsWith("/api/v1/quota")) return json({ vendors: [] });
      if (url.endsWith("/console/projects") && method === "GET") return json(projects);
      if (url.endsWith("/console/conversations") && method === "GET") {
        return json(convs.filter((c) => !c.hidden));
      }
      const one = /\/console\/conversations\/(C-\d)(\?.*)?$/.exec(url);
      if (one && method === "GET") {
        return json(view(one[1]!, convs.find((c) => c.id === one[1])?.title ?? "", [
          member(`${one[1]}.m1`, "claude"),
        ]));
      }
      return json({});
    });
    setConsoleApiDeps({ legacyApi: legacyMock(), fetchFn });
  });

  afterEach(() => {
    setConsoleApiDeps(null);
  });

  async function openMenu(wrapper: ReturnType<typeof mount>, title: string, item: number) {
    const row = wrapper.findAll(".conv-item").find((r) => r.text().includes(title))!;
    await row.get(".conv-menu-btn").trigger("click");
    await row.findAll('[role="menuitem"]')[item]!.trigger("click");
    return row;
  }

  it("renames through PATCH title and refreshes the list", async () => {
    routes = (c) => {
      if (c.method === "PATCH") {
        convs = convs.map((x) => (x.id === "C-2" ? { ...x, title: "改好了" } : x));
        return json(convs[1]);
      }
      return undefined;
    };
    const wrapper = mount(LiveConsoleApp, { attachTo: document.body });
    await flushPromises();
    const row = await openMenu(wrapper, "第二个", 0);
    await row.get("input.conv-rename").setValue("改好了");
    await row.get("input.conv-rename").trigger("keydown", { key: "Enter" });
    await flushPromises();
    const patch = calls.find((c) => c.method === "PATCH")!;
    expect(patch.url).toMatch(/\/conversations\/C-2$/);
    expect(patch.body).toEqual({ title: "改好了" });
    expect(wrapper.text()).toContain("改好了");
    wrapper.unmount();
  });

  it("asks the service to name the conversation", async () => {
    routes = (c) => {
      if (c.url.endsWith("/conversations/C-1:suggest-title")) {
        convs = convs.map((x) => (x.id === "C-1" ? { ...x, title: "AI 起的名字" } : x));
        return json({ title: "AI 起的名字", model: "claude" });
      }
      return undefined;
    };
    const wrapper = mount(LiveConsoleApp, { attachTo: document.body });
    await flushPromises();
    await openMenu(wrapper, "第一个", 1);
    await flushPromises();
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/conversations/C-1:suggest-title"))).toBe(true);
    expect(wrapper.text()).toContain("AI 起的名字");
    wrapper.unmount();
  });

  it("shows the backend reason when AI naming fails", async () => {
    routes = (c) =>
      c.url.endsWith(":suggest-title")
        ? json({ code: "no_member", reason: "没有成员可用于命名", hint: "先添加成员" }, 503)
        : undefined;
    const wrapper = mount(LiveConsoleApp, { attachTo: document.body });
    await flushPromises();
    const row = await openMenu(wrapper, "第一个", 1);
    await flushPromises();
    expect(row.get('[role="alert"]').text()).toContain("没有成员可用于命名");
    wrapper.unmount();
  });

  it("deletes with hidden:true, and the open conversation returns to the empty workbench", async () => {
    routes = (c) => {
      if (c.method === "PATCH") {
        convs = convs.map((x) => (x.id === "C-1" ? { ...x, hidden: true } : x));
        return json(convs[0]);
      }
      return undefined;
    };
    const wrapper = mount(LiveConsoleApp, { attachTo: document.body });
    await flushPromises();
    expect(wrapper.find(".conv-item .wide.selected").text()).toContain("第一个");
    const row = await openMenu(wrapper, "第一个", 2);
    expect(calls.some((c) => c.method === "PATCH")).toBe(false);
    await row.get('[role="alertdialog"] .danger').trigger("click");
    await flushPromises();
    expect(calls.find((c) => c.method === "PATCH")!.body).toEqual({ hidden: true });
    expect(wrapper.text()).not.toContain("第一个");
    expect(wrapper.find(".conv-item .wide.selected").exists()).toBe(false);
    expect(calls.some((c) => /\/conversations\/C-2(\?.*)?$/.test(c.url) && c.method === "GET")).toBe(false);
    wrapper.unmount();
  });

  it("shows the 409 reason in place when a delete is refused", async () => {
    routes = (c) =>
      c.method === "PATCH"
        ? json({ code: "conversation_busy", reason: "成员正在工作", hint: "先停止本轮" }, 409)
        : undefined;
    const wrapper = mount(LiveConsoleApp, { attachTo: document.body });
    await flushPromises();
    const row = await openMenu(wrapper, "第二个", 2);
    await row.get('[role="alertdialog"] .danger').trigger("click");
    await flushPromises();
    const text = row.get('[role="alert"]').text();
    expect(text).toContain("成员正在工作");
    expect(text).toContain("先停止本轮");
    expect(wrapper.text()).toContain("第二个");
    wrapper.unmount();
  });

  async function openNewConv(wrapper: ReturnType<typeof mount>) {
    await wrapper.get(".new-chat").trigger("click");
    await wrapper.get("#new-conv-project").setValue("__new__");
    await wrapper.get("#new-conv-path").setValue("D:\\proj");
  }

  it("creates the project first and then the conversation inside it", async () => {
    routes = (c) => {
      if (c.method === "POST" && c.url.endsWith("/console/projects")) {
        projects = [{ id: "P-1", title: "proj", path: "D:\\proj" }];
        return json(projects[0]);
      }
      if (c.method === "POST" && c.url.endsWith("/console/conversations")) {
        return json({ id: "C-2", title: null, project: "P-1", hidden: false, busy: false, latest_seq: 1 });
      }
      return undefined;
    };
    const wrapper = mount(LiveConsoleApp, { attachTo: document.body });
    await flushPromises();
    await openNewConv(wrapper);
    await wrapper.get("form").trigger("submit");
    await flushPromises();
    const posts = calls.filter((c) => c.method === "POST").map((c) => c.url.split("/console/")[1]);
    expect(posts.slice(0, 2)).toEqual(["projects", "conversations"]);
    const conv = calls.find((c) => c.method === "POST" && c.url.endsWith("/console/conversations"))!;
    expect(conv.body).toMatchObject({ project: "P-1" });
    expect(wrapper.find("#new-conv-project").exists()).toBe(false);
    wrapper.unmount();
  });

  it("does not create a conversation when the project fails, and says why", async () => {
    routes = (c) =>
      c.method === "POST" && c.url.endsWith("/console/projects")
        ? json({ code: "bad_path", reason: "目录不存在", hint: "检查路径" }, 400)
        : undefined;
    const wrapper = mount(LiveConsoleApp, { attachTo: document.body });
    await flushPromises();
    await openNewConv(wrapper);
    await wrapper.get("form").trigger("submit");
    await flushPromises();
    expect(calls.some((c) => c.method === "POST" && c.url.endsWith("/console/conversations"))).toBe(false);
    expect(wrapper.find("#new-conv-project").exists()).toBe(true);
    expect(wrapper.text()).toContain("目录不存在");
    wrapper.unmount();
  });

  it("sets and clears a vendor default through PUT and DELETE", async () => {
    const wrapper = mount(LiveConsoleApp, { attachTo: document.body });
    await flushPromises();
    const quotaBtn = wrapper.findAll(".nav-rail .foot button").find((b) => b.text().includes("模型与额度"))!;
    await quotaBtn.trigger("click");
    await flushPromises();
    await wrapper.get("#default-model-codex").trigger("click");
    await wrapper.findAll('[role="listbox"] [role="option"]')[1]!.trigger("click");
    await flushPromises();
    const put = calls.find((c) => c.method === "PUT" && c.url.includes("/models/defaults/codex"))!;
    expect(put.body).toEqual({ model: "gpt-5", confirm_cautious: false, effort: null });

    await wrapper.get("#default-model-claude").trigger("click");
    await wrapper.findAll('[role="listbox"] [role="option"]')[0]!.trigger("click");
    await flushPromises();
    expect(calls.some((c) => c.method === "DELETE" && c.url.endsWith("/models/defaults/claude"))).toBe(true);
    wrapper.unmount();
  });

  it("opens a member settings dialog from the right panel and saves via PATCH", async () => {
    const wrapper = mount(LiveConsoleApp, { attachTo: document.body });
    await flushPromises();
    await wrapper.get('button[aria-label="切换协作右栏"]').trigger("click");
    await wrapper.get(".member-settings-btn").trigger("click");
    const dialog = wrapper.get('[aria-label="修改成员设置"]');
    expect(dialog.text()).toContain("跟随默认 · Sonnet");
    await dialog.get("#member-name-input").setValue("架构师");
    await dialog.get("form").trigger("submit");
    await flushPromises();
    const patch = calls.find((c) => c.method === "PATCH" && c.url.includes("/members/"))!;
    expect(patch.url).toContain("C-1.m1");
    expect(patch.body).toMatchObject({ name: "架构师" });
    expect(wrapper.find('[aria-label="修改成员设置"]').exists()).toBe(false);
    wrapper.unmount();
  });
});
