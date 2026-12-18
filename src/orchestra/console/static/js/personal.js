// The personal console (T-095): personal records, their detail and cancel, models and quota with
// each vendor's default, and the personal service itself. It reads the personal service's API
// with the local token; the list is polled (ids, statuses and lengths only) and a request's text
// is read only when its detail is opened. Nothing here subscribes to a project kernel.

import { findToken, forgetToken, setToken } from "./api.js";
import { personalApi } from "./personal_api.js";
import {
  STATUS_FILTERS,
  canCancel,
  connectionView,
  defaultRequest,
  entryLabel,
  filterAsks,
  filterCounts,
  formatDuration,
  formatTime,
  isFinished,
  modelRows,
  modelText,
  nextPollDelay,
  poolView,
  reconcileStops,
  sameRunning,
  statusView,
  stopQuestion,
  vendorLabel,
} from "./personal_model.js";
import { browserStorage, createPrefs } from "./prefs.js";
import { faviconFor, normalizeAccent } from "./accent_model.js";
import { clear, describeError, h } from "./util.js";

const $ = (id) => document.getElementById(id);
const prefs = createPrefs(browserStorage());
const THEMES = ["system", "light", "dark"];
const VIEWS = ["asks", "models", "service"];
const SERVICE_EVERY = 5; // the service status is read every 5th poll

const ui = {
  view: VIEWS.includes(prefs.get("personal.view", "asks")) ? prefs.get("personal.view", "asks") : "asks",
  filter: prefs.get("personal.filter", "all", (v) => STATUS_FILTERS.some(([key]) => key === v)),
  items: [],
  stopped: new Set(),
  openId: null,
  detail: null,
  connected: false,
  failures: 0,
  stopping: false,
  polls: 0,
  timer: null,
  modelsLoaded: false,
  service: null,
};

// ------------------------------------------------------------------ appearance

function applyTheme(choice) {
  const root = document.documentElement;
  if (choice === "light" || choice === "dark") root.dataset.theme = choice;
  else delete root.dataset.theme;
  for (const b of document.querySelectorAll("[data-theme-choice]")) {
    b.setAttribute("aria-checked", b.dataset.themeChoice === choice ? "true" : "false");
  }
}

function applyAccent() {
  const accent = normalizeAccent(prefs.get("accent", "ultramarine"));
  document.documentElement.dataset.accent = accent;
  $("favicon")?.setAttribute("href", faviconFor(accent));
}

applyTheme(prefs.get("theme", "system", (v) => THEMES.includes(v)));
applyAccent();
for (const b of document.querySelectorAll("[data-theme-choice]")) {
  b.addEventListener("click", () => {
    prefs.set("theme", b.dataset.themeChoice);
    applyTheme(b.dataset.themeChoice);
  });
}

// ------------------------------------------------------------------ small helpers

function showError(id, err) {
  const node = $(id);
  if (!node) return;
  if (err) {
    node.textContent = describeError(err);
    node.hidden = false;
  } else {
    node.textContent = "";
    node.hidden = true;
  }
}

function banner(text, failed = false) {
  const node = $("p-banner");
  node.textContent = text || "";
  node.classList.toggle("failed", Boolean(failed));
  node.hidden = !text;
}

function renderConnection() {
  const view = connectionView(ui);
  const dot = $("conn-dot");
  dot.className = `dot ${view.dot}`;
  $("conn-text").textContent = view.text;
}

function pill(status, stopRequested) {
  const view = statusView(status, stopRequested);
  return h("span", { class: `pill ${view.tone}`, text: view.label });
}

function facts(rows) {
  const out = [];
  for (const [label, value, cls] of rows) {
    out.push(h("dt", { text: label }), h("dd", { class: cls || null, text: value }));
  }
  return out;
}

function needsToken(err) {
  return err && err.status === 401;
}

// ------------------------------------------------------------------ views

function selectView(view, load = true) {
  ui.view = VIEWS.includes(view) ? view : "asks";
  prefs.set("personal.view", ui.view);
  for (const name of VIEWS) {
    $(`view-${name}`).hidden = name !== ui.view;
    $(`tab-${name}`).setAttribute("aria-selected", name === ui.view ? "true" : "false");
  }
  if (!load || !ui.connected) return; // the first successful poll reads the view
  if (ui.view === "models" && !ui.modelsLoaded) loadModels();
  if (ui.view === "service") loadService();
}

for (const tab of document.querySelectorAll(".p-tab")) {
  tab.addEventListener("click", () => selectView(tab.dataset.view));
}

// ------------------------------------------------------------------ records

function renderFilters() {
  const row = $("asks-filters");
  clear(row);
  const counts = filterCounts(ui.items);
  for (const [key, label] of STATUS_FILTERS) {
    const n = counts[key] || 0;
    if (key !== "all" && key !== "active" && n === 0 && ui.filter !== key) continue;
    row.appendChild(
      h(
        "button",
        {
          type: "button",
          class: `chip${ui.filter === key ? " on" : ""}`,
          "aria-pressed": ui.filter === key ? "true" : "false",
          onclick: () => {
            ui.filter = key;
            prefs.set("personal.filter", key);
            renderAsks();
          },
        },
        `${label} ${n}`,
      ),
    );
  }
}

function renderAsks() {
  renderFilters();
  const shown = filterAsks(ui.items, ui.filter);
  $("asks-count").textContent = ui.items.length ? `${shown.length} / ${ui.items.length}` : "";
  const body = $("asks-body");
  clear(body);
  const now = new Date();
  for (const item of shown) {
    const time = item.finished_at
      ? `${formatTime(item.accepted_at, now)} → ${formatTime(item.finished_at, now)}`
      : formatTime(item.accepted_at, now);
    body.appendChild(
      h(
        "tr",
        {
          class: item.id === ui.openId ? "selected" : null,
          tabindex: "0",
          dataset: { id: item.id },
          onclick: () => openDetail(item.id),
          onkeydown: (e) => {
            if (e.key === "Enter") openDetail(item.id);
          },
        },
        h("td", { class: "mono", text: item.id }),
        h("td", {}, h("span", { class: `p-who ${item.target}`, text: vendorLabel(item.target) })),
        h("td", { title: item.reason || null }, pill(item.status, ui.stopped.has(item.id))),
        h("td", { text: time }),
        h("td", { class: "model", title: modelText(item.model), text: modelText(item.model) }),
        h("td", { text: entryLabel(item.entry) }),
        h("td", { class: "num", text: String(item.denied_count || 0) }),
        h("td", { class: "num", text: String(item.answer_chars || 0) }),
      ),
    );
  }
  $("asks-empty").hidden = shown.length > 0;
  if (!shown.length && ui.items.length) $("asks-empty").textContent = "没有符合筛选条件的记录。";
}

async function seedStops(items) {
  // After a reload or a reconnect: which running requests already have a stop asked for.
  const running = items.filter((i) => i.status === "running" && !ui.stopped.has(i.id));
  const details = [];
  for (const item of running.slice(0, 10)) {
    try {
      details.push(await personalApi.ask(item.id));
    } catch {
      // shown as running; the next poll asks again
    }
  }
  ui.stopped = reconcileStops(ui.stopped, items, details);
}

async function refreshAsks({ seed = false } = {}) {
  const before = new Map(ui.items.map((i) => [i.id, i.status]));
  const listed = await personalApi.asks();
  ui.items = Array.isArray(listed?.items) ? listed.items : [];
  if (seed) await seedStops(ui.items);
  ui.stopped = reconcileStops(ui.stopped, ui.items);
  showError("asks-error", null);
  renderAsks();
  if (ui.openId) {
    const now = ui.items.find((i) => i.id === ui.openId);
    if (now && (before.get(ui.openId) !== now.status || !isFinished(now.status))) {
      await loadDetail(ui.openId, { quiet: true });
    }
  }
}

// ------------------------------------------------------------------ detail

function section(title, ...children) {
  return h("section", {}, h("h4", { text: title }), ...children);
}

function textBlock(value, missing) {
  if (value === null || value === undefined || value === "") {
    return h("pre", { class: "p-text missing", text: missing });
  }
  return h("pre", { class: "p-text", text: String(value) });
}

function renderDetail() {
  const d = ui.detail;
  const body = $("detail-body");
  clear(body);
  const cancelBtn = $("detail-cancel");
  if (!d) {
    cancelBtn.hidden = true;
    return;
  }
  const item = d.item || {};
  const summary = d.summary || {};
  const stopped = ui.stopped.has(summary.id) || Boolean(d.cancel_requested);
  const view = statusView(item.status, stopped);
  $("detail-title").textContent = `${summary.id} · ${vendorLabel(summary.target)}`;
  cancelBtn.hidden = !canCancel(item.status, stopped);
  cancelBtn.disabled = false;
  const now = new Date();

  body.appendChild(
    h(
      "div",
      { class: "p-detail-top" },
      h("span", { class: "od-title mono", text: summary.id }),
      pill(item.status, stopped),
      h("span", { class: "muted small", text: `来源：${entryLabel(summary.entry)}` }),
    ),
  );
  if (view.note) body.appendChild(h("div", { class: `p-note${item.status === "cancelled" ? " done" : ""}`, text: view.note }));

  const timeRows = [
    ["受理", formatTime(summary.accepted_at, now) || "未知"],
    ["开始", d.started_at ? formatTime(d.started_at, now) : "未开始"],
    ["结束", summary.finished_at ? formatTime(summary.finished_at, now) : "未结束"],
    ["工作目录", d.cwd || "未知", "mono"],
  ];
  if (item.path) timeRows.push(["结果位置", item.path, "mono"]);
  if (item.effort) timeRows.push(["思考强度", item.effort]);
  body.appendChild(h("dl", { class: "p-facts" }, facts(timeRows)));

  body.appendChild(section("型号", h("dl", { class: "p-facts" }, facts(modelRows(item.model).map(([k, v]) => [k, v, "mono"])))));
  body.appendChild(section("请求原文", textBlock(d.prompt, "无法读取请求原文")));
  const answerMissing = isFinished(item.status) ? "没有回答" : "尚未结束，结束后显示回答";
  body.appendChild(section(`回答（${summary.answer_chars || 0} 字）`, textBlock(item.answer, answerMissing)));

  const denied = Array.isArray(item.denied_actions) ? item.denied_actions : [];
  body.appendChild(
    section(
      `被拒绝的动作（${denied.length}）`,
      denied.length
        ? h(
            "ul",
            { class: "p-denied" },
            denied.map((a) => h("li", {}, h("span", { class: "mono", text: a.action }), a.reason ? ` — ${a.reason}` : "")),
          )
        : h("div", { class: "muted small", text: "没有观测到被拒绝的动作" }),
    ),
  );
  if (item.reason || item.hint) {
    const rows = [];
    if (item.reason) rows.push(["原因", item.reason]);
    if (item.hint) rows.push(["建议", item.hint]);
    body.appendChild(section("说明", h("dl", { class: "p-facts" }, facts(rows))));
  }
}

async function loadDetail(askId, { quiet = false } = {}) {
  try {
    const d = await personalApi.ask(askId);
    if (ui.openId !== askId) return;
    ui.detail = d;
    ui.stopped = reconcileStops(ui.stopped, ui.items, [d]);
    showError("detail-error", null);
    renderDetail();
    renderAsks();
  } catch (err) {
    if (!quiet) showError("detail-error", err);
    if (needsToken(err)) askForToken();
  }
}

function openDetail(askId) {
  ui.openId = askId;
  ui.detail = null;
  $("detail").hidden = false;
  $("detail-scrim").hidden = false;
  $("detail-title").textContent = `${askId} · 读取中`;
  renderDetail();
  renderAsks();
  loadDetail(askId);
}

function closeDetail() {
  ui.openId = null;
  ui.detail = null;
  $("detail").hidden = true;
  $("detail-scrim").hidden = true;
  showError("detail-error", null);
  renderAsks();
}

$("detail-close").addEventListener("click", closeDetail);
$("detail-scrim").addEventListener("click", closeDetail);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && ui.openId) closeDetail();
});

$("detail-cancel").addEventListener("click", async () => {
  const askId = ui.openId;
  if (!askId) return;
  if (!window.confirm(`停止 ${askId}？已写入的文件不会被删除。`)) return;
  $("detail-cancel").disabled = true;
  try {
    const result = await personalApi.cancel(askId);
    const status = result?.item?.status;
    if (status === "running" && !result.cancelled) ui.stopped.add(askId);
    await refreshAsks();
    await loadDetail(askId);
  } catch (err) {
    showError("detail-error", err);
    $("detail-cancel").disabled = false;
  }
});

// ------------------------------------------------------------------ models and quota

function renderModels(view) {
  const body = $("models-body");
  clear(body);
  const pools = new Map((view?.pools || []).map((p) => [p.id, p]));
  const now = new Date();
  for (const vendor of view?.vendors || []) {
    const pool = poolView(pools.get(vendor.pool), now);
    const card = h("article", { class: "p-vendor" });
    card.appendChild(
      h(
        "div",
        { class: "p-vendor-head" },
        h("h3", { class: `p-who ${vendor.vendor}`, text: vendorLabel(vendor.vendor) }),
        h(
          "span",
          { class: "default" },
          `默认型号：${vendor.default_model || "未设置（用厂商默认）"}`,
          vendor.default_set_at ? `，设于 ${formatTime(vendor.default_set_at, now)}` : "",
        ),
        h("span", { class: "spacer" }),
        vendor.default_model
          ? h("button", { type: "button", class: "btn ghost sm", onclick: () => resetDefault(vendor.vendor), text: "重置默认" })
          : null,
      ),
    );
    if (vendor.default_problem) card.appendChild(h("div", { class: "p-note", text: vendor.default_problem }));
    const windows = pool.windows.map((w) =>
      h(
        "span",
        { class: "p-window" },
        `${w.name}`,
        h("span", { class: `p-bar ${w.level}`, role: "img", "aria-label": w.text }, h("span", { style: `width: ${w.remaining}%` })),
        `${w.text} · ${w.resets}`,
      ),
    );
    card.appendChild(
      h(
        "div",
        { class: "p-pool" },
        h(
          "div",
          { class: "p-pool-line" },
          h("span", {}, `额度池 ${pools.get(vendor.pool)?.id || vendor.pool}：`, h("strong", { text: pool.label })),
          pool.paused ? h("span", { text: pool.paused }) : null,
          windows.length ? windows : h("span", { class: "muted", text: "没有剩余额度数据" }),
        ),
        h("div", { class: "muted" }, `来源：${pool.source || "未知"} · ${pool.sampled}`),
      ),
    );
    const list = h("ul", { class: "p-models" });
    for (const model of vendor.models || []) {
      list.appendChild(
        h(
          "li",
          { class: "p-model" },
          h("span", { class: "key", text: model.key }),
          model.id && model.id !== model.key ? h("span", { class: "id", text: model.id }) : null,
          model.is_default ? h("span", { class: "p-mark default", text: "默认" }) : null,
          model.cautious ? h("span", { class: "p-mark cautious", text: "谨慎" }) : null,
          h("span", { class: "traits", text: model.traits || "特点未知" }),
          model.is_default
            ? null
            : h("button", { type: "button", class: "btn ghost sm", onclick: () => setDefault(vendor.vendor, model), text: "设为默认" }),
        ),
      );
    }
    card.appendChild(list);
    const listNote = vendor.list_error
      ? `型号列表：${vendor.list_error}`
      : `型号列表来自${vendor.list_source === "cli" ? "厂商 CLI" : "配置"}`;
    card.appendChild(h("div", { class: "muted small", text: listNote }));
    body.appendChild(card);
  }
  const generated = view?.generated_at ? formatTime(view.generated_at, now) : "";
  if (generated) body.appendChild(h("div", { class: "muted small", text: `目录生成于 ${generated}` }));
}

async function loadModels() {
  try {
    const view = await personalApi.models();
    ui.modelsLoaded = true;
    showError("models-error", null);
    renderModels(view);
  } catch (err) {
    showError("models-error", err);
    if (needsToken(err)) askForToken();
  }
}

async function setDefault(vendor, model) {
  const request = defaultRequest(vendor, model);
  if (request.confirm && !window.confirm(request.confirm)) return;
  try {
    await personalApi.setDefault(vendor, request.body);
    await loadModels();
  } catch (err) {
    showError("models-error", err);
  }
}

async function resetDefault(vendor) {
  if (!window.confirm(`清除 ${vendorLabel(vendor)} 的默认型号？之后用厂商自己的默认型号，其他厂商不变。`)) return;
  try {
    await personalApi.resetDefault(vendor);
    await loadModels();
  } catch (err) {
    showError("models-error", err);
  }
}

$("models-reload").addEventListener("click", loadModels);

// ------------------------------------------------------------------ service

function renderService() {
  const s = ui.service;
  const body = $("service-body");
  clear(body);
  const running = $("service-running");
  clear(running);
  if (!s) return;
  const autostart =
    s.autostart === true ? "已安装" : s.autostart === false ? "未安装（orchestra setup --apply --autostart）" : "无法读取";
  for (const node of facts([
    ["版本", s.version],
    ["运行时间", formatDuration(s.uptime_seconds)],
    ["进程", String(s.pid)],
    ["状态目录", s.state_dir, "mono"],
    ["登录自启", autostart],
    ["自启位置", s.autostart_location, "mono"],
  ])) {
    body.appendChild(node);
  }
  const list = Array.isArray(s.running) ? s.running : [];
  if (!list.length) running.appendChild(h("li", { class: "muted", text: "没有运行中的项" }));
  for (const r of list) {
    running.appendChild(
      h(
        "li",
        {},
        h("span", { class: "mono", text: r.id }),
        h("span", { class: `p-who ${r.target}`, text: vendorLabel(r.target) }),
        pill(r.status, ui.stopped.has(r.id)),
      ),
    );
  }
}

async function loadService() {
  try {
    ui.service = await personalApi.service();
    showError("service-error", null);
    renderService();
  } catch (err) {
    if (ui.connected) showError("service-error", err);
  }
}

$("service-stop").addEventListener("click", async () => {
  const button = $("service-stop");
  button.disabled = true;
  try {
    const status = await personalApi.service();
    const shown = status.running || [];
    if (!window.confirm(stopQuestion(shown))) return;
    // Never stops a request the user was not shown: the service lists what runs now.
    let result = await personalApi.stop(false);
    if (!result.stopping) {
      // Something started since the list was shown: name what runs now and ask again.
      if (sameRunning(result.running, shown) || window.confirm(stopQuestion(result.running))) {
        result = await personalApi.stop(true);
      }
    }
    if (result.stopping) {
      ui.stopping = true;
      renderConnection();
      banner("个人服务正在停止。重新启动：orchestra service start（或 orchestra serve --personal）");
    }
  } catch (err) {
    showError("service-error", err);
  } finally {
    button.disabled = false;
  }
});

// ------------------------------------------------------------------ polling and reconnect

function schedule() {
  if (ui.timer !== null) clearTimeout(ui.timer);
  ui.timer = setTimeout(poll, nextPollDelay(ui.failures));
}

async function poll() {
  ui.timer = null;
  const wasDown = !ui.connected;
  try {
    await refreshAsks({ seed: wasDown });
    ui.polls += 1;
    if (wasDown) {
      ui.connected = true;
      ui.failures = 0;
      ui.stopping = false;
      banner("");
      // Reconnected (or the service restarted): read everything again.
      ui.modelsLoaded = false;
      if (ui.view === "models") await loadModels();
      if (ui.openId) await loadDetail(ui.openId, { quiet: true });
    }
    if (ui.view === "service" && (wasDown || ui.polls % SERVICE_EVERY === 0)) await loadService();
    if (ui.view === "models" && !ui.modelsLoaded) await loadModels();
  } catch (err) {
    if (needsToken(err)) {
      askForToken();
      return;
    }
    ui.connected = false;
    ui.failures += 1;
    if (!ui.stopping || ui.failures > 1) {
      banner(
        `连接不到个人服务：${describeError(err)}。它重启后这里会自动恢复；需要启动时运行 orchestra service start。`,
        !ui.stopping,
      );
    }
  }
  renderConnection();
  schedule();
}

document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && ui.timer !== null) {
    clearTimeout(ui.timer);
    ui.timer = null;
    poll();
  }
});

// ------------------------------------------------------------------ token and start

function askForToken() {
  forgetToken();
  if (ui.timer !== null) clearTimeout(ui.timer);
  ui.timer = null;
  ui.connected = false;
  renderConnection();
  $("token-form").hidden = false;
  $("token-input").focus();
}

$("token-form").addEventListener("submit", (e) => {
  e.preventDefault();
  const value = $("token-input").value.trim();
  if (!value) {
    $("token-error").textContent = "请粘贴令牌";
    return;
  }
  setToken(value);
  $("token-input").value = "";
  $("token-error").textContent = "";
  $("token-form").hidden = true;
  poll();
});

// The way into Console V2 (T-136). Set here rather than in the HTML: its page is a build
// product, and without it the service answers that address with the reason and the build command.
const V2_PAGE = "v2/app.html";

async function start() {
  $("p-v2-link").href = V2_PAGE;
  selectView(ui.view, false);
  renderConnection();
  const token = await findToken();
  if (!token) {
    askForToken();
    return;
  }
  poll();
}

start();
