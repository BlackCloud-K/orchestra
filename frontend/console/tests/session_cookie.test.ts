import { flushPromises, mount } from "@vue/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import conversationList from "../../../tests/fixtures/console/conversation_list.json";
import conversationView from "../../../tests/fixtures/console/conversation_view.json";
import { consoleApi, setConsoleApiDeps, type LegacyApiModule } from "../src/api/consoleApi";
import LiveConsoleApp from "../src/LiveConsoleApp.vue";

function legacyMock(initial: string | null): LegacyApiModule {
  let token = initial;
  return {
    findToken: vi.fn(async () => token),
    setToken: vi.fn((v: string) => {
      token = v;
    }),
    forgetToken: vi.fn(() => {
      token = null;
    }),
    headers: vi.fn((extra?: Record<string, string>) => ({
      Authorization: `Bearer ${token ?? ""}`,
      "X-Orchestra-Entry": "console",
      ...(extra ?? {}),
    })),
    failureOf: vi.fn(async (r: Response) => {
      const err = new Error(`HTTP ${r.status}`) as Error & { status: number; code: string; hint: string };
      err.status = r.status;
      err.code = "";
      err.hint = "";
      return err;
    }),
  };
}

function json(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

function headerOf(init: RequestInit | undefined, name: string): string | undefined {
  const h = (init?.headers ?? {}) as Record<string, string>;
  return h[name];
}

describe("login cookie (T-160)", () => {
  beforeEach(() => {
    window.history.replaceState(null, "", "/v2/app.html");
  });
  afterEach(() => {
    setConsoleApiDeps(null);
    window.history.replaceState(null, "", "/");
  });

  it("trades #token= for the cookie and erases it from the address", async () => {
    window.history.replaceState(null, "", "/v2/app.html#token=secret-1");
    const fetchFn = vi.fn(async () => json({ ok: true }));
    const legacy = legacyMock(null);
    setConsoleApiDeps({ legacyApi: legacy, fetchFn: fetchFn as unknown as typeof fetch });

    expect(await consoleApi.establishSession()).toBe(true);

    expect(window.location.hash).toBe("");
    expect(window.location.href).not.toContain("secret-1");
    const [url, init] = fetchFn.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/v1/console/session");
    expect(init.method).toBe("POST");
    expect(headerOf(init, "Authorization")).toBe("Bearer secret-1");
    expect(legacy.setToken).not.toHaveBeenCalled();
  });

  it("sends no bearer afterwards, only the anti-forgery header", async () => {
    window.history.replaceState(null, "", "/v2/app.html#token=secret-2");
    const fetchFn = vi.fn(async () => json([]));
    setConsoleApiDeps({ legacyApi: legacyMock(null), fetchFn: fetchFn as unknown as typeof fetch });
    await consoleApi.establishSession();

    await consoleApi.listProjects();
    const [, init] = fetchFn.mock.calls.at(-1) as unknown as [string, RequestInit];
    expect(headerOf(init, "Authorization")).toBeUndefined();
    expect(headerOf(init, "X-Orchestra-Console")).toBe("1");
  });

  it("accepts a cookie from an earlier visit", async () => {
    const fetchFn = vi.fn(async () => json({ ok: true }));
    setConsoleApiDeps({ legacyApi: legacyMock(null), fetchFn: fetchFn as unknown as typeof fetch });
    expect(await consoleApi.establishSession()).toBe(true);
    const [url, init] = fetchFn.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe("/api/v1/console/session");
    expect(init.method).toBe("GET");
  });

  it("reports no session when the cookie is refused", async () => {
    const fetchFn = vi.fn(async () => json({ code: "unauthorized" }, 401));
    setConsoleApiDeps({ legacyApi: legacyMock(null), fetchFn: fetchFn as unknown as typeof fetch });
    expect(await consoleApi.establishSession()).toBe(false);
  });

  it("still asks for the token when the exchange fails", async () => {
    window.history.replaceState(null, "", "/v2/app.html#token=stale");
    const fetchFn = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/console/session")) return json({ code: "unauthorized" }, 401);
      if (url.endsWith("/conversations")) return json(conversationList);
      return json(conversationView);
    });
    setConsoleApiDeps({ legacyApi: legacyMock(null), fetchFn: fetchFn as unknown as typeof fetch });

    const wrapper = mount(LiveConsoleApp);
    await flushPromises();

    expect(wrapper.text()).toContain("需要访问令牌");
    expect(wrapper.text()).toContain("orchestra chat");
    expect(window.location.hash).toBe("");
  });
});
