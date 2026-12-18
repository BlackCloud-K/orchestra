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

/** A service whose event streams answer only when `connect` is called, and whose project
 * creation fails the way `failure` says. */
function service(failure: "network" | "server") {
  const pending: Array<(r: Response) => void> = [];
  const fetchFn = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = String(input);
    if (url.includes("/stream")) {
      return new Promise<Response>((resolve) => pending.push(resolve));
    }
    if (url.endsWith("/projects") && init?.method === "POST") {
      if (failure === "network") return Promise.reject(new TypeError("Failed to fetch"));
      return Promise.resolve(json({ code: "internal", reason: "boom", hint: "" }, 500));
    }
    if (url.endsWith("/projects")) return Promise.resolve(json([]));
    if (url.endsWith("/conversations")) return Promise.resolve(json([]));
    return Promise.resolve(json({}));
  });
  const connect = () => {
    for (const resolve of pending.splice(0)) {
      const body = new ReadableStream<Uint8Array>({ start() {} });
      resolve(new Response(body, { status: 200, headers: { "Content-Type": "text/event-stream" } }));
    }
  };
  return { fetchFn, connect };
}

describe("connection banner", () => {
  afterEach(() => {
    setConsoleApiDeps(null);
  });

  it("takes an unreachable-service banner down once the page is connected again", async () => {
    const s = service("network");
    setConsoleApiDeps({ legacyApi: legacy(), fetchFn: s.fetchFn });
    const ctrl = useConsoleController();
    await ctrl.init();
    ctrl.connection.value = "disconnected";

    await ctrl.createProject({ name: "p", path: "D:/p" } as never);
    expect(ctrl.errorBanner.value).toContain("无法连接内核");

    s.connect();
    await flushPromises();
    expect(ctrl.connection.value).toBe("live");
    expect(ctrl.errorBanner.value).toBeNull();
  });

  it("keeps any other error up when the connection comes back", async () => {
    const s = service("server");
    setConsoleApiDeps({ legacyApi: legacy(), fetchFn: s.fetchFn });
    const ctrl = useConsoleController();
    await ctrl.init();
    ctrl.connection.value = "disconnected";

    await ctrl.createProject({ name: "p", path: "D:/p" } as never);
    const shown = ctrl.errorBanner.value;
    expect(shown).not.toBeNull();
    expect(shown).not.toContain("无法连接内核");

    s.connect();
    await flushPromises();
    expect(ctrl.connection.value).toBe("live");
    expect(ctrl.errorBanner.value).toBe(shown);
  });
});
