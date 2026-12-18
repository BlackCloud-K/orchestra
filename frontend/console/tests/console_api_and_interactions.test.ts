import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import conversationList from "../../../tests/fixtures/console/conversation_list.json";
import conversationView from "../../../tests/fixtures/console/conversation_view.json";
import conversationViewAfterReveal from "../../../tests/fixtures/console/conversation_view_after_reveal.json";
import errorApprovalExpired from "../../../tests/fixtures/console/error_approval_expired.json";
import errorApprovalOldTurn from "../../../tests/fixtures/console/error_approval_old_turn.json";
import errorConsoleDisabled from "../../../tests/fixtures/console/error_console_disabled.json";
import errorConversationBusy from "../../../tests/fixtures/console/error_conversation_busy.json";
import postResultInjected from "../../../tests/fixtures/console/post_result_injected.json";
import postResultQueued from "../../../tests/fixtures/console/post_result_queued.json";
import postResultUnknown from "../../../tests/fixtures/console/post_result_unknown.json";
import resolveAllowed from "../../../tests/fixtures/console/resolve_allowed.json";
import {
  ConsoleApiFailure,
  consoleApi,
  setConsoleApiDeps,
  type LegacyApiModule,
} from "../src/api/consoleApi";
import ComposerDock from "../src/components/ComposerDock.vue";
import ConversationSettingsModal from "../src/components/ConversationSettingsModal.vue";
import UploadImage from "../src/components/UploadImage.vue";
import MemberModal from "../src/components/MemberModal.vue";
import LiveConsoleApp from "../src/LiveConsoleApp.vue";
import type { ConversationView, MemberView } from "../src/types/console";
import { mergeConversationView } from "../src/utils/timeline";

function makeLegacyMock(initialToken: string | null = "test-token"): LegacyApiModule {
  let token = initialToken;
  return {
    findToken: vi.fn(async () => token),
    setToken: vi.fn((val: string) => {
      token = val;
    }),
    forgetToken: vi.fn(() => {
      token = null;
    }),
    headers: vi.fn((extra?: Record<string, string>) => ({
      Authorization: `Bearer ${token ?? ""}`,
      "X-Orchestra-Entry": "console",
      ...(extra ?? {}),
    })),
    failureOf: vi.fn(async (response: Response) => {
      const body = (await response.json()) as {
        code?: string;
        reason?: string;
        hint?: string;
      };
      const text = body.hint ? `${body.reason}。${body.hint}` : (body.reason ?? `HTTP ${response.status}`);
      return new ConsoleApiFailure(text, {
        status: response.status,
        code: body.code ?? "",
        hint: body.hint ?? "",
      });
    }),
  };
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("consoleApi adapter & error fixtures", () => {
  afterEach(() => {
    setConsoleApiDeps(null);
  });



  it("only requests the uploaded image ID for permitted Markdown references", async () => {
    const fetchFn = vi.fn(async () => new Response("image", {
      headers: { "Content-Type": "image/png" },
    }));
    setConsoleApiDeps({ legacyApi: makeLegacyMock(), fetchFn });

    await expect(consoleApi.fetchFileBlob(".orchestra/uploads/U-0123456789abcdef/image.png"))
      .resolves.toMatchObject({ type: "image/png" });
    await expect(consoleApi.fetchFileBlob(".orchestra/render/image.png")).rejects.toThrow();
    expect(fetchFn).toHaveBeenCalledExactlyOnceWith(
      "/api/v1/console/uploads/U-0123456789abcdef/image",
      expect.objectContaining({ headers: expect.objectContaining({ Authorization: "Bearer test-token" }) }),
    );
  });

  it("accepts the empty W6 stop response", async () => {
    const fetchFn = vi.fn(async () => new Response(null, { status: 202 }));
    setConsoleApiDeps({ legacyApi: makeLegacyMock(), fetchFn });

    await expect(consoleApi.stopTurn("C-0001.t1")).resolves.toBeUndefined();
    expect(fetchFn).toHaveBeenCalledWith("/api/v1/console/turns/C-0001.t1:stop", expect.objectContaining({
      method: "POST",
    }));
  });

  it("routes W6 readiness and split text frames independently", async () => {
    const encoder = new TextEncoder();
    const frame = { turn: "C-0001.t1", offset: 0, text: "你好", seq: 41 };
    const stream = new ReadableStream({
      start(controller) {
        for (const chunk of [
          'event: ready\r',
          '\ndata: {"seq":40}\r\n\r\n',
          `event: frame\r\ndata: ${JSON.stringify(frame)}\r\n\r\n`,
        ]) {
          controller.enqueue(encoder.encode(chunk));
        }
        controller.close();
      },
    });
    const fetchFn = vi.fn(async () => new Response(stream, {
      headers: { "Content-Type": "text/event-stream" },
    }));
    setConsoleApiDeps({ legacyApi: makeLegacyMock(), fetchFn });

    const onFrame = vi.fn();
    const onReady = vi.fn();
    const handle = consoleApi.openConversationStream("C-0001", { onFrame, onReady });
    try {
      await flushPromises();
      expect(onReady).toHaveBeenCalledOnce();
      expect(onFrame.mock.calls).toEqual([[frame]]);
      expect(fetchFn).toHaveBeenCalledWith(
        "/api/v1/console/conversations/C-0001/stream",
        expect.objectContaining({ headers: expect.objectContaining({
          Accept: "text/event-stream", Authorization: "Bearer test-token",
        }) }),
      );
    } finally {
      handle.stop();
    }
  });

  it("uses refreshed W6 quota vendor windows if the model directory has no readings", async () => {
    const reset = "2026-12-15T08:00:00Z";
    const fetchFn = vi.fn(async (input: RequestInfo | URL) => String(input).endsWith("/models")
      ? jsonResponse({ generated_at: reset, vendors: [], pools: [] })
      : jsonResponse({ vendors: [{
        vendor: "codex",
        windows: [{ name: "five_hour", used_percent: 62, resets_at: reset }],
        read_at: reset,
        paused_until: null,
        deferring: false,
      }] }));
    setConsoleApiDeps({ legacyApi: makeLegacyMock(), fetchFn });

    const result = await consoleApi.refreshQuotas();
    expect(result).toMatchObject([{ vendor: "codex", fiveHourUsedPct: 62, fiveHourResetsAt: reset }]);
  });

  it("maps W0 error fixtures to ConsoleApiFailure with reason and hint", async () => {
    const cases: Array<[unknown, number, string]> = [
      [errorConsoleDisabled, 404, "console.enabled is false"],
      [errorConversationBusy, 409, "cannot move"],
      [errorApprovalExpired, 409, "expired"],
      [errorApprovalOldTurn, 409, "already closed"],
    ];

    for (const [fixture, status, expectedText] of cases) {
      const legacy = makeLegacyMock("tok-1");
      const fetchFn = vi.fn(async () => jsonResponse(fixture, status));
      setConsoleApiDeps({ legacyApi: legacy, fetchFn });

      await expect(consoleApi.listConversations()).rejects.toMatchObject({
        status,
        message: expect.stringContaining(expectedText),
      });
    }
  });

  it("calls 13.7 endpoints with Authorization and X-Orchestra-Entry headers", async () => {
    const legacy = makeLegacyMock("tok-xyz");
    const calls: Array<{ url: string; method: string; headers: HeadersInit | undefined }> = [];
    const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      calls.push({ url, method: init?.method ?? "GET", headers: init?.headers });
      if (url.endsWith("/messages")) return jsonResponse(postResultInjected);
      if (url.endsWith(":resolve")) return jsonResponse(resolveAllowed);
      return jsonResponse([]);
    });
    setConsoleApiDeps({ legacyApi: legacy, fetchFn });

    await consoleApi.listProjects();
    await consoleApi.postMessage("C-0001", {
      client_key: "k1",
      text: "hello",
      recipients: ["C-0001.m1"],
      mode: "single",
    });
    await consoleApi.resolveApproval("C-0001.a1", "allow_once");

    expect(calls[0]?.url).toBe("/api/v1/console/projects");
    expect((calls[0]?.headers as Record<string, string>).Authorization).toBe("Bearer tok-xyz");
    expect((calls[0]?.headers as Record<string, string>)["X-Orchestra-Entry"]).toBe("console");
    expect(calls[1]?.url).toBe("/api/v1/console/conversations/C-0001/messages");
    expect(calls[2]?.url).toBe("/api/v1/console/approvals/C-0001.a1:resolve");
  });
});

it("displays a private attachment via a Blob URL and releases it on unmount", async () => {
  const createObjectURL = vi.fn(() => "blob:uploaded-image");
  const revokeObjectURL = vi.fn();
  const BlobUrl = class extends URL {};
  vi.stubGlobal("URL", Object.assign(BlobUrl, { createObjectURL, revokeObjectURL }));
  try {
    const blob = new Blob(["image"], { type: "image/png" });
    const fetchImageBlob = vi.fn(async () => blob);
    const wrapper = mount(UploadImage, {
      props: { upload: "U-0123456789abcdef", name: "figure.png", fetchImageBlob },
    });
    await flushPromises();
    expect(fetchImageBlob).toHaveBeenCalledExactlyOnceWith("U-0123456789abcdef");
    expect(createObjectURL).toHaveBeenCalledExactlyOnceWith(blob);
    expect(wrapper.get("img").attributes()).toMatchObject({
      src: "blob:uploaded-image", alt: "figure.png",
    });
    wrapper.unmount();
    expect(revokeObjectURL).toHaveBeenCalledExactlyOnceWith("blob:uploaded-image");
  } finally {
    vi.unstubAllGlobals();
  }
});

it("offers the native model ID when the catalog key is an alias", async () => {
  const wrapper = mount(MemberModal, {
    props: {
      open: true,
      directory: {
        generated_at: "2026-12-15T08:00:00Z",
        vendors: [{
          vendor: "claude",
          default_model: null,
          default_problem: null,
          list_error: null,
          models: [{
            key: "balanced",
            id: "claude-sonnet-4-5",
            name: "Sonnet",
            traits: null,
            efforts: [],
            default_effort: null,
            is_default: false,
            cautious: false,
            availability: "unknown",
          }],
        }],
        pools: [],
      },
    },
  });

  await wrapper.get("#member-model").trigger("click");
  const options = wrapper.findAll('[role="option"]');
  expect(options.map((o) => o.text())).toEqual(["跟随默认 · CLI 自带默认", "Sonnet"]);
  await options[1]!.trigger("click");
  await wrapper.get("form").trigger("submit");
  expect(wrapper.emitted("add")?.[0]?.[0]).toMatchObject({ model: "claude-sonnet-4-5" });
});

describe("mergeConversationView for after_seq reconnect & blind reveal", () => {
  it("updates sealed messages upon reveal without duplicating messages", () => {
    const before = conversationView as unknown as ConversationView;
    const after = conversationViewAfterReveal as unknown as ConversationView;

    // Simulate incremental delta containing only the revealed message(s)
    const revealedMsg = after.messages.find((m) => !m.sealed && m.revealed_seq !== null);
    expect(revealedMsg).toBeDefined();

    const delta: ConversationView = {
      ...after,
      messages: revealedMsg ? [revealedMsg] : after.messages,
    };

    const merged = mergeConversationView(before, delta, false);
    const matching = merged.messages.filter((m) => m.id === revealedMsg?.id);
    expect(matching).toHaveLength(1);
    expect(matching[0]?.sealed).toBe(false);
    expect(merged.latest_seq).toBeGreaterThanOrEqual(before.latest_seq);
  });
});

describe("ComposerDock recipients", () => {
  const members: MemberView[] = [
    {
      id: "C-0001.m1",
      vendor: "claude",
      model: "claude-sonnet",
      effort: null,
      name: "Claude",
      status: "idle",
      reason: null,
      resets_at: null,
      generation: 1,
      delegate: "unverified",
    },
    {
      id: "C-0001.m2",
      vendor: "codex",
      model: "gpt-5",
      effort: null,
      name: "Codex",
      status: "idle",
      reason: null,
      resets_at: null,
      generation: 1,
      delegate: "unverified",
    },
  ];

  it("addresses only the first member by default, adds more via the popover, and submits the mode", async () => {
    const wrapper = mount(ComposerDock, {
      props: {
        members,
        busy: false,
        pendingQuotes: [],
        pendingAttachments: [],
      },
    });

    const chips = wrapper.findAll(".chip");
    expect(chips).toHaveLength(2);
    expect(chips.map((c) => c.classes("selected"))).toEqual([true, false]);
    expect(wrapper.find(".mode-select").exists()).toBe(false);

    // Click opens the member popover; its checkbox adds the second recipient.
    await chips[1]!.trigger("click");
    const box = wrapper.get('.member-popover input[type="checkbox"]');
    await box.setValue(true);
    expect(wrapper.find(".mode-select").exists()).toBe(true);

    // Alt+ArrowLeft moves the focused chip to the front, so it speaks first.
    await chips[1]!.trigger("keydown", { key: "ArrowLeft", altKey: true });
    expect(wrapper.findAll(".chip").map((c) => c.attributes("data-member-id"))).toEqual([
      "C-0001.m2",
      "C-0001.m1",
    ]);

    await wrapper.find("textarea").setValue("请依次分析");
    await wrapper.find(".mode-select").setValue("blind");
    await wrapper.find(".send-btn").trigger("click");

    expect(wrapper.emitted("submit")?.[0]?.[0]).toMatchObject({
      text: "请依次分析",
      recipients: ["C-0001.m2", "C-0001.m1"],
      mode: "blind",
    });
  });
});

describe("LiveConsoleApp end-to-end mocked interactions", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    setConsoleApiDeps(null);
  });

  it("shows token gate when findToken returns null and connects after user submits token", async () => {
    const legacy = makeLegacyMock(null);
    const fetchFn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/projects")) return jsonResponse([]);
      if (url.endsWith("/conversations")) return jsonResponse(conversationList);
      if (url.includes("/conversations/C-0001?")) return jsonResponse(conversationView);
      if (url.endsWith("/conversations/C-0001")) return jsonResponse(conversationView);
      if (url.includes("/stream")) {
        return new Response("", { status: 200, headers: { "Content-Type": "text/event-stream" } });
      }
      return jsonResponse({});
    });
    setConsoleApiDeps({ legacyApi: legacy, fetchFn });

    const wrapper = mount(LiveConsoleApp);
    await flushPromises();

    expect(wrapper.text()).toContain("需要访问令牌");
    await wrapper.find("#console-token-input").setValue("manual-user-token");
    await wrapper.find("form").trigger("submit");
    await flushPromises();

    expect(legacy.setToken).toHaveBeenCalledWith("manual-user-token");
    expect(wrapper.text()).not.toContain("需要访问令牌");
    expect(wrapper.text()).toContain("方案讨论");
  });

  it("displays steer queued & unknown notices and opens delegation detail + cancel", async () => {
    const legacy = makeLegacyMock("tok-ok");
    let postCall = 0;
    const cancelledAsks: string[] = [];

    const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/projects")) return jsonResponse([]);
      if (url.endsWith("/conversations")) return jsonResponse(conversationList);
      if (url.includes("/conversations/C-0001")) {
        if (init?.method === "POST" && url.endsWith("/messages")) {
          postCall += 1;
          return jsonResponse(postCall === 1 ? postResultQueued : postResultUnknown);
        }
        return jsonResponse(conversationView);
      }
      if (url.endsWith("/asks/Q-7")) {
        return jsonResponse({
          summary: {
            id: "Q-7",
            target: "codex",
            status: "running",
            requested_model: null,
            resolved_model: "gpt-5",
            observed_model: null,
            created_at: "2026-12-15T00:00:00Z",
            finished_at: null,
            cancel_requested: false,
          },
          item: {
            id: "Q-7",
            target: "codex",
            status: "running",
            model: { requested: null, resolved: "gpt-5", observed: null },
            effort: null,
            answer: null,
            path: null,
            denied_actions: [],
            reason: null,
            hint: null,
          },
          prompt: "检查登录回归",
          cwd: "D:\\work\\demo",
          started_at: "2026-12-15T00:00:01Z",
          cancel_requested: false,
        });
      }
      if (url.endsWith("/asks/Q-7:cancel")) {
        cancelledAsks.push("Q-7");
        return jsonResponse({
          item: {
            id: "Q-7",
            target: "codex",
            status: "cancelled",
            model: { requested: null, resolved: "gpt-5", observed: null },
            effort: null,
            answer: null,
            path: null,
            denied_actions: [],
            reason: null,
            hint: null,
          },
          cancelled: true,
          note: null,
        });
      }
      if (url.includes("/stream")) {
        return new Response("", { status: 200, headers: { "Content-Type": "text/event-stream" } });
      }
      return jsonResponse({});
    });
    setConsoleApiDeps({ legacyApi: legacy, fetchFn });

    const wrapper = mount(LiveConsoleApp);
    await flushPromises();

    await wrapper.find("textarea").setValue("追加一条");
    await wrapper.find(".send-btn:not(.stop)").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("已排队");

    await wrapper.find("textarea").setValue("再追问");
    await wrapper.find(".send-btn:not(.stop)").trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("结果未确认");

    // Open right panel -> click Q-7 delegation -> cancel it
    await wrapper.find("#panelBtn").trigger("click");
    await wrapper
      .findAll(".dg-line")
      .find((line) => line.text().includes("Q-7"))
      ?.trigger("click");
    await flushPromises();
    expect(wrapper.text()).toContain("检查登录回归");

    const cancelBtn = wrapper.findAll("button").find((b) => b.text().includes("取消子任务"));
    expect(cancelBtn).toBeDefined();
    await cancelBtn?.trigger("click");
    await flushPromises();
    expect(cancelledAsks).toEqual(["Q-7"]);
  });

  it("disables directory move in ConversationSettingsModal when conversation is busy", async () => {
    const conv = conversationView as unknown as ConversationView;
    const wrapper = mount(ConversationSettingsModal, {
      props: {
        open: true,
        conversation: conv,
        projects: conv.project ? [conv.project] : [],
      },
    });
    expect(wrapper.text()).toContain("暂时不能移动目录");
    const select = wrapper.find("#edit-conv-project");
    expect((select.element as HTMLSelectElement).disabled).toBe(true);
  });
});
