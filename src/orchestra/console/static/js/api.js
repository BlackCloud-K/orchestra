// Access to the kernel's HTTP API. Every request carries the bearer token and the `console`
// entry header. The token lives in memory (and in sessionStorage for plain browsers); it is
// never put in a URL or in persistent browser storage and never logged.

const PREFIX = "/api/v1";
const TOKEN_KEY = "orchestra-token";

let token = null;

/** An API failure with the kernel's reason and hint (NFR-20) in the message. */
export class ApiFailure extends Error {
  constructor(message, { status = 0, code = "", hint = "" } = {}) {
    super(message);
    this.name = "ApiFailure";
    this.status = status;
    this.code = code;
    this.hint = hint;
  }
}

function waitForBridge(ms) {
  return new Promise((resolve) => {
    const done = () => resolve(window.pywebview?.api ?? null);
    window.addEventListener("pywebviewready", done, { once: true });
    setTimeout(done, ms);
  });
}

/** The token from the desktop bridge or sessionStorage; `null` when the user must paste it. */
export async function findToken() {
  if (token) return token;
  let bridge = window.pywebview?.api ?? null;
  // The desktop shell opens the page with ?desktop=1; pywebview adds its object only after the
  // page's scripts have started, so wait for it there instead of asking for the token.
  const desktop = new URLSearchParams(window.location?.search ?? "").has("desktop");
  if (!bridge && (desktop || window.pywebview)) bridge = await waitForBridge(5000);
  if (bridge && typeof bridge.get_token === "function") {
    try {
      const value = await bridge.get_token();
      if (value) {
        token = String(value);
        return token;
      }
    } catch {
      // fall through to sessionStorage
    }
  }
  try {
    const stored = window.sessionStorage.getItem(TOKEN_KEY);
    if (stored) {
      token = stored;
      return token;
    }
  } catch {
    // sessionStorage can be blocked; the paste form still works for this page load
  }
  return null;
}

export function setToken(value) {
  token = String(value).trim();
  try {
    window.sessionStorage.setItem(TOKEN_KEY, token);
  } catch {
    // keep it in memory only
  }
}

export function forgetToken() {
  token = null;
  try {
    window.sessionStorage.removeItem(TOKEN_KEY);
  } catch {
    // nothing stored
  }
}

export function headers(extra) {
  return {
    Authorization: `Bearer ${token ?? ""}`,
    "X-Orchestra-Entry": "console",
    ...(extra || {}),
  };
}

/** Turn an error response into an ApiFailure carrying the kernel's reason and hint. */
export async function failureOf(response) {
  let reason = `HTTP ${response.status}`;
  let code = "";
  let hint = "";
  try {
    const body = await response.json();
    if (body && typeof body === "object") {
      if (typeof body.reason === "string") reason = body.reason;
      else if (body.detail !== undefined) reason = JSON.stringify(body.detail);
      if (typeof body.code === "string") code = body.code;
      if (typeof body.hint === "string") hint = body.hint;
    }
  } catch {
    // not JSON: keep the status line
  }
  const text = hint ? `${reason}。${hint}` : reason;
  return new ApiFailure(text, { status: response.status, code, hint });
}

async function request(method, path, { body, rawBody, extraHeaders, signal } = {}) {
  const init = { method, headers: headers(extraHeaders), signal };
  if (body !== undefined) {
    init.body = JSON.stringify(body);
    init.headers["Content-Type"] = "application/json";
  } else if (rawBody !== undefined) {
    init.body = rawBody;
  }
  let response;
  try {
    response = await fetch(`${PREFIX}${path}`, init);
  } catch (err) {
    throw new ApiFailure(`无法连接内核：${err?.message || err}。确认内核仍在运行`, { code: "network" });
  }
  if (!response.ok) throw await failureOf(response);
  return response;
}

async function json(method, path, options) {
  const response = await request(method, path, options);
  return response.json();
}

function query(params) {
  const parts = [];
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined && value !== null && value !== "") {
      parts.push(`${encodeURIComponent(key)}=${encodeURIComponent(value)}`);
    }
  }
  return parts.length ? `?${parts.join("&")}` : "";
}

export const api = {
  health: () => json("GET", "/health"),
  setAutonomy: (autonomy) => json("PUT", "/project/autonomy", { body: { autonomy } }),
  reserve: () => json("GET", "/project/reserve"),
  consolePrefs: () => json("GET", "/console/prefs"),
  /** Whether the project holds the Orchestra skills (T-084): `{state: missing|outdated|current, files}`. */
  skillStatus: () => json("GET", "/skills/status"),
  /** Install them: the user's click in the console; writes skill files into the project. */
  installSkills: () => json("POST", "/skills:install"),
  saveConsolePrefs: (update) => json("PUT", "/console/prefs", { body: update }),
  /** Say the user is away or back (T-079). */
  setPresence: (away) => json("PUT", "/project/presence", { body: { away } }),
  setReserve: (five_hour, weekly) => json("PUT", "/project/reserve", { body: { five_hour, weekly } }),
  /** The unattended run (T-056): `{op: "end"}` (or `"start"` for a plan of older logs) or `{op: "budget", budget_pct, reason}`. */
  unattended: (body) => json("POST", "/project/unattended", { body }),
  status: (mission, scope) => json("GET", `/status${query({ mission, scope })}`),
  usage: (mission, range) => json("GET", `/usage${query({ mission, range })}`),
  renameThread: (id, title) => json("POST", `/chat/threads/${encodeURIComponent(id)}:rename`, { body: { title } }),
  hideThread: (id) => json("POST", `/chat/threads/${encodeURIComponent(id)}:hide`),
  stopThread: (id, members) =>
    json("POST", `/chat/threads/${encodeURIComponent(id)}:stop`, { body: { members: members || [] } }),
  suggestTitle: (id) => json("POST", `/chat/threads/${encodeURIComponent(id)}:suggest_title`),
  quota: () => json("GET", "/quota"),
  refreshQuota: () => json("POST", "/quota:refresh"),
  task: (id) => json("GET", `/tasks/${encodeURIComponent(id)}`),
  taskDiff: (id) => json("GET", `/tasks/${encodeURIComponent(id)}/diff`),
  approval: (id) => json("GET", `/approvals/${encodeURIComponent(id)}`),
  threads: () => json("GET", "/chat/threads"),
  createThread: (title) => json("POST", "/chat/threads", { body: title ? { title } : {} }),
  chatHistory: (after, thread) => json("GET", `/chat${query({ after, thread })}`),
  sendChat: (message) => json("POST", "/chat/messages", { body: message }),
  /** Both brains' settings; with a conversation, what applies there (T-075). */
  brains: (thread = null) => json("GET", thread ? `/brains?thread=${encodeURIComponent(thread)}` : "/brains"),
  /** `choice` may carry `thread`: then it is that conversation's own setting, else the default. */
  /** Read the vendors' model lists again (T-076); answers the model catalog. */
  refreshModels: () => json("POST", "/project/models:refresh"),
  chooseBrain: (member, choice) => json("POST", `/brains/${encodeURIComponent(member)}`, { body: choice }),
  /** Drop a conversation's own setting: the default applies there again. */
  resetBrain: (member, thread) =>
    json("DELETE", `/brains/${encodeURIComponent(member)}?thread=${encodeURIComponent(thread)}`),

  /** Approve or reject. The console click is the consent; `note` is recorded verbatim. */
  resolveApproval: (id, approved, question, note, resolutionMode = null, selected = null) =>
    json("POST", `/approvals/${encodeURIComponent(id)}:resolve`, {
      body: {
        approved,
        consent: { channel: "console", question: question || null, answer: note || null },
        ...(resolutionMode ? { resolution_mode: resolutionMode } : {}),
        ...(selected ? { selected } : {}),
      },
    }),

  /** Upload one file; the body is the file itself (T-031). */
  upload: (file) =>
    json("POST", "/uploads", {
      rawBody: file,
      extraHeaders: {
        "X-Filename": encodeURIComponent(file.name || "upload"),
        "Content-Type": file.type || "application/octet-stream",
      },
    }),

  /** Fetch a file under `.orchestra/` (project-relative path) as a Blob. */
  fileBlob: async (path) => {
    const encoded = String(path).split("/").map(encodeURIComponent).join("/");
    const response = await request("GET", `/files/${encoded}`);
    return response.blob();
  },
};

/** The streaming request is made by stream.js; it needs the same URL prefix and headers. */
export const streamUrl = (after, thread) => `${PREFIX}/stream${query({ after, thread })}`;
