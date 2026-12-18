// Console entry point: loads the initial data, keeps it current from the event stream and wires
// the panels together. Design: docs/console-design.md.

import { api, findToken, setToken, forgetToken, ApiFailure } from "./api.js";
import { startStream } from "./stream.js";
import { createStore } from "./store.js";
import { loadRenderer } from "./render_bridge.js";
import { createChatModel, readAllHistory } from "./chat_model.js";
import { createMessageList, createComposer, fillReportDetails } from "./chat.js";
import { createSearch } from "./search.js";
import { renderTasks, renderQuota, renderTopbar, renderOrderFilters, renderOrderDrawer } from "./panels.js";
import { createPrefs, createKernelPrefs, browserStorage } from "./prefs.js";
import { classOf, countByClass, FILTERS } from "./orders_model.js";
import { answeringMembers, collapseButton, defaultTitle, defaultRecipients, loadCollapsed, orderThreads, toggleCollapsed } from "./threads_model.js";
import { createThreadList } from "./threads.js";
import { renderMissions } from "./mission_panel.js";
import { cleanFolded, foldKey, withFolded } from "./scoreboard_model.js";
import { flipDirection } from "./tasks_model.js";
import { renderRanges, renderUsage } from "./usage_panel.js";
import { RANGES, DEFAULT_RANGE } from "./usage_model.js";
import { createApprovalList, submitDecision, askText, approvalHead } from "./cards.js";
import { createBrainBar } from "./brains.js";
import { withPending } from "./brains_model.js";
import { migrateRecipients } from "./members.js";
import { choosePlace, cleanPlace, placeKey, placeOf } from "./place_model.js";
import { ackKey, acknowledge, acknowledgeAll, afterEvent, cleanAcks, prune, unseen } from "./ack_model.js";
import { setupColumns, setupSections } from "./layout.js";
import { createQuotaPoller } from "./quota_poll.js";
import { debounce, describeError, selectionActive, h, icon, beatLoader } from "./util.js";
import { ACCENTS, accentLabel, connectingVisible, faviconFor, nextAccent, normalizeAccent, notifyDesktopAccent } from "./accent_model.js";
import { reserveRequest, reserveSummary } from "./reserve_model.js";
import { changesPendingApprovals, withoutClosedApprovals } from "./approvals_model.js";
import { awaySwitch } from "./presence_model.js";
import { skillNotice } from "./skill_model.js";

const $ = (id) => document.getElementById(id);
const DETAIL_PARALLEL = 3;
// Events that never change what the panels show; they do not trigger a re-read of /status.
const QUIET_EVENTS = new Set(["task.progress", "timer.fired", "notify.sent", "user.utterance"]);

const store = createStore({
  conn: { state: "down", seq: 0 },
  status: null,
  mission: null,
  quota: null,
  details: {},
  approvalDetails: {},
  panelErrors: {},
});

// Preferences live with the kernel so they survive a restart on another port (T-078). Without a
// token yet, or with the kernel out of reach, the page keeps the browser storage as before.
const prefs = (await findToken())
  ? await createKernelPrefs(browserStorage(), { load: api.consolePrefs, save: api.saveConsolePrefs })
  : createPrefs(browserStorage());
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "hidden") prefs.flush?.();
});
const oneOf = (list) => (v) => list.includes(v);
const DIRS = ["asc", "desc"];
const chat = createChatModel();
const taskUi = {
  drawer: null, // the work order open in the detail drawer
  reasons: new Set(),
  diffs: {},
  filter: prefs.get("orders.filter", "all", oneOf(FILTERS.map((f) => f.key))),
  dir: prefs.get("orders.sort", "desc", oneOf(DIRS)),
  toggle: null,
  toggleDiff: null,
  toggleReason: null,
};
const missionUi = {
  dir: prefs.get("missions.sort", "desc", oneOf(DIRS)),
};
const usageUi = {
  range: prefs.get("usage.range", DEFAULT_RANGE, oneOf(RANGES.map((r) => r.key))),
  tab: prefs.get("quota.tab", "project", oneOf(["project", "account"])),
  view: null,
};
let lastRecipients = migrateRecipients(prefs.get("recipients", {}, (v) => v && typeof v === "object"));
// Per conversation: whether "both answer" is blind (else one after the other), next to the order.
let lastBlind = prefs.get("recipients.blind", {}, (v) => v && typeof v === "object");
let brainsNow = [];
const pendingBrains = {}; // settings chosen on the start page: member -> { model, effort }
let threadList = null;
const approvalUi = { notes: {}, phases: {}, ticks: {}, open: new Set() };
const THEMES = ["system", "light", "dark"];
const PANELS = ["missions", "orders", "quota"];
const isList = (v) => Array.isArray(v);
const shellUi = {
  theme: prefs.get("theme", "system", oneOf(THEMES)),
  accent: normalizeAccent(prefs.get("accent", "ultramarine")),
  trayCollapsed: prefs.get("tray.collapsed", false, (v) => typeof v === "boolean"),
  attentionAll: false, // the tray lists every unseen failure instead of the first three
  panelsCollapsed: new Set(prefs.get("panels.collapsed", [], isList).filter((x) => PANELS.includes(x))),
};

/** Light, dark, or follow the system: data-theme on <html> overrides the media query. */
function applyTheme(choice) {
  const root = document.documentElement;
  if (choice === "light" || choice === "dark") root.dataset.theme = choice;
  else delete root.dataset.theme;
  for (const b of document.querySelectorAll("[data-theme-choice]")) {
    b.setAttribute("aria-checked", b.dataset.themeChoice === choice ? "true" : "false");
  }
}
applyTheme(shellUi.theme); // before the first paint of the panels

/** The accent: data-accent on <html> sets the tokens; the tab icon follows; the picker shows it. */
function applyAccent(name) {
  const accent = normalizeAccent(name);
  document.documentElement.dataset.accent = accent;
  const link = document.getElementById("favicon");
  if (link) link.setAttribute("href", faviconFor(accent));
  const btn = document.getElementById("accent-btn");
  if (btn) btn.title = `主色：${accentLabel(accent)}`;
  for (const option of document.querySelectorAll(".accent-option")) {
    option.setAttribute("aria-checked", option.dataset.accent === accent ? "true" : "false");
    option.tabIndex = option.dataset.accent === accent ? 0 : -1;
  }
}
applyAccent(shellUi.accent);

/** Choose an accent: applied at once, remembered, and handed to the desktop shell if there is one. */
function chooseAccent(name) {
  shellUi.accent = normalizeAccent(name);
  prefs.set("accent", shellUi.accent);
  applyAccent(shellUi.accent);
  notifyDesktopAccent(window.pywebview?.api, shellUi.accent);
}

/** Build the five options once and wire the button, the arrow keys and Esc. */
function setupAccentPicker() {
  const btn = $("accent-btn");
  const pop = $("accent-pop");
  const close = (refocus) => {
    pop.hidden = true;
    btn.setAttribute("aria-expanded", "false");
    if (refocus) btn.focus();
  };
  for (const accent of ACCENTS) {
    const option = h(
      "button",
      { type: "button", class: "accent-option", role: "radio", dataset: { accent: accent.key }, "aria-checked": "false" },
      h("span", { class: "swatch" }),
      h("span", { text: accent.label }),
      icon("accent-check"),
    );
    option.addEventListener("click", () => {
      chooseAccent(accent.key);
      close(true);
    });
    pop.appendChild(option);
  }
  btn.addEventListener("click", () => {
    pop.hidden = !pop.hidden;
    btn.setAttribute("aria-expanded", pop.hidden ? "false" : "true");
    if (!pop.hidden) pop.querySelector(`.accent-option[data-accent="${shellUi.accent}"]`)?.focus();
  });
  pop.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      e.stopPropagation();
      close(true);
      return;
    }
    const next = nextAccent(document.activeElement?.dataset?.accent ?? shellUi.accent, e.key);
    if (next === null) return;
    e.preventDefault();
    pop.querySelector(`.accent-option[data-accent="${next}"]`)?.focus();
  });
  document.addEventListener("click", (e) => {
    if (!pop.hidden && !$("accent-picker").contains(e.target)) close(false);
  });
  applyAccent(shellUi.accent);
}

// First connection: the large loader stays until the kernel was reached or reaching it failed.
const connectGate = { everLive: false, failed: false };
function paintConnecting() {
  $("connecting").hidden = !connectingVisible(connectGate);
}

let selectedMission = null; // the task chosen in the task column; null shows every task
let currentThread = "thread-1"; // null: the start page of a conversation not yet created
let threadsList = [{ id: "thread-1", title: "对话 1", last_round: 0 }];
let lastSeq = 0; // highest seq seen (shown in the status dot)
let cursor = 0; // where the stream resumes from
let quotaTimer = null;
let replayUntil = 0;
let replayPending = true;
let transportOpen = false;
let stream = null;
const applied = new Set();
const detailFetching = new Set();
let statusRequest = 0;
let composer = null;
let messageList = null;
let approvalList = null;
let brainBar = null;
let search = null;
let bannerTimer = null;

// ---------------------------------------------------------------- helpers

function showBanner(message) {
  const banner = $("banner");
  banner.textContent = message || "";
  banner.hidden = !message;
}

function unauthorized(err) {
  return err instanceof ApiFailure && err.status === 401;
}

function askForToken(message) {
  connectGate.failed = true;
  paintConnecting();
  if (stream) stream.stop();
  stream = null;
  forgetToken();
  $("token-error").textContent = message || "";
  $("token-form").hidden = false;
  $("token-input").focus();
}

function handleFailure(err, panel) {
  if (unauthorized(err)) {
    askForToken("令牌无效或已过期，请重新粘贴（令牌文件在内核的配置目录里）");
    return;
  }
  const errors = { ...store.get().panelErrors };
  errors[panel] = describeError(err);
  store.set({ panelErrors: errors });
}

function clearPanelError(panel) {
  const errors = store.get().panelErrors;
  if (errors[panel]) {
    const next = { ...errors };
    delete next[panel];
    store.set({ panelErrors: next });
  }
}

// Desktop notifications (approvals, failed orders, questions, the morning report) are sent by the
// kernel itself since T-084, so there are none here: a console that also showed them would double up.

// ---------------------------------------------------------------- data loading

let reserveView = null;

function showReserve() {
  const btn = $("reserve-btn");
  if (btn) btn.title = `额度余量：${reserveSummary(reserveView)}。只影响以后提交的工单。`;
  if (!reserveView || !$("reserve-pop").hidden) return;
  $("reserve-five").value = String(reserveView.five_hour);
  $("reserve-weekly").value = String(reserveView.weekly);
}

async function refreshReserve() {
  try {
    reserveView = await api.reserve();
    showReserve();
  } catch {
    // the setting is optional; the status panel reports connection problems
  }
}

async function refreshStatus() {
  const ticket = ++statusRequest;
  try {
    const status = await api.status(undefined, "all");
    if (ticket !== statusRequest) return;
    const state = store.get();
    if (state.status && status.seq < state.status.seq) return;
    if (selectedMission && !(status.missions || []).some((m) => m.id === selectedMission)) {
      selectedMission = null;
    }
    const mission = selectedMission;
    const details = { ...state.details };
    for (const task of status.tasks || []) {
      const before = (state.status?.tasks || []).find((t) => t.id === task.id);
      if (before && JSON.stringify(before) !== JSON.stringify(task)) delete details[task.id];
    }
    store.set({ status, mission, details });
    clearPanelError("status");
    prefetch(status);
  } catch (err) {
    handleFailure(err, "status");
  }
}

// GET /quota only returns the kernel's cached reading (it refreshes on its own schedule and
// costs no model tokens), so polling and the button just re-fetch that cache. Never below 30 s.
let quotaFetching = false;

async function refreshQuota({ live = false } = {}) {
  if (quotaFetching) return;
  quotaFetching = true;
  const button = $("quota-refresh");
  if (button) button.disabled = true;
  try {
    store.set({ quota: await (live ? api.refreshQuota() : api.quota()) });
    clearPanelError("quota");
  } catch (err) {
    handleFailure(err, "quota");
  } finally {
    quotaFetching = false;
    if (button) button.disabled = false;
  }
}

const quotaPoller = createQuotaPoller({ refresh: () => refreshQuota({ live: true }) });
const refreshStatusSoon = debounce(refreshStatus, 200);
const refreshQuotaSoon = debounce(() => refreshQuota({ live: false }), 400);
const refreshBrainsSoon = debounce(() => brainBar && brainBar.refresh(), 400);
const loadThreadsSoon = debounce(() => loadThreads(), 300);
const loadUsageSoon = debounce(() => loadUsage(), 600);

function generatingThreads() {
  return new Set(brainsNow.filter((b) => b.status === "answering" && b.thread).map((b) => b.thread));
}

function renderThreads() {
  if (threadList) threadList.render();
  $("start-page").hidden = currentThread !== null;
}

function applyRecipients() {
  if (!composer) return;
  const thread = threadsList.find((t) => t.id === currentThread);
  const blind = lastBlind[currentThread || "new"];
  composer.setRecipients(
    defaultRecipients(thread || { id: currentThread }, lastRecipients),
    typeof blind === "boolean" ? blind : true,
  );
}

async function loadThreads() {
  try {
    const res = await api.threads();
    if (Array.isArray(res?.threads)) {
      threadsList = res.threads;
      $("threads-error").hidden = true;
      if (currentThread && !threadsList.some((t) => t.id === currentThread)) {
        const next = orderThreads(threadsList)[0];
        if (next) await switchThread(next.id);
        else await openStartPage();
      }
      renderThreads();
      paintMissions();
    }
  } catch (err) {
    $("threads-error").textContent = `对话列表读取失败：${describeError(err)}`;
    $("threads-error").hidden = false;
  }
}

let placeRestored = false; // until the first start has chosen where to open, nothing is saved

/** Remember where the console is, at every switch (the window may close without a signal). */
function savePlace() {
  const project = store.get().status?.project;
  if (!placeRestored || !project) return;
  prefs.set(placeKey(project), placeOf(currentThread));
}

/** Open where the console was last left (T-075). The page has no address for a conversation. */
function restorePlace() {
  const project = store.get().status?.project;
  placeRestored = true;
  const place = choosePlace({
    stored: project ? prefs.get(placeKey(project), null, (v) => cleanPlace(v) !== null) : null,
    threads: threadsList,
  });
  if (place.kind === "thread") currentThread = place.id;
  else if (place.kind === "start") currentThread = null;
  savePlace();
  renderThreads();
}

async function openStartPage() {
  currentThread = null;
  savePlace();
  chat.reset();
  search?.reset();
  renderChat();
  renderThreads();
  applyRecipients();
  composer?.setAnswering([]);
  brainBar?.refresh();
  $("input").focus();
}

/** What was chosen on the start page becomes the new conversation's own setting. */
async function writePendingBrains(thread) {
  for (const [member, choice] of Object.entries(pendingBrains)) {
    try {
      await api.chooseBrain(member, { ...choice, thread });
    } catch (err) {
      showBanner(`模型设置：${describeError(err)}`);
    }
    delete pendingBrains[member];
  }
}

async function switchThread(threadId) {
  if (!threadId || threadId === currentThread) return;
  currentThread = threadId;
  savePlace();
  chat.reset();
  search?.reset();
  renderThreads();
  applyRecipients();
  composer?.setAnswering(answeringMembers(brainsNow, currentThread));
  brainBar?.refresh();
  await loadChatHistory();
  if (stream) {
    stream.stop();
    stream = startStream({
      getAfter: () => cursor,
      getThread: () => currentThread,
      onEvent,
      onState,
      onPing: checkLive,
    });
  }
}

async function loadChatHistory() {
  try {
    await readAllHistory(
      (after) => api.chatHistory(after, currentThread),
      (entries) => {
        for (const entry of entries) chat.apply(entry);
      },
    );
    renderChat();
    $("chat-note").hidden = true;
    return true;
  } catch (err) {
    if (unauthorized(err)) handleFailure(err, "chat");
    $("chat-note").textContent = `群聊历史暂时读不到：${describeError(err)}`;
    $("chat-note").hidden = false;
    return false;
  }
}

function fetchDetail(id) {
  if (detailFetching.has(id) || store.get().details[id]) return;
  detailFetching.add(id);
  api
    .task(id)
    .then((detail) => ({ ...detail }))
    .catch((err) => ({ error: describeError(err) }))
    .then((detail) => {
      detailFetching.delete(id);
      store.set({ details: { ...store.get().details, [id]: detail } });
      pumpDetails();
    });
}

let pending = [];
function prefetch(status) {
  pending = (status.tasks || []).map((t) => t.id).filter((id) => !store.get().details[id]);
  pumpDetails();
}

function pumpDetails() {
  while (detailFetching.size < DETAIL_PARALLEL && pending.length) {
    const id = pending.shift();
    if (!store.get().details[id]) fetchDetail(id);
  }
}

function loadApprovalDetails(approvals) {
  for (const a of approvals) {
    if (a.kind !== "requirements_review" || store.get().approvalDetails[a.id]) continue;
    api
      .approval(a.id)
      .then((detail) =>
        store.set({ approvalDetails: { ...store.get().approvalDetails, [a.id]: detail } }),
      )
      .catch(() => {});
  }
}

// ---------------------------------------------------------------- events

function onEvent(env) {
  const seq = env.seq;
  if (!Number.isFinite(seq) || applied.has(seq)) return;
  applied.add(seq);
  if (seq > cursor) cursor = seq;
  if (seq > lastSeq) {
    lastSeq = seq;
    store.set({ conn: { ...store.get().conn, seq: lastSeq } });
  }
  const type = String(env.type || "");
  const payload = env.payload && typeof env.payload === "object" ? env.payload : {};

  if (type === "chat.thread_created" || type === "chat.thread_renamed" || type === "chat.thread_hidden") {
    loadThreads();
    checkLive();
    return;
  }
  if (type === "task.cost_attributed" || type === "brain.turn_usage") loadUsageSoon();
  if (/^(seat|mission)\./.test(type)) loadThreadsSoon();
  if (type.startsWith("brain.") || type.startsWith("chat.")) refreshBrainsSoon();
  if (type.startsWith("chat.")) {
    const evThread = payload.thread || "thread-1";
    if (evThread === currentThread) {
      const rec = chat.apply(env);
      if (rec) renderChat();
    }
    if (type === "chat.message" && payload.author === "user") refreshStatusSoon(); // a message ends "away"
    checkLive();
    return;
  }
  if (type === "project.autonomy_set" && typeof payload.autonomy === "string") {
    const sel = $("autonomy-select");
    if (sel) sel.value = payload.autonomy;
  }
  if (type === "project.reserve_set") refreshReserve();
  if (type === "quota.snapshot") refreshQuotaSoon();
  if (changesPendingApprovals(type, payload)) {
    // The kernel closed approvals (a mission ended, one was resolved): drop them now, re-read.
    const dropped = withoutClosedApprovals(store.get().status, type, payload);
    if (dropped !== store.get().status) store.set({ status: dropped });
    refreshStatus();
  } else if (!QUIET_EVENTS.has(type)) refreshStatusSoon();
  const taskId = typeof payload.task === "string" ? payload.task : null;
  if (type.startsWith("task.") && taskId) {
    const marks = afterEvent(ackState.marks, type, taskId, seq);
    if (marks !== ackState.marks) setAcks(marks);
  }
  if (type.startsWith("task.") && taskId && store.get().details[taskId]) {
    const details = { ...store.get().details };
    delete details[taskId];
    store.set({ details });
    pending.push(taskId);
    pumpDetails();
  }
  checkLive();
}

function checkLive() {
  const conn = store.get().conn;
  if (transportOpen && !replayPending && lastSeq >= replayUntil) {
    if (conn.state !== "live") store.set({ conn: { ...conn, state: "live" } });
  }
}

function onState(state, info) {
  const conn = store.get().conn;
  if (state === "connecting") {
    transportOpen = false;
    replayPending = true;
    store.set({ conn: { ...conn, state: "syncing" } });
  } else if (state === "open") {
    transportOpen = true;
    api
      .health()
      .then((health) => {
        replayUntil = Math.max(replayUntil, Number(health.seq) || 0);
      })
      .catch(() => {})
      .finally(() => {
        replayPending = false;
        checkLive();
      });
    refreshStatus();
    refreshQuota();
  } else {
    transportOpen = false;
    store.set({ conn: { ...conn, state: "down" } });
    if (unauthorized(info?.error)) askForToken("令牌无效或已过期，请重新粘贴");
  }
}

// ---------------------------------------------------------------- rendering

let chatFrame = 0;
let paintDeferred = false;

function renderChat() {
  if (chatFrame) return;
  chatFrame = requestAnimationFrame(() => {
    chatFrame = 0;
    if (selectionActive()) {
      paintDeferred = true; // repainting would drop the user's selection; wait for its release
      return;
    }
    const state = store.get();
    // The commander of the conversation on screen: the brain whose session holds a seat in it.
    const here = threadsList.find((t) => t.id === currentThread);
    const commander = ["claude", "gemini", "codex"].includes(here?.seat_member) ? here.seat_member : null;
    messageList.update(chat, {
      commander,
      typing: chat.typing(),
      delivered: chat.delivered,
      onError: showBanner,
    });
    search?.refresh();
  });
}

const CONN_LABELS = { live: "实时", syncing: "补齐中", down: "断开" };

function renderConn(conn) {
  if (conn.state === "live") connectGate.everLive = true;
  paintConnecting();
  $("conn-dot").className = `dot ${conn.state}`;
  $("conn-text").textContent = `${CONN_LABELS[conn.state] || conn.state} · #${conn.seq}`;
}

function renderPanelErrors(errors) {
  for (const key of ["status", "quota", "usage"]) {
    const el = $(`${key}-error`);
    el.textContent = errors[key] ? `读取失败：${errors[key]}` : "";
    el.hidden = !errors[key];
  }
}

function attentionOrders(state) {
  return (state.status?.tasks || []).filter((t) => !t.superseded && classOf(t) === "attention");
}

// "知道了" marks of failed orders, per project (T-074). Loaded once the project name is known.
const ackState = { project: null, marks: {} };

function syncAcks(status) {
  const project = status?.project || "";
  if (!status) return;
  if (ackState.project !== project) {
    ackState.project = project;
    ackState.marks = cleanAcks(prefs.get(ackKey(project), {}));
  }
  const tasks = status.tasks || [];
  const pruned = prune(
    ackState.marks,
    tasks.filter((t) => classOf(t) === "attention").map((t) => t.id),
    tasks.map((t) => t.id),
  );
  if (pruned !== ackState.marks) setAcks(pruned);
}

function setAcks(marks) {
  ackState.marks = marks;
  prefs.set(ackKey(ackState.project || ""), marks);
}

/** Orders in the tray: failed or blocked and not marked as seen. */
function unseenOrders(state) {
  return unseen(attentionOrders(state), ackState.marks);
}

/** The tray above the composer: approvals first; failed or blocked orders as chips beside them. */
function renderTray(state) {
  const approvals = state.status?.pending_approvals || [];
  syncAcks(state.status);
  const attention = unseenOrders(state);
  const tray = $("tray");
  tray.hidden = !approvals.length && !attention.length;
  const attentionOnly = !approvals.length;
  tray.classList.toggle("attention-only", attentionOnly);
  const collapsed = shellUi.trayCollapsed && !attentionOnly;
  tray.classList.toggle("collapsed", collapsed);
  const toggle = $("tray-toggle");
  toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
  toggle.disabled = attentionOnly;
  const putOff = approvals.some((a) => a.deferred); // questions the brains were refused (T-079)
  tray.querySelector(".tray-title").textContent = attentionOnly || putOff ? "需要你处理" : "待你审批";
  const peek = approvals.length
    ? approvals.map((a) => approvalHead(a, state.status?.unattended || null).title).join(" · ")
    : `${attention.length} 个工单失败或在等你回答`;
  $("tray-peek").textContent = collapsed || attentionOnly ? peek : "";
  const chips = $("attention-chips");
  const shown = shellUi.attentionAll ? attention : attention.slice(0, 3);
  const seen = (t) => {
    setAcks(acknowledge(ackState.marks, t, lastSeq));
    renderTray(store.get());
  };
  chips.replaceChildren(
    ...shown.map((t) =>
      h(
        "span",
        { class: `attention-chip-wrap${t.status === "blocked" ? " blocked" : ""}` },
        h(
          "button",
          {
            type: "button",
            class: `attention-chip${t.status === "blocked" ? " blocked" : ""}`,
            title: `${t.title}：${t.status === "blocked" ? "等你回答" : "失败"}，点击查看详情`,
            onclick: () => taskUi.toggle(t.id, true),
          },
          icon("alert"),
          h("span", { text: `${t.id} ${t.status === "blocked" ? "等你回答" : "失败"}` }),
        ),
        h("button", {
          type: "button",
          class: "attention-ack",
          text: "×",
          title: "知道了：不再在这里提醒（工单列表里仍显示；重试后再失败会重新提醒）",
          "aria-label": `知道了：${t.id}`,
          onclick: () => seen(t),
        }),
      ),
    ),
    ...(attention.length > 3
      ? [
          h("button", {
            type: "button",
            class: "btn ghost attention-more",
            text: shellUi.attentionAll ? "收起" : `+${attention.length - 3}`,
            onclick: () => {
              shellUi.attentionAll = !shellUi.attentionAll;
              renderTray(store.get());
            },
          }),
        ]
      : []),
    ...(attention.length > 1
      ? [
          h("button", {
            type: "button",
            class: "btn ghost attention-all",
            text: "全部知道了",
            onclick: () => {
              setAcks(acknowledgeAll(ackState.marks, attention, lastSeq));
              renderTray(store.get());
            },
          }),
        ]
      : []),
  );
  const badge = $("approvals-badge");
  badge.hidden = !approvals.length;
  $("approvals-badge-text").textContent = `${approvals.length} 项待审批`;
}

/** The "我先离开 / 我回来了" switch beside 额度余量 in the composer (T-079). */
function renderAway(presence) {
  const button = $("away-toggle");
  if (!button) return;
  const view = awaySwitch(presence);
  button.textContent = view.label;
  button.title = view.title;
  button.disabled = view.disabled;
  button.classList.toggle("active", view.active);
  button.setAttribute("aria-pressed", view.active ? "true" : "false");
  button.dataset.away = view.away ? "1" : "0";
}

function renderApprovals(state) {
  const approvals = state.status?.pending_approvals || [];
  renderTray(state);
  approvalList.update(approvals, approvalUi, {
    unattended: state.status?.unattended || null,
    rerender: () => renderApprovals(store.get()),
    details: state.approvalDetails,
    resolve: async (approval, approved, note, resolutionMode = null, selected = null) => {
      approvalUi.phases[approval.id] = { state: "submitting", error: "" };
      renderApprovals(store.get());
      const phase = await submitDecision(approval, approved, note, resolutionMode, selected);
      approvalUi.phases[approval.id] = phase;
      renderApprovals(store.get());
      if (phase.state === "submitted") refreshStatusSoon();
    },
    ask: (approval) => {
      composer.prefill(askText(approval));
      $("app").classList.remove("drawer-open");
    },
  });
  loadApprovalDetails(approvals);
}

/** Collapse or expand the conversation sidebar; the button stays so it can be opened again. */
function applyThreadsCollapsed(collapsed) {
  $("app").classList.toggle("threads-collapsed", collapsed);
  const { text, label } = collapseButton(collapsed);
  const button = $("threads-toggle");
  button.textContent = text;
  button.title = label;
  button.setAttribute("aria-label", label);
  button.setAttribute("aria-expanded", collapsed ? "false" : "true");
}

function ordersOf(state) {
  const all = state.status?.tasks || [];
  return state.mission ? all.filter((t) => t.mission === state.mission) : all;
}

function renderTaskPanel(state) {
  const orders = ordersOf(state);
  renderOrderFilters($("orders-filters"), countByClass(orders), taskUi.filter, (key) => {
    taskUi.filter = key;
    prefs.set("orders.filter", key);
    renderTaskPanel(store.get());
  });
  $("orders-sort").textContent = taskUi.dir === "desc" ? "编号 ↓" : "编号 ↑";
  renderTasks($("tasks-body"), $("tasks-summary"), state, taskUi, orders);
  renderDrawer(state);
}

/** The order detail drawer; it closes by itself when its order is no longer in /status. */
function renderDrawer(state) {
  const id = taskUi.drawer;
  const task = id ? (state.status?.tasks || []).find((t) => t.id === id) : null;
  if (id && !task && state.status) taskUi.drawer = null;
  const open = Boolean(taskUi.drawer && task);
  $("order-drawer").hidden = !open;
  $("order-scrim").hidden = !open;
  if (open) renderOrderDrawer($("drawer-body"), $("drawer-title"), task, state.details[id], taskUi);
}

function closeDrawer() {
  if (!taskUi.drawer) return false;
  taskUi.drawer = null;
  renderTaskPanel(store.get());
  return true;
}

/** Fold or unfold one section of the side column; the choice is kept in prefs. */
function applyPanelCollapsed() {
  for (const panel of document.querySelectorAll(".panel[data-panel]")) {
    const collapsed = shellUi.panelsCollapsed.has(panel.dataset.panel);
    panel.classList.toggle("collapsed", collapsed);
    panel.querySelector(".panel-toggle")?.setAttribute("aria-expanded", collapsed ? "false" : "true");
  }
}

function renderProject(status) {
  const name = status?.project || "";
  const el = $("project-name");
  el.textContent = name;
  el.title = name ? `项目文件夹：${name}` : "";
  el.hidden = !name;
  document.title = name ? `${name} · Orchestra 控制台` : "Orchestra 控制台";
}

// Folded task checklists, per project, kept in prefs: open until the user folds one (T-077).
const foldState = { project: null, ids: [] };

function foldedIds() {
  const project = store.get().status?.project || "";
  if (foldState.project !== project) {
    foldState.project = project;
    foldState.ids = cleanFolded(prefs.get(foldKey(project), []));
  }
  return foldState.ids;
}

function missionCtx() {
  const state = store.get();
  return {
    isFolded: (id) => foldedIds().includes(id),
    setFolded: (id, fold) => {
      foldState.ids = withFolded(foldedIds(), id, fold);
      prefs.set(foldKey(foldState.project), foldState.ids);
    },
    dir: missionUi.dir,
    selected: state.mission,
    threads: threadsList,
    select: selectMission,
    jump: (thread) => switchThread(thread),
  };
}

function paintMissions() {
  renderMissions(
    $("missions-body"),
    $("missions-summary"),
    $("missions-sort"),
    store.get().status?.missions || [],
    missionCtx(),
  );
}

function selectMission(id) {
  selectedMission = id;
  store.set({ mission: id });
  paintMissions();
  loadUsage();
}

// ---------------------------------------------------------------- usage

async function loadUsage() {
  if (usageUi.tab !== "project") return;
  const ticket = ++usageTicket;
  try {
    const view = await api.usage(selectedMission || undefined, usageUi.range);
    if (ticket !== usageTicket) return;
    usageUi.view = view;
    clearPanelError("usage");
  } catch (err) {
    if (ticket === usageTicket) handleFailure(err, "usage");
  }
  paintUsage();
}
let usageTicket = 0;

function paintUsage() {
  const project = usageUi.tab === "project";
  $("usage-body").hidden = !project;
  $("usage-ranges").hidden = !project;
  $("quota-body").hidden = project;
  renderRanges($("usage-ranges"), usageUi.range, (key) => {
    usageUi.range = key;
    prefs.set("usage.range", key);
    usageUi.view = null;
    paintUsage();
    loadUsage();
  });
  renderUsage($("usage-body"), usageUi.view, selectedMission);
  const tabs = $("quota-tabs");
  tabs.replaceChildren();
  for (const [key, label] of [["project", "本项目消耗"], ["account", "账户额度"]]) {
    const b = document.createElement("button");
    b.type = "button";
    b.className = `chip${usageUi.tab === key ? " on" : ""}`;
    b.setAttribute("role", "tab");
    b.setAttribute("aria-selected", usageUi.tab === key ? "true" : "false");
    b.textContent = label;
    b.addEventListener("click", () => {
      usageUi.tab = key;
      prefs.set("quota.tab", key);
      paintUsage();
      if (key === "project") loadUsage();
    });
    tabs.appendChild(b);
  }
}

let last = {};
function render(state) {
  if (selectionActive()) {
    paintDeferred = true;
    return;
  }
  if (last.conn !== state.conn) renderConn(state.conn);
  if (last.status !== state.status || last.mission !== state.mission) {
    renderTopbar($("mode-pill"), state);
    renderProject(state.status);
    renderApprovals(state);
    paintMissions();
  }
  if (last.status !== state.status || last.details !== state.details || last.mission !== state.mission) {
    renderTaskPanel(state);
  }
  if (last.approvalDetails !== state.approvalDetails) renderApprovals(state);
  if (last.quota !== state.quota) renderQuota($("quota-body"), $("quota-summary"), state.quota);
  if (last.panelErrors !== state.panelErrors) renderPanelErrors(state.panelErrors);
  if (last.status !== state.status) {
    renderChat();
    const sel = $("autonomy-select");
    if (sel && state.status?.autonomy) sel.value = state.status.autonomy;
    renderAway(state.status?.presence);
  }
  last = state;
}

// ---------------------------------------------------------------- boot

function bindShell() {
  taskUi.toggle = (id, keepOpen = false) => {
    if (taskUi.drawer === id && !keepOpen) taskUi.drawer = null;
    else {
      taskUi.drawer = id;
      fetchDetail(id);
    }
    renderTaskPanel(store.get());
    if (taskUi.drawer) $("drawer-close").focus();
  };
  taskUi.toggleDiff = async (id) => {
    if (taskUi.diffs[id]) {
      delete taskUi.diffs[id];
      renderTaskPanel(store.get());
      return;
    }
    taskUi.diffs[id] = { loading: true };
    renderTaskPanel(store.get());
    try {
      taskUi.diffs[id] = await api.taskDiff(id);
    } catch (err) {
      taskUi.diffs[id] = { error: describeError(err) };
    }
    renderTaskPanel(store.get());
  };
  taskUi.toggleReason = (id) => {
    if (taskUi.reasons.has(id)) taskUi.reasons.delete(id);
    else taskUi.reasons.add(id);
    renderTaskPanel(store.get());
  };
  $("away-toggle")?.addEventListener("click", async (e) => {
    const button = e.currentTarget;
    button.disabled = true;
    try {
      await api.setPresence(button.dataset.away === "1");
      await refreshStatus();
    } catch (err) {
      const box = $("send-error");
      if (box) {
        box.textContent = describeError(err);
        box.hidden = false;
      }
    } finally {
      renderAway(store.get().status?.presence);
    }
  });
  $("autonomy-select")?.addEventListener("change", async (e) => {
    const sel = e.currentTarget;
    const next = sel.value;
    const prev = store.get().status?.autonomy || "auto";
    sel.disabled = true;
    try {
      await api.setAutonomy(next);
      await refreshStatus();
    } catch (err) {
      sel.value = prev;
      const box = $("send-error");
      if (box) {
        box.textContent = describeError(err);
        box.hidden = false;
      }
    } finally {
      sel.disabled = false;
    }
  });
  $("reserve-btn")?.addEventListener("click", () => {
    const pop = $("reserve-pop");
    pop.hidden = !pop.hidden;
    $("reserve-btn").setAttribute("aria-expanded", String(!pop.hidden));
    if (pop.hidden) return;
    $("reserve-error").hidden = true;
    showReserve();
  });
  $("reserve-save")?.addEventListener("click", async () => {
    const box = $("reserve-error");
    const body = reserveRequest($("reserve-five").value, $("reserve-weekly").value);
    if (body.error) {
      box.textContent = body.error;
      box.hidden = false;
      return;
    }
    $("reserve-save").disabled = true;
    try {
      await api.setReserve(body.five_hour, body.weekly);
      box.hidden = true;
      $("reserve-pop").hidden = true;
      $("reserve-btn").setAttribute("aria-expanded", "false");
      await refreshReserve();
    } catch (err) {
      box.textContent = describeError(err);
      box.hidden = false;
    } finally {
      $("reserve-save").disabled = false;
    }
  });
  $("orders-sort").addEventListener("click", () => {
    taskUi.dir = flipDirection(taskUi.dir);
    prefs.set("orders.sort", taskUi.dir);
    renderTaskPanel(store.get());
  });
  $("missions-sort").addEventListener("click", () => {
    missionUi.dir = flipDirection(missionUi.dir);
    prefs.set("missions.sort", missionUi.dir);
    paintMissions();
  });
  $("quota-refresh").addEventListener("click", () => {
    if (usageUi.tab === "project") loadUsage();
    else quotaPoller.trigger();
  });
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      quotaPoller.stop();
    } else if ($("token-form").hidden) {
      quotaPoller.start({ immediate: true });
    }
  });
  applyThreadsCollapsed(loadCollapsed(prefs));
  const columns = setupColumns(prefs, $("app"));
  setupSections(prefs, $("side"));
  $("threads-toggle").addEventListener("click", () => {
    applyThreadsCollapsed(toggleCollapsed(prefs, $("app").classList.contains("threads-collapsed")));
    columns.apply();
  });
  $("side-toggle").addEventListener("click", () => $("app").classList.toggle("drawer-open"));
  $("backdrop").addEventListener("click", () => $("app").classList.remove("drawer-open"));
  $("order-scrim").addEventListener("click", closeDrawer);
  $("drawer-close").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    if (!closeDrawer()) $("app").classList.remove("drawer-open");
  });
  for (const b of document.querySelectorAll("[data-theme-choice]")) {
    b.addEventListener("click", () => {
      shellUi.theme = b.dataset.themeChoice;
      prefs.set("theme", shellUi.theme);
      applyTheme(shellUi.theme);
    });
  }
  applyPanelCollapsed();
  for (const panel of document.querySelectorAll(".panel[data-panel]")) {
    panel.querySelector(".panel-toggle")?.addEventListener("click", () => {
      const key = panel.dataset.panel;
      if (shellUi.panelsCollapsed.has(key)) shellUi.panelsCollapsed.delete(key);
      else shellUi.panelsCollapsed.add(key);
      prefs.set("panels.collapsed", [...shellUi.panelsCollapsed]);
      applyPanelCollapsed();
    });
  }
  $("tray-toggle").addEventListener("click", () => {
    shellUi.trayCollapsed = !shellUi.trayCollapsed;
    prefs.set("tray.collapsed", shellUi.trayCollapsed);
    renderTray(store.get());
  });
  $("approvals-badge").addEventListener("click", () => {
    shellUi.trayCollapsed = false;
    prefs.set("tray.collapsed", false);
    renderTray(store.get());
    $("tray").scrollIntoView({ block: "nearest", behavior: "smooth" });
    $("tray").querySelector(".appr-quick .btn.primary")?.focus();
  });
  document.addEventListener("selectionchange", () => {
    if (!paintDeferred || selectionActive()) return;
    paintDeferred = false;
    render(store.get());
    renderChat();
  });
  $("token-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const value = $("token-input").value.trim();
    if (!value) return;
    setToken(value);
    $("token-input").value = "";
    $("token-form").hidden = true;
    start();
  });
  $("retry-btn").addEventListener("click", () => start());
  $("skill-install-btn").addEventListener("click", installSkillsClicked);
  brainBar = createBrainBar($("brain-bar"), {
    load: async () => {
      try {
        const view = await api.brains(currentThread);
        if (view && currentThread === null) view.brains = withPending(view.brains, pendingBrains);
        brainsNow = view?.brains || [];
        composer?.setDefaultOrder(view?.sequential_order);
        composer?.setAnswering(answeringMembers(brainsNow, currentThread));
        renderThreads();
        paintMissions();
        return view;
      } catch (err) {
        if (err instanceof ApiFailure && err.status === 404) return null; // this kernel hosts no brains
        throw err;
      }
    },
    // On the start page there is no conversation yet: the choice waits and is written to the
    // conversation when it is created (T-075).
    choose: async (member, choice) => {
      if (currentThread === null) pendingBrains[member] = choice;
      else await api.chooseBrain(member, { ...choice, thread: currentThread });
    },
    restore: async (member) => {
      if (currentThread === null) delete pendingBrains[member];
      else await api.resetBrain(member, currentThread);
    },
    makeDefault: async (member, choice) => {
      await api.chooseBrain(member, choice);
      if (currentThread === null) delete pendingBrains[member];
      else await api.resetBrain(member, currentThread);
    },
    startPage: () => currentThread === null,
    refreshModels: async () => {
      await api.refreshModels();
    },
    confirm: (text) => window.confirm(text),
    onFailure: (err) => {
      if (unauthorized(err)) {
        askForToken("令牌无效或已过期，请重新粘贴");
        return;
      }
      showBanner(`模型设置：${describeError(err)}`);
      if (bannerTimer !== null) clearTimeout(bannerTimer);
      bannerTimer = setTimeout(() => showBanner(""), 8000);
    },
  });
  search = createSearch(
    {
      root: $("messages"),
      bar: $("chat-search"),
      input: $("chat-search-input"),
      count: $("chat-search-count"),
      prev: $("chat-search-prev"),
      next: $("chat-search-next"),
      close: $("chat-search-close"),
    },
    { ready: () => fillReportDetails($("messages")), focusComposer: () => $("input").focus() },
  );
  messageList = createMessageList($("messages"), $("jump-latest"), $("jump-count"));
  approvalList = createApprovalList($("approvals-body"), $("approvals-count"));
  threadList = createThreadList(
    $("thread-list"),
    {
      select: (id) => switchThread(id),
      rename: async (id, title) => {
        if (!title) throw new Error("对话名不能为空");
        await api.renameThread(id, title);
        await loadThreads();
      },
      aiName: async (id) => {
        await api.suggestTitle(id);
        await loadThreads();
      },
      remove: async (id) => {
        await api.hideThread(id);
        await loadThreads();
      },
    },
    () => ({ threads: threadsList, current: currentThread, generating: generatingThreads() }),
  );
  $("new-thread-btn").addEventListener("click", () => openStartPage());
  composer = createComposer({
    getThread: () => currentThread,
    // The first message creates the conversation, named after its first 20 characters.
    resolveThread: async (text) => {
      const created = await api.createThread(defaultTitle(text));
      await writePendingBrains(created.id);
      // What was picked on the start page belongs to the new conversation.
      if (lastRecipients.new) {
        lastRecipients = { ...lastRecipients, [created.id]: lastRecipients.new };
        prefs.set("recipients", lastRecipients);
      }
      if (lastBlind.new !== undefined) {
        lastBlind = { ...lastBlind, [created.id]: lastBlind.new };
        prefs.set("recipients.blind", lastBlind);
      }
      await loadThreads();
      await switchThread(created.id);
      return created.id;
    },
    onPick: (members, blind) => {
      lastRecipients = { ...lastRecipients, [currentThread || "new"]: members };
      prefs.set("recipients", lastRecipients);
      lastBlind = { ...lastBlind, [currentThread || "new"]: blind };
      prefs.set("recipients.blind", lastBlind);
    },
    onSent: () => {},
    onStop: async (members) => {
      await api.stopThread(currentThread, members);
      brainBar.refresh();
    },
    onError: (err) => {
      if (unauthorized(err)) askForToken("令牌无效或已过期，请重新粘贴");
    },
  });
  paintUsage();
  store.subscribe(render);
  renderConn(store.get().conn);
}

let skillBusy = false;

function paintSkillNote(view, error) {
  const notice = skillNotice(view);
  const box = $("skill-note");
  if (!box) return;
  box.hidden = !notice;
  if (!notice) return;
  $("skill-note-text").textContent = error ? `${notice.text} 安装没有成功：${error}` : notice.text;
  const button = $("skill-install-btn");
  button.textContent = notice.button;
  button.disabled = skillBusy;
  $("skill-note-hint").textContent = notice.hint;
}

async function refreshSkillNote() {
  try {
    paintSkillNote(await api.skillStatus(), "");
  } catch {
    paintSkillNote(null, ""); // an older kernel without the endpoint: say nothing
  }
}

async function installSkillsClicked() {
  if (skillBusy) return;
  skillBusy = true;
  paintSkillNote(await api.skillStatus().catch(() => null), "");
  try {
    paintSkillNote(await api.installSkills(), "");
  } catch (err) {
    paintSkillNote(await api.skillStatus().catch(() => null), describeError(err));
  } finally {
    skillBusy = false;
    refreshSkillNote();
  }
}

async function start() {
  connectGate.failed = false;
  paintConnecting();
  showBanner("");
  if (stream) stream.stop();
  stream = null;
  await refreshStatus();
  if (!$("token-form").hidden) return; // refreshStatus asked for a token
  refreshQuota({ live: true });
  refreshReserve();
  refreshSkillNote();
  brainBar.refresh();
  await loadThreads();
  if (!placeRestored) restorePlace();
  applyRecipients();
  brainBar.refresh();
  loadUsage();
  const haveHistory = currentThread === null ? true : await loadChatHistory();
  if (!$("token-form").hidden) return;
  const status = store.get().status;
  if (!status) {
    showBanner("读不到内核状态，请确认内核在运行");
    connectGate.failed = true;
    paintConnecting();
    $("retry-btn").hidden = false;
    store.set({ conn: { state: "down", seq: lastSeq } });
  }
  $("retry-btn").hidden = Boolean(status);
  lastSeq = Math.max(lastSeq, status?.seq || 0);
  replayUntil = Math.max(replayUntil, status?.seq || 0);
  // Without chat history the stream replays everything once; with it, only what is new.
  cursor = Math.max(cursor, haveHistory ? status?.seq || 0 : 0);
  store.set({ conn: { ...store.get().conn, seq: lastSeq } });
  stream = startStream({
    getAfter: () => cursor,
    getThread: () => currentThread,
    onEvent,
    onState,
    onPing: checkLive,
  });
  quotaPoller.start({ immediate: false });
}

async function boot() {
  $("connecting").prepend(beatLoader("lg"));
  setupAccentPicker();
  await loadRenderer();
  bindShell();
  const token = await findToken();
  if (!token) {
    askForToken("");
    return;
  }
  await start();
}

boot().catch((err) => {
  showBanner(`页面启动失败：${describeError(err)}`);
  console.error(err);
});
