import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  setConsoleApiDeps,
  type LegacyApiModule,
} from "../src/api/consoleApi";
import { useConsoleController } from "../src/composables/useConsoleController";
import LiveConsoleApp from "../src/LiveConsoleApp.vue";
import type {
  ConversationSummary,
  ConversationView,
  PostResult,
} from "../src/types/console";

interface Deferred<T> {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason?: unknown) => void;
}

function createDeferred<T>(): Deferred<T> {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function makeLegacyMock(token = "test-token"): LegacyApiModule {
  return {
    findToken: vi.fn(async () => token),
    setToken: vi.fn(),
    forgetToken: vi.fn(),
    headers: vi.fn((extra?: Record<string, string>) => ({
      Authorization: `Bearer ${token}`,
      "X-Orchestra-Entry": "console",
      ...(extra ?? {}),
    })),
    failureOf: vi.fn(async (response: Response) => {
      const err = new Error(`HTTP ${response.status}`) as Error & {
        status: number;
        code: string;
        hint: string;
      };
      err.status = response.status;
      err.code = "http_error";
      err.hint = "";
      return err;
    }),
  };
}

function jsonResponse(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function makeSummary(id: string, title: string): ConversationSummary {
  return {
    id,
    title,
    project: null,
    hidden: false,
    busy: false,
    latest_seq: 10,
  };
}

function makeView(id: string, title: string, seq = 10): ConversationView {
  return {
    conversation: makeSummary(id, title),
    project: null,
    members: [
      {
        id: `${id}.m1`,
        vendor: "claude",
        model: "claude-sonnet",
        effort: null,
        name: `${title}-Claude`,
        status: "idle",
        reason: null,
        resets_at: null,
        generation: 1,
        delegate: "available",
      },
      {
        id: `${id}.m2`,
        vendor: "codex",
        model: "gpt-5",
        effort: null,
        name: `${title}-Codex`,
        status: "idle",
        reason: null,
        resets_at: null,
        generation: 1,
        delegate: "available",
      },
    ],
    messages: [
      {
        id: `${id}.n1`,
        seq: 5,
        author: `${id}.m1`,
        round: 1,
        text: `来自 ${title} 的消息`,
        chars: 10,
        quotes: [],
        attachments: [],
        recipients: [],
        mode: null,
        turn: `${id}.t1`,
        sealed: false,
        revealed_seq: null,
      },
    ],
    turns: [],
    delegations: [],
    approvals: [],
    latest_seq: seq,
  };
}

describe("Console V2 race conditions, per-conv drafts, and sync coalescing", () => {
  beforeEach(() => {
    window.localStorage.clear();
  });

  afterEach(() => {
    setConsoleApiDeps(null);
  });

  it("ignores stale selectConversation response and blocks sending while switching", async () => {
    const convA = makeView("C-A", "对话A");
    const convB = makeView("C-B", "对话B");
    const list = [convA.conversation, convB.conversation];

    const deferredA = createDeferred<Response>();
    const deferredB = createDeferred<Response>();
    const postedUrls: string[] = [];

    const fetchFn = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/projects")) return Promise.resolve(jsonResponse([]));
      if (url.endsWith("/conversations")) return Promise.resolve(jsonResponse(list));
      if (url.includes("/conversations/C-A/messages") && init?.method === "POST") {
        postedUrls.push(url);
        return Promise.resolve(jsonResponse({
          message: "C-A.n2", round: 2, order: ["C-A.m1"], steer: null, duplicate: false,
        }));
      }
      if (url.includes("/conversations/C-B/messages") && init?.method === "POST") {
        postedUrls.push(url);
        return Promise.resolve(jsonResponse({
          message: "C-B.n2", round: 2, order: ["C-B.m1"], steer: null, duplicate: false,
        }));
      }
      if (url.endsWith("/conversations/C-A") || url.includes("/conversations/C-A?")) {
        return deferredA.promise;
      }
      if (url.endsWith("/conversations/C-B") || url.includes("/conversations/C-B?")) {
        return deferredB.promise;
      }
      if (url.includes("/stream")) {
        return Promise.resolve(new Response("", {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        }));
      }
      return Promise.resolve(jsonResponse({}));
    });

    setConsoleApiDeps({ legacyApi: makeLegacyMock(), fetchFn });

    const wrapper = mount(LiveConsoleApp);
    await flushPromises();

    // Initial init() selected C-A (which is pending). Now user clicks C-B before C-A resolves.
    const convBBtn = wrapper.findAll(".nav-rail button.wide").find((b) => b.text().includes("对话B"));
    expect(convBBtn).toBeDefined();
    await convBBtn!.trigger("click");
    await flushPromises();

    // While C-B is still loading, textarea/send must be disabled
    expect((wrapper.find("textarea").element as HTMLTextAreaElement).disabled).toBe(true);

    // Resolve B first, then A arrives late
    deferredB.resolve(jsonResponse(convB));
    await flushPromises();
    expect(wrapper.text()).toContain("对话B");

    deferredA.resolve(jsonResponse(convA));
    await flushPromises();

    // Active conversation must remain B, not overwritten by late A
    expect(wrapper.find("header strong").text()).toContain("对话B");

    // Sending a message must go to C-B, not C-A
    await wrapper.find("textarea").setValue("发给B的消息");
    await wrapper.find(".send-btn:not(.stop)").trigger("click");
    await flushPromises();

    expect(postedUrls).toEqual(["/api/v1/console/conversations/C-B/messages"]);
  });

  it("isolates attachment uploads and post receipts/clears per conversation", async () => {
    const convA = makeView("C-A", "对话A");
    const convB = makeView("C-B", "对话B");
    const list = [convA.conversation, convB.conversation];

    const uploadDeferredA = createDeferred<Response>();
    const postDeferredA = createDeferred<Response>();
    let uploadCount = 0;

    const fetchFn = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/projects")) return Promise.resolve(jsonResponse([]));
      if (url.endsWith("/conversations")) return Promise.resolve(jsonResponse(list));
      if (url.endsWith("/conversations/C-A") || url.includes("/conversations/C-A?")) return Promise.resolve(jsonResponse(convA));
      if (url.endsWith("/conversations/C-B") || url.includes("/conversations/C-B?")) return Promise.resolve(jsonResponse(convB));
      if (url.endsWith("/uploads") && init?.method === "POST") {
        uploadCount += 1;
        if (uploadCount === 1) return uploadDeferredA.promise;
        return Promise.resolve(jsonResponse({ id: "U-B1", name: "b.png" }));
      }
      if (url.includes("/conversations/C-A/messages") && init?.method === "POST") {
        return postDeferredA.promise;
      }
      if (url.includes("/stream")) {
        return Promise.resolve(new Response("", {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        }));
      }
      return Promise.resolve(jsonResponse({}));
    });

    setConsoleApiDeps({ legacyApi: makeLegacyMock(), fetchFn });

    const ctrl = useConsoleController();
    await ctrl.init();
    expect(ctrl.activeConversation.value?.conversation.id).toBe("C-A");

    // Start upload in A, then switch to B before upload completes
    const fileA = new File(["a"], "a.png", { type: "image/png" });
    const uploadPromise = ctrl.uploadFiles([fileA]);
    await ctrl.selectConversation("C-B");
    expect(ctrl.activeConversation.value?.conversation.id).toBe("C-B");

    uploadDeferredA.resolve(jsonResponse({ id: "U-A1", name: "a.png" }));
    await uploadPromise;

    // B must NOT receive A's attachment
    expect(ctrl.pendingAttachments.value).toEqual([]);

    // Switch back to A: A has U-A1
    await ctrl.selectConversation("C-A");
    expect(ctrl.pendingAttachments.value.map((a) => a.id)).toEqual(["U-A1"]);

    // Start POST in A, switch to B, upload U-B1 in B, then resolve A's POST
    const postPromise = ctrl.submitMessage({
      text: "hello A",
      recipients: ["C-A.m1"],
      mode: "single",
      quotes: [],
      attachments: ["U-A1"],
    });
    await ctrl.selectConversation("C-B");
    await ctrl.uploadFiles([new File(["b"], "b.png", { type: "image/png" })]);
    expect(ctrl.pendingAttachments.value.map((a) => a.id)).toEqual(["U-B1"]);

    const queuedResult: PostResult = {
      message: "C-A.n2",
      round: 2,
      order: ["C-A.m1"],
      steer: "queued",
      duplicate: false,
    };
    postDeferredA.resolve(jsonResponse(queuedResult));
    await postPromise;

    // B's attachment must NOT be cleared, and B must NOT show A's steerNotice
    expect(ctrl.pendingAttachments.value.map((a) => a.id)).toEqual(["U-B1"]);
    expect(ctrl.steerNotice.value).toBeNull();
  });

  it("preserves per-conv drafts, quotes, recipients, and handles send failure & concurrent edits", async () => {
    const convA = makeView("C-A", "对话A");
    const convB = makeView("C-B", "对话B");
    const list = [convA.conversation, convB.conversation];

    let postCount = 0;
    let postDeferred = createDeferred<Response>();

    const fetchFn = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/projects")) return Promise.resolve(jsonResponse([]));
      if (url.endsWith("/conversations")) return Promise.resolve(jsonResponse(list));
      if (url.endsWith("/conversations/C-A") || url.includes("/conversations/C-A?")) return Promise.resolve(jsonResponse(convA));
      if (url.endsWith("/conversations/C-B") || url.includes("/conversations/C-B?")) return Promise.resolve(jsonResponse(convB));
      if (url.includes("/conversations/C-A/messages") && init?.method === "POST") {
        postCount += 1;
        return postDeferred.promise;
      }
      if (url.includes("/stream")) {
        return Promise.resolve(new Response("", {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        }));
      }
      return Promise.resolve(jsonResponse({}));
    });

    setConsoleApiDeps({ legacyApi: makeLegacyMock(), fetchFn });

    const wrapper = mount(LiveConsoleApp);
    await flushPromises();

    // In A: type draft, quote a message, unselect second member
    await wrapper.find("textarea").setValue("A的草稿");
    await wrapper.find('button[title="引用此消息"]').trigger("click");
    // New conversations address only the first member; add C-A.m2 through its popover.
    await wrapper.findAll(".chip")[1]!.trigger("click");
    await wrapper.get('.member-popover input[type="checkbox"]').setValue(true);
    expect(wrapper.findAll(".chip.selected")).toHaveLength(2);
    await wrapper.findAll(".chip")[1]!.trigger("click");
    expect(wrapper.text()).toContain("来自 对话A 的消息");

    // Switch to B: B should have empty draft, no quotes, and B's own members
    const convBBtn = wrapper.findAll(".nav-rail button.wide").find((b) => b.text().includes("对话B"));
    await convBBtn!.trigger("click");
    await flushPromises();
    expect((wrapper.find("textarea").element as HTMLTextAreaElement).value).toBe("");

    // Switch back to A: A's draft, quote, and selected recipient are preserved
    const convABtn = wrapper.findAll(".nav-rail button.wide").find((b) => b.text().includes("对话A"));
    await convABtn!.trigger("click");
    await flushPromises();
    expect((wrapper.find("textarea").element as HTMLTextAreaElement).value).toBe("A的草稿");
    expect(wrapper.findAll(".composer .quote-pill")).toHaveLength(1);
    expect(wrapper.findAll(".chip.selected")).toHaveLength(2);

    // Send in A -> fails -> draft & quote must NOT disappear
    await wrapper.find(".send-btn:not(.stop)").trigger("click");
    // Clicking again while in-flight must NOT duplicate send
    await wrapper.find(".send-btn:not(.stop)").trigger("click");
    expect(postCount).toBe(1);

    postDeferred.resolve(jsonResponse({ code: "internal", reason: "boom", hint: "retry" }, 500));
    await flushPromises();
    expect((wrapper.find("textarea").element as HTMLTextAreaElement).value).toBe("A的草稿");
    expect(wrapper.findAll(".composer .quote-pill")).toHaveLength(1);

    // Retry send in A, and while in-flight user types new text -> completion must NOT overwrite new text
    postDeferred = createDeferred<Response>();
    await wrapper.find(".send-btn:not(.stop)").trigger("click");
    expect(postCount).toBe(2);
    await wrapper.find("textarea").setValue("用户新输入");
    postDeferred.resolve(jsonResponse({
      message: "C-A.n2", round: 2, order: ["C-A.m1"], steer: null, duplicate: false,
    }));
    await flushPromises();
    expect((wrapper.find("textarea").element as HTMLTextAreaElement).value).toBe("用户新输入");
  });

  it("coalesces syncInFlight refreshes with forceFull and isolates across conversations", async () => {
    const convA1 = makeView("C-A", "对话A", 10);
    const convA2 = makeView("C-A", "对话A", 11);
    const convA3: ConversationView = {
      ...convA2,
      latest_seq: 12,
      approvals: [
        {
          approval: "C-A.a1",
          binding: {
            conversation: "C-A",
            member: "C-A.m1",
            generation: 1,
            turn: "C-A.t1",
          },
          prompt: {
            kind: "command",
            title: "Run check",
            detail: "pytest",
            options: [{ id: "allow_once", label: "允许一次", allow: true }],
          },
          opened_at: "2026-12-15T00:00:00Z",
          expires_at: "2026-12-15T00:30:00Z",
        },
      ],
    };
    const convB = makeView("C-B", "对话B", 20);
    const list = [convA1.conversation, convB.conversation];

    const syncRequests: string[] = [];
    const syncADeferred1 = createDeferred<Response>();
    const syncADeferred2 = createDeferred<Response>();
    const syncBDeferred = createDeferred<Response>();
    let aSyncCalls = 0;

    const fetchFn = vi.fn((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/projects")) return Promise.resolve(jsonResponse([]));
      if (url.endsWith("/conversations")) return Promise.resolve(jsonResponse(list));
      if (url.endsWith("/conversations/C-A") || url.includes("/conversations/C-A?")) {
        syncRequests.push(url);
        if (url.endsWith("/conversations/C-A") && aSyncCalls === 0) {
          aSyncCalls += 1;
          return Promise.resolve(jsonResponse(convA1));
        }
        aSyncCalls += 1;
        if (aSyncCalls === 2) return syncADeferred1.promise;
        return syncADeferred2.promise;
      }
      if (url.endsWith("/conversations/C-B") || url.includes("/conversations/C-B?")) {
        syncRequests.push(url);
        if (url.endsWith("/conversations/C-B")) {
          return Promise.resolve(jsonResponse(convB));
        }
        return syncBDeferred.promise;
      }
      if (url.includes("/stream")) {
        return Promise.resolve(new Response("", {
          status: 200,
          headers: { "Content-Type": "text/event-stream" },
        }));
      }
      return Promise.resolve(jsonResponse({}));
    });

    setConsoleApiDeps({ legacyApi: makeLegacyMock(), fetchFn });

    const ctrl = useConsoleController();
    await ctrl.init();
    expect(ctrl.activeConversation.value?.latest_seq).toBe(10);

    // Trigger first sync (in-flight), then trigger second sync with forceFull=true while in-flight
    const p1 = ctrl.syncActiveConversation(false);
    const p2 = ctrl.syncActiveConversation(true);

    syncADeferred1.resolve(jsonResponse(convA2));
    await flushPromises();

    // Must have issued a coalesced catch-up fetch with full fetch (no after_seq or after_seq=0)
    expect(syncRequests.some((u) => u.endsWith("/conversations/C-A") && aSyncCalls >= 3)).toBe(true);
    syncADeferred2.resolve(jsonResponse(convA3));
    await Promise.all([p1, p2]);

    expect(ctrl.activeConversation.value?.approvals).toHaveLength(1);
    expect(ctrl.activeConversation.value?.latest_seq).toBe(12);

    // Cross-conversation isolation: start sync on A, switch to B, sync B immediately without waiting on A
    const staleSyncA = createDeferred<Response>();
    fetchFn.mockImplementation((input: RequestInfo | URL) => {
      const url = String(input);
      if (url.includes("/conversations/C-A?after_seq=12")) return staleSyncA.promise;
      if (url.endsWith("/conversations/C-B")) return Promise.resolve(jsonResponse(convB));
      if (url.includes("/conversations/C-B?after_seq=20")) {
        return Promise.resolve(jsonResponse({ ...convB, latest_seq: 21 }));
      }
      return Promise.resolve(jsonResponse({}));
    });

    const pA = ctrl.syncActiveConversation(false);
    await ctrl.selectConversation("C-B");
    await ctrl.syncActiveConversation(false);

    // B should already be synced to 21 even though A's sync is still pending
    expect(ctrl.activeConversation.value?.conversation.id).toBe("C-B");
    expect(ctrl.activeConversation.value?.latest_seq).toBe(21);

    staleSyncA.resolve(jsonResponse({ ...convA3, latest_seq: 99 }));
    await pA;
    expect(ctrl.activeConversation.value?.conversation.id).toBe("C-B");
    expect(ctrl.activeConversation.value?.latest_seq).toBe(21);
  });
});
