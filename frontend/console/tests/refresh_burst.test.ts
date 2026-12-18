import { flushPromises } from "@vue/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import { setConsoleApiDeps, type LegacyApiModule } from "../src/api/consoleApi";
import { useConsoleController } from "../src/composables/useConsoleController";

function legacy(): LegacyApiModule {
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

function json(payload: unknown, status = 200): Response {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

/** A service with a controllable global event stream and a gate on the project list. */
function service() {
  let controller: ReadableStreamDefaultController<Uint8Array> | null = null;
  const enc = new TextEncoder();
  let projectCalls = 0;
  let hold: Promise<void> | null = null;
  let failNetwork = false;
  const fetchFn = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/stream")) {
      const body = new ReadableStream<Uint8Array>({
        start(c) {
          controller = c;
        },
      });
      return new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } });
    }
    if (url.endsWith("/projects") && init?.method === "POST") {
      return json({ code: "internal", reason: "boom", hint: "" }, 500);
    }
    if (url.endsWith("/projects")) {
      projectCalls += 1;
      if (failNetwork) throw new TypeError("Failed to fetch");
      if (hold) await hold;
      await new Promise((r) => setTimeout(r, 5)); // a round takes real time
      return json([]);
    }
    if (url.endsWith("/conversations")) return json([]);
    return json({});
  });
  const push = (seq: number, type = "console.thing") => {
    const data = JSON.stringify({ seq, type });
    controller?.enqueue(enc.encode(`data: ${data}\n\n`));
  };
  return {
    fetchFn,
    push,
    projectCalls: () => projectCalls,
    holdProjects(release: Promise<void>) {
      hold = release;
    },
    releaseHold() {
      hold = null;
    },
    failNetwork(on: boolean) {
      failNetwork = on;
    },
  };
}

async function settle(): Promise<void> {
  for (let i = 0; i < 10; i++) {
    await flushPromises();
    await new Promise((r) => setTimeout(r, 10));
  }
}

describe("refresh coalescing", () => {
  afterEach(() => {
    setConsoleApiDeps(null);
  });

  it("answers a thousand replayed events with a handful of refresh rounds", async () => {
    const s = service();
    setConsoleApiDeps({ legacyApi: legacy(), fetchFn: s.fetchFn });
    const ctrl = useConsoleController();
    await ctrl.init();
    await settle();
    const before = s.projectCalls();
    for (let i = 1; i <= 1000; i++) s.push(i);
    await settle();
    expect(s.projectCalls() - before).toBeLessThanOrEqual(5);
    expect(s.projectCalls() - before).toBeGreaterThanOrEqual(1);
  });

  it("runs exactly one more round for events that arrive during a round", async () => {
    const s = service();
    setConsoleApiDeps({ legacyApi: legacy(), fetchFn: s.fetchFn });
    const ctrl = useConsoleController();
    await ctrl.init();
    await settle();
    const before = s.projectCalls();
    let release!: () => void;
    s.holdProjects(new Promise<void>((r) => (release = r)));
    s.push(1);
    await settle();
    expect(s.projectCalls() - before).toBe(1);
    for (let i = 2; i <= 50; i++) s.push(i);
    await settle();
    expect(s.projectCalls() - before).toBe(1);
    s.releaseHold();
    release();
    await settle();
    expect(s.projectCalls() - before).toBe(2);
  });
});

describe("network banner", () => {
  afterEach(() => {
    setConsoleApiDeps(null);
  });

  it("goes away on the next successful request", async () => {
    const s = service();
    setConsoleApiDeps({ legacyApi: legacy(), fetchFn: s.fetchFn });
    const ctrl = useConsoleController();
    await ctrl.init();
    await settle();
    s.failNetwork(true);
    s.push(1);
    await settle();
    expect(ctrl.errorBanner.value).toContain("无法连接内核");
    s.failNetwork(false);
    s.push(2);
    await settle();
    expect(ctrl.errorBanner.value).toBeNull();
  });

  it("goes away when the event stream delivers data", async () => {
    const s = service();
    setConsoleApiDeps({ legacyApi: legacy(), fetchFn: s.fetchFn });
    const ctrl = useConsoleController();
    await ctrl.init();
    await settle();
    s.failNetwork(true);
    s.push(1);
    await settle();
    expect(ctrl.errorBanner.value).toContain("无法连接内核");
    s.push(2, "other.event");
    await settle();
    expect(ctrl.errorBanner.value).toBeNull();
  });

  it("keeps a server-side error banner when requests succeed", async () => {
    const s = service();
    setConsoleApiDeps({ legacyApi: legacy(), fetchFn: s.fetchFn });
    const ctrl = useConsoleController();
    await ctrl.init();
    await ctrl.createProject({ name: "p", path: "D:/p" } as never);
    const shown = ctrl.errorBanner.value;
    expect(shown).not.toBeNull();
    s.push(1, "other.event");
    await settle();
    expect(ctrl.errorBanner.value).toBe(shown);
  });
});
