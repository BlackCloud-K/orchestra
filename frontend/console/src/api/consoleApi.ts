import type {
  ApprovalView,
  AskCancelResponse,
  AskDetail,
  Capability,
  ConsoleSettings,
  ApprovalMode,
  ConversationBody,
  ConversationPatch,
  ConversationSummary,
  ConversationView,
  MemberBody,
  MemberPatch,
  MemberView,
  MessageBody,
  ModelDirectoryView,
  PendingAttachment,
  PostResult,
  ProjectBody,
  ProjectView,
  ResolveResult,
  SearchResult,
  StreamFrame,
  Vendor,
  VendorQuotaInfo,
} from "../types/console";
import { vendorLabel } from "../utils/timeline";

const CONSOLE_PREFIX = "/api/v1/console";
const API_PREFIX = "/api/v1";
const SESSION_PATH = `${CONSOLE_PREFIX}/session`;
const CONSOLE_HEADER = "X-Orchestra-Console";
const SSE_IDLE_MS = 60_000;
const SSE_BACKOFF_MS = [500, 1000, 2000, 4000, 8000] as const;

export interface LegacyApiModule {
  findToken: () => Promise<string | null>;
  setToken: (value: string) => void;
  forgetToken: () => void;
  headers: (extra?: Record<string, string>) => Record<string, string>;
  failureOf: (response: Response) => Promise<ConsoleApiError>;
}

export interface ConsoleApiError extends Error {
  status: number;
  code: string;
  hint: string;
}

export class ConsoleApiFailure extends Error implements ConsoleApiError {
  status: number;
  code: string;
  hint: string;

  constructor(message: string, opts: { status?: number; code?: string; hint?: string } = {}) {
    super(message);
    this.name = "ApiFailure";
    this.status = opts.status ?? 0;
    this.code = opts.code ?? "";
    this.hint = opts.hint ?? "";
  }
}

export interface ConsoleApiDeps {
  fetchFn?: typeof fetch;
  legacyApi?: LegacyApiModule;
}

let cachedLegacyPromise: Promise<LegacyApiModule> | null = null;
let overrideDeps: ConsoleApiDeps | null = null;
/** T-160: true while the HttpOnly login cookie, not a bearer token, authenticates requests. */
let cookieMode = false;

/**
 * Override fetch/legacyApi dependencies for unit tests. Pass `null` to restore defaults.
 */
export function setConsoleApiDeps(deps: ConsoleApiDeps | null): void {
  overrideDeps = deps;
  cookieMode = false;
}

const reachableListeners = new Set<() => void>();

/** Call `fn` whenever any request gets an HTTP answer, which proves the service is reachable. */
export function onServiceReachable(fn: () => void): () => void {
  reachableListeners.add(fn);
  return () => reachableListeners.delete(fn);
}

/** Headers of one request: the legacy ones, the anti-forgery header, and no bearer in cookie mode. */
function authHeaders(legacy: LegacyApiModule, extra?: Record<string, string>): Record<string, string> {
  const headers = legacy.headers({ ...(extra ?? {}), [CONSOLE_HEADER]: "1" });
  if (cookieMode) delete headers.Authorization;
  return headers;
}

/** Read `#token=` from the address and erase it from the address bar at once. */
function takeTokenFromHash(): string | null {
  const hash = globalThis.location?.hash ?? "";
  if (!hash.startsWith("#")) return null;
  const params = new URLSearchParams(hash.slice(1));
  const token = params.get("token");
  if (token === null) return null;
  const { pathname, search } = globalThis.location;
  globalThis.history.replaceState(globalThis.history.state, "", pathname + search);
  const trimmed = token.trim();
  return trimmed === "" ? null : trimmed;
}

async function cookieAccepted(): Promise<boolean> {
  try {
    const response = await getFetch()(SESSION_PATH, {
      method: "GET",
      headers: { "X-Orchestra-Entry": "console", [CONSOLE_HEADER]: "1" },
      credentials: "same-origin",
    });
    if (!response.ok) return false;
    const body = (await response.json()) as { ok?: unknown };
    return body?.ok === true;
  } catch {
    return false;
  }
}

async function exchangeTokenForCookie(token: string): Promise<boolean> {
  try {
    const response = await getFetch()(SESSION_PATH, {
      method: "POST",
      headers: {
        Authorization: `Bearer ${token}`,
        "X-Orchestra-Entry": "console",
        [CONSOLE_HEADER]: "1",
      },
      credentials: "same-origin",
    });
    return response.ok;
  } catch {
    return false;
  }
}

async function loadLegacyApi(): Promise<LegacyApiModule> {
  if (overrideDeps?.legacyApi) {
    return overrideDeps.legacyApi;
  }
  if (!cachedLegacyPromise) {
    // Vite loads this bundle from v2/assets; the relative path is from v2/app.html.
    const legacyModulePath = new URL("../js/api.js", document.baseURI).href;
    cachedLegacyPromise = (
      import(/* @vite-ignore */ legacyModulePath) as Promise<LegacyApiModule>
    ).catch((err) => {
      cachedLegacyPromise = null;
      throw new ConsoleApiFailure(
        `无法加载认证模块 ../js/api.js：${err instanceof Error ? err.message : String(err)}`,
        { code: "module_load_failed", hint: "请确认通过个人服务访问页面，或刷新重试" },
      );
    });
  }
  return cachedLegacyPromise;
}

function getFetch(): typeof fetch {
  return overrideDeps?.fetchFn ?? globalThis.fetch.bind(globalThis);
}

export function isConsoleApiError(err: unknown): err is ConsoleApiError {
  return (
    err instanceof Error &&
    ("status" in err || "code" in err || "hint" in err)
  );
}

export async function parseErrorResponse(response: Response): Promise<ConsoleApiError> {
  let reason = `HTTP ${response.status}`;
  let code = "";
  let hint = "";
  try {
    const body = (await response.json()) as Record<string, unknown>;
    if (body && typeof body === "object") {
      if (typeof body.reason === "string") reason = body.reason;
      else if (body.detail !== undefined) reason = JSON.stringify(body.detail);
      if (typeof body.code === "string") code = body.code;
      if (typeof body.hint === "string") hint = body.hint;
    }
  } catch {
    // Non-JSON response keeps status text
  }
  const message = hint ? `${reason}。${hint}` : reason;
  return new ConsoleApiFailure(message, { status: response.status, code, hint });
}

async function rawRequest(
  path: string,
  init: {
    method: string;
    body?: unknown;
    rawBody?: BodyInit;
    extraHeaders?: Record<string, string>;
    signal?: AbortSignal;
  },
): Promise<Response> {
  const legacy = await loadLegacyApi();
  const reqHeaders = authHeaders(legacy, init.extraHeaders);
  const fetchInit: RequestInit = {
    method: init.method,
    headers: reqHeaders,
    signal: init.signal,
  };
  if (init.body !== undefined) {
    fetchInit.body = JSON.stringify(init.body);
    reqHeaders["Content-Type"] = "application/json";
  } else if (init.rawBody !== undefined) {
    fetchInit.body = init.rawBody;
  }

  let response: Response;
  try {
    response = await getFetch()(path, fetchInit);
  } catch (err) {
    throw new ConsoleApiFailure(
      `无法连接内核：${err instanceof Error ? err.message : String(err)}。请确认个人服务仍在运行`,
      { code: "network", hint: "检查 orchestra serve --personal 是否运行后重试" },
    );
  }

  for (const fn of [...reachableListeners]) fn();

  if (!response.ok) {
    try {
      const parsed = await legacy.failureOf(response.clone());
      throw parsed;
    } catch (err) {
      if (isConsoleApiError(err)) throw err;
      throw await parseErrorResponse(response);
    }
  }

  return response;
}

async function requestJson<T>(
  path: string,
  init: {
    method: string;
    body?: unknown;
    rawBody?: BodyInit;
    extraHeaders?: Record<string, string>;
    signal?: AbortSignal;
  },
): Promise<T> {
  const response = await rawRequest(path, init);
  return (await response.json()) as T;
}

export interface SseFrame {
  event?: string;
  data?: string;
  comment?: string;
}

export function createSseParser(): { push: (chunk: string) => SseFrame[] } {
  let buffer = "";
  let trailingCr = "";
  return {
    push(chunk: string): SseFrame[] {
      const text = trailingCr + chunk;
      trailingCr = text.endsWith("\r") ? "\r" : "";
      const completeText = trailingCr ? text.slice(0, -1) : text;
      buffer += completeText.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
      const frames: SseFrame[] = [];
      let idx = buffer.indexOf("\n\n");
      while (idx !== -1) {
        const block = buffer.slice(0, idx);
        buffer = buffer.slice(idx + 2);
        const frame: SseFrame = {};
        const dataLines: string[] = [];
        for (const line of block.split("\n")) {
          if (line.startsWith(":")) {
            frame.comment = line.slice(1).trim();
          } else if (line.startsWith("event:")) {
            frame.event = line.slice(6).trim();
          } else if (line.startsWith("data:")) {
            dataLines.push(line.slice(5).trimStart());
          }
        }
        if (dataLines.length > 0) {
          frame.data = dataLines.join("\n");
        }
        if (frame.data !== undefined || frame.comment !== undefined) {
          frames.push(frame);
        }
        idx = buffer.indexOf("\n\n");
      }
      return frames;
    },
  };
}

export interface SseStreamHandle {
  stop: () => void;
}

export function openSseStream<T>(opts: {
  url: () => string;
  onData: (payload: T, event?: string) => void;
  onState?: (state: "connecting" | "open" | "down", error?: unknown) => void;
  onPing?: () => void;
}): SseStreamHandle {
  let stopped = false;
  let controller: AbortController | null = null;

  async function readOnce(): Promise<boolean> {
    const legacy = await loadLegacyApi();
    if (stopped) return false;
    controller = new AbortController();
    let idleTimer: ReturnType<typeof setTimeout> | null = null;
    const arm = () => {
      if (idleTimer !== null) clearTimeout(idleTimer);
      idleTimer = setTimeout(() => controller?.abort(), SSE_IDLE_MS);
    };

    opts.onState?.("connecting");
    let receivedAny = false;
    try {
      arm();
      const response = await getFetch()(opts.url(), {
        headers: authHeaders(legacy, { Accept: "text/event-stream" }),
        signal: controller.signal,
        cache: "no-store",
      });
      if (!response.ok || !response.body) {
        throw await parseErrorResponse(response);
      }
      opts.onState?.("open");
      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      const parser = createSseParser();

      while (!stopped) {
        const { value, done } = await reader.read();
        if (done) break;
        arm();
        const text = decoder.decode(value, { stream: true });
        for (const frame of parser.push(text)) {
          if (frame.comment !== undefined && frame.data === undefined) {
            opts.onPing?.();
            continue;
          }
          if (frame.data !== undefined) {
            let parsed: T;
            try {
              parsed = JSON.parse(frame.data) as T;
            } catch {
              continue; // Skip malformed SSE frames.
            }
            receivedAny = true;
            opts.onData(parsed, frame.event);
          }
        }
      }
    } finally {
      if (idleTimer !== null) clearTimeout(idleTimer);
    }
    return receivedAny;
  }

  async function loop(): Promise<void> {
    let attempt = 0;
    while (!stopped) {
      let failure: unknown = null;
      let hadData = false;
      try {
        hadData = await readOnce();
      } catch (err) {
        if (stopped) break;
        failure = err;
        if (isConsoleApiError(err) && (err.status === 401 || err.status === 404)) {
          opts.onState?.("down", err);
          break;
        }
      }
      if (stopped) break;
      if (hadData) attempt = 0;
      opts.onState?.("down", failure);
      const delay = SSE_BACKOFF_MS[Math.min(attempt, SSE_BACKOFF_MS.length - 1)] ?? 8000;
      attempt += 1;
      await new Promise((resolve) => setTimeout(resolve, delay));
    }
  }

  void loop();
  return {
    stop() {
      stopped = true;
      controller?.abort();
    },
  };
}

function asArray<T>(raw: unknown, key: string): T[] {
  if (Array.isArray(raw)) return raw as T[];
  if (raw && typeof raw === "object" && key in raw) {
    const val = (raw as Record<string, unknown>)[key];
    if (Array.isArray(val)) return val as T[];
  }
  return [];
}

interface QuotaWindow {
  name: string;
  used_percent: number;
  resets_at: string | null;
}

interface QuotaView {
  vendors: Array<{
    vendor: Vendor;
    windows: QuotaWindow[];
    deferring: boolean;
    paused_until: string | null;
  }>;
}

function mapPoolStateToCapability(state: string | undefined): Capability {
  if (state === "fresh") return "available";
  if (state === "paused" || state === "exhausted") return "unavailable";
  return "unverified";
}

function normalizeQuotaAndModels(
  quota: QuotaView | null,
  directory: ModelDirectoryView | null,
): VendorQuotaInfo[] {
  const vendors: Vendor[] = ["claude", "codex", "agy"];
  const results: VendorQuotaInfo[] = [];
  for (const vendor of vendors) {
    const models = directory?.vendors.find((item) => item.vendor === vendor);
    const pool = directory?.pools?.find((item) => item.vendor === vendor);
    const reading = quota?.vendors?.find((item) => item.vendor === vendor);
    if (!models && !pool && !reading) continue;

    const windows = pool?.windows.length ? pool.windows : (reading?.windows ?? []);
    const fiveHour = windows.find((window) => window.name === "five_hour");
    const weekly = windows.find((window) => window.name === "weekly");
    const state = reading?.deferring || reading?.paused_until ? "paused" : pool?.state;

    results.push({
      vendor,
      displayName: vendorLabel(vendor),
      defaultModel: models?.default_model ?? null,
      availableModels: (models?.models ?? []).map((model) => model.key),
      capability: mapPoolStateToCapability(state),
      fiveHourUsedPct: fiveHour?.used_percent ?? null,
      fiveHourResetsAt: fiveHour?.resets_at ?? null,
      weeklyUsedPct: weekly?.used_percent ?? null,
      weeklyResetsAt: weekly?.resets_at ?? null,
      estimated: pool?.estimated ?? false,
      reason: models?.default_problem ?? models?.list_error ?? null,
    });
  }

  return results;
}

export const consoleApi = {
  async findToken(): Promise<string | null> {
    const legacy = await loadLegacyApi();
    return legacy.findToken();
  },

  async setToken(value: string): Promise<void> {
    const legacy = await loadLegacyApi();
    legacy.setToken(value);
  },

  async forgetToken(): Promise<void> {
    cookieMode = false;
    const legacy = await loadLegacyApi();
    legacy.forgetToken();
  },

  /**
   * T-160: whether the page has credentials. Order: a `#token=` in the address is traded for
   * the login cookie (and erased from the address); then a token the page already holds; then
   * a cookie from an earlier visit.
   */
  async establishSession(): Promise<boolean> {
    const fromAddress = takeTokenFromHash();
    if (fromAddress !== null && (await exchangeTokenForCookie(fromAddress))) {
      cookieMode = true;
      return true;
    }
    const legacy = await loadLegacyApi();
    if (await legacy.findToken()) {
      cookieMode = false;
      return true;
    }
    cookieMode = await cookieAccepted();
    return cookieMode;
  },

  // ---------------- Console V2 routes (Architecture 13.7) ----------------

  async listProjects(): Promise<ProjectView[]> {
    const raw = await requestJson<unknown>(`${CONSOLE_PREFIX}/projects`, { method: "GET" });
    return asArray<ProjectView>(raw, "projects");
  },

  async createProject(body: ProjectBody): Promise<ProjectView> {
    return requestJson<ProjectView>(`${CONSOLE_PREFIX}/projects`, {
      method: "POST",
      body,
    });
  },

  /**
   * T-164: open the system folder dialog in the service process. `path` is the chosen folder,
   * or `null` when the user cancelled. Failures: 409 (a dialog is already open) and 503
   * `folder_picker_unavailable` (no dialog can be shown on this machine).
   */
  async browseProjectFolder(): Promise<{ path: string | null }> {
    return requestJson<{ path: string | null }>(`${CONSOLE_PREFIX}/projects:browse`, {
      method: "POST",
      body: {},
    });
  },

  async listConversations(): Promise<ConversationSummary[]> {
    const raw = await requestJson<unknown>(`${CONSOLE_PREFIX}/conversations`, { method: "GET" });
    return asArray<ConversationSummary>(raw, "conversations");
  },

  /** T-176: titles and public message text that contain `query` (never sealed answers). */
  async searchConsole(query: string, limit = 20, signal?: AbortSignal): Promise<SearchResult> {
    const qs = `q=${encodeURIComponent(query)}&limit=${encodeURIComponent(String(limit))}`;
    return requestJson<SearchResult>(`${CONSOLE_PREFIX}/search?${qs}`, { method: "GET", signal });
  },

  async createConversation(body: ConversationBody): Promise<ConversationSummary> {
    const raw = await requestJson<ConversationSummary | ConversationView>(
      `${CONSOLE_PREFIX}/conversations`,
      { method: "POST", body },
    );
    if ("conversation" in raw && raw.conversation) {
      return raw.conversation;
    }
    return raw as ConversationSummary;
  },

  async getConversation(conversationId: string, afterSeq = 0): Promise<ConversationView> {
    const qs = afterSeq > 0 ? `?after_seq=${encodeURIComponent(String(afterSeq))}` : "";
    return requestJson<ConversationView>(
      `${CONSOLE_PREFIX}/conversations/${encodeURIComponent(conversationId)}${qs}`,
      { method: "GET" },
    );
  },

  async patchConversation(
    conversationId: string,
    patch: ConversationPatch,
  ): Promise<ConversationSummary> {
    return requestJson<ConversationSummary>(
      `${CONSOLE_PREFIX}/conversations/${encodeURIComponent(conversationId)}`,
      { method: "PATCH", body: patch },
    );
  },

  /** T-168: ask the service to name the conversation; the new title is already stored. */
  async suggestConversationTitle(
    conversationId: string,
  ): Promise<{ title: string; model: string }> {
    return requestJson<{ title: string; model: string }>(
      `${CONSOLE_PREFIX}/conversations/${encodeURIComponent(conversationId)}:suggest-title`,
      { method: "POST", body: {} },
    );
  },

  /** T-158: the global default approval mode. */
  async getSettings(): Promise<ConsoleSettings> {
    return requestJson<ConsoleSettings>(`${CONSOLE_PREFIX}/settings`, { method: "GET" });
  },

  async putSettings(settings: ConsoleSettings): Promise<ConsoleSettings> {
    return requestJson<ConsoleSettings>(`${CONSOLE_PREFIX}/settings`, {
      method: "PUT",
      body: settings,
    });
  },

  /** T-158: ``null`` makes the conversation follow the global default. */
  async setConversationApproval(
    conversationId: string,
    mode: ApprovalMode | null,
  ): Promise<void> {
    await rawRequest(
      `${CONSOLE_PREFIX}/conversations/${encodeURIComponent(conversationId)}/approval`,
      { method: "PUT", body: { mode } },
    );
  },

  async addMember(conversationId: string, body: MemberBody): Promise<MemberView> {
    return requestJson<MemberView>(
      `${CONSOLE_PREFIX}/conversations/${encodeURIComponent(conversationId)}/members`,
      { method: "POST", body },
    );
  },

  async patchMember(memberId: string, patch: MemberPatch): Promise<MemberView> {
    return requestJson<MemberView>(
      `${CONSOLE_PREFIX}/members/${encodeURIComponent(memberId)}`,
      { method: "PATCH", body: patch },
    );
  },

  /** Remove a member from its conversation (T-179); its earlier answers stay. */
  async removeMember(memberId: string): Promise<void> {
    await rawRequest(`${CONSOLE_PREFIX}/members/${encodeURIComponent(memberId)}`, {
      method: "DELETE",
    });
  },

  async resendHistory(memberId: string): Promise<void> {
    await rawRequest(
      `${CONSOLE_PREFIX}/members/${encodeURIComponent(memberId)}:resend-history`,
      { method: "POST" },
    );
  },

  async postMessage(conversationId: string, body: MessageBody): Promise<PostResult> {
    return requestJson<PostResult>(
      `${CONSOLE_PREFIX}/conversations/${encodeURIComponent(conversationId)}/messages`,
      { method: "POST", body },
    );
  },

  async stopTurn(turnId: string): Promise<void> {
    await rawRequest(`${CONSOLE_PREFIX}/turns/${encodeURIComponent(turnId)}:stop`, {
      method: "POST",
    });
  },

  async listApprovals(): Promise<ApprovalView[]> {
    const raw = await requestJson<unknown>(`${CONSOLE_PREFIX}/approvals`, { method: "GET" });
    return asArray<ApprovalView>(raw, "approvals");
  },

  async resolveApproval(approvalId: string, optionId: string): Promise<ResolveResult> {
    return requestJson<ResolveResult>(
      `${CONSOLE_PREFIX}/approvals/${encodeURIComponent(approvalId)}:resolve`,
      { method: "POST", body: { option_id: optionId } },
    );
  },

  async uploadFile(file: File): Promise<PendingAttachment> {
    const raw = await requestJson<Record<string, unknown> | string>(
      `${CONSOLE_PREFIX}/uploads`,
      {
        method: "POST",
        rawBody: file,
        extraHeaders: {
          "X-Filename": encodeURIComponent(file.name || "upload"),
          "Content-Type": file.type || "application/octet-stream",
        },
      },
    );
    if (typeof raw === "string") {
      return { id: raw, name: file.name, size: file.size };
    }
    const id =
      typeof raw.id === "string"
        ? raw.id
        : typeof raw.upload_id === "string"
          ? raw.upload_id
          : typeof raw.upload === "string"
            ? raw.upload
            : "";
    return {
      id,
      name: typeof raw.filename === "string" ? raw.filename : file.name,
      size: typeof raw.size === "number" ? raw.size : file.size,
    };
  },

  openConversationStream(
    conversationId: string,
    callbacks: {
      onFrame: (frame: StreamFrame) => void;
      onReady?: () => void;
      onState?: (state: "connecting" | "open" | "down", error?: unknown) => void;
      onPing?: () => void;
    },
  ): SseStreamHandle {
    return openSseStream<StreamFrame>({
      url: () => `${CONSOLE_PREFIX}/conversations/${encodeURIComponent(conversationId)}/stream`,
      onData(payload, event) {
        if (event === "frame") callbacks.onFrame(payload);
        if (event === "ready") callbacks.onReady?.();
      },
      onState: callbacks.onState,
      onPing: callbacks.onPing,
    });
  },

  // ---------------- Existing Personal Service routes (/api/v1) ----------------

  async fetchQuotasAndModels(): Promise<{
    quotas: VendorQuotaInfo[];
    directory: ModelDirectoryView | null;
  }> {
    const [quotaRes, modelsRes] = await Promise.allSettled([
      requestJson<QuotaView>(`${API_PREFIX}/quota`, { method: "GET" }),
      requestJson<ModelDirectoryView>(`${API_PREFIX}/models`, { method: "GET" }),
    ]);
    const quotaRaw = quotaRes.status === "fulfilled" ? quotaRes.value : null;
    const directory = modelsRes.status === "fulfilled" ? modelsRes.value : null;
    return {
      quotas: normalizeQuotaAndModels(quotaRaw, directory),
      directory,
    };
  },

  /**
   * T-095: set one vendor's default model; a cautious model needs `confirmCautious`.
   * T-174: `effort` is the default thinking effort; null/absent clears it (CLI's own).
   */
  async setDefaultModel(
    vendor: Vendor,
    model: string,
    confirmCautious = false,
    effort: string | null = null,
  ): Promise<void> {
    await requestJson<ModelDirectoryView>(
      `${API_PREFIX}/models/defaults/${encodeURIComponent(vendor)}`,
      { method: "PUT", body: { model, confirm_cautious: confirmCautious, effort } },
    );
  },

  /** T-095: forget one vendor's default so it uses the vendor CLI's own. */
  async resetDefaultModel(vendor: Vendor): Promise<void> {
    await requestJson<ModelDirectoryView>(
      `${API_PREFIX}/models/defaults/${encodeURIComponent(vendor)}`,
      { method: "DELETE" },
    );
  },

  async refreshQuotas(): Promise<VendorQuotaInfo[]> {
    const quota = await requestJson<QuotaView>(`${API_PREFIX}/quota:refresh`, { method: "POST" });
    const directory = await requestJson<ModelDirectoryView>(`${API_PREFIX}/models`, {
      method: "GET",
    }).catch(() => null);
    return normalizeQuotaAndModels(quota, directory);
  },

  async getAskDetail(askId: string): Promise<AskDetail> {
    return requestJson<AskDetail>(`${API_PREFIX}/asks/${encodeURIComponent(askId)}`, {
      method: "GET",
    });
  },

  async cancelAsk(askId: string): Promise<AskCancelResponse> {
    return requestJson<AskCancelResponse>(
      `${API_PREFIX}/asks/${encodeURIComponent(askId)}:cancel`,
      { method: "POST" },
    );
  },

  openGlobalStream(callbacks: {
    getAfter: () => number;
    onEvent: (envelope: Record<string, unknown>) => void;
    onState?: (state: "connecting" | "open" | "down", error?: unknown) => void;
    onPing?: () => void;
  }): SseStreamHandle {
    return openSseStream<Record<string, unknown>>({
      url: () => `${API_PREFIX}/stream?after=${encodeURIComponent(String(callbacks.getAfter()))}`,
      onData: callbacks.onEvent,
      onState: callbacks.onState,
      onPing: callbacks.onPing,
    });
  },

  async fetchFileBlob(path: string): Promise<Blob> {
    const upload = /^U-[0-9a-f]{16}$/.test(path)
      ? path
      : /^\.orchestra\/uploads\/(U-[0-9a-f]{16})\/(?!\.{1,2}$)[^/\\]+$/.exec(path)?.[1];
    if (!upload) {
      throw new ConsoleApiFailure("仅支持预览此个人服务的上传图片", {
        code: "unsupported_image_path",
        hint: "请先上传图片，再引用该上传项",
      });
    }
    const response = await rawRequest(`${CONSOLE_PREFIX}/uploads/${upload}/image`, { method: "GET" });
    return response.blob();
  },
};
