// Side panels: work orders (CON-04), quota bars (CON-05) and the top bar's mission picker.

import { api } from "./api.js";
import { setRich } from "./render_bridge.js";
import { h, clear, clock, percent, resetText, describeError, selectionActive, icon } from "./util.js";
import { VENDOR_NAMES } from "./usage_model.js";
import { FILTERS, cautiousLine, classOf, countByClass, filterOrders, isFaded, modelLine, oldDecisionTag, orderTags, reasonLine, sortOrders } from "./orders_model.js";

// ---------------------------------------------------------------- status vocabulary

const RUNNING = new Set(["dispatched", "accepted", "running", "verifying"]);
const WAITING = new Set([
  "submitted", "queued", "waiting_deps", "ready", "paused_quota", "interrupted", "reported", "blocked",
]);
const STATUS_LABELS = {
  submitted: "已提交", rejected: "被拒", queued: "排队", waiting_deps: "等依赖", ready: "就绪",
  dispatched: "已派出", accepted: "已接单", running: "执行中", paused_quota: "额度暂停",
  interrupted: "被中断", reported: "已交付", blocked: "等回答", verifying: "检查中",
  verified: "已通过", failed: "失败", cancelled: "已取消",
};

/** `{cls, label}` of a task's status pill; merged and conflict show for verified tasks. */
export function statusPill(task) {
  const status = String(task.status);
  if (task.integration === "merged") return { cls: "done", label: "已合并" };
  if (task.integration === "conflict") return { cls: "failed", label: "合并冲突" };
  let cls = "idle";
  if (RUNNING.has(status)) cls = "running";
  else if (WAITING.has(status)) cls = "waiting";
  else if (status === "verified") cls = "done";
  else if (status === "failed" || status === "rejected") cls = "failed";
  return { cls, label: STATUS_LABELS[status] || status };
}

// ---------------------------------------------------------------- work orders

function section(title, ...content) {
  return h("div", { class: "detail-section" }, h("div", { class: "detail-title", text: title }), content);
}

/**
 * Split a unified diff into files: `[{ path, added, removed, lines: [{ cls, text }] }]`, where
 * `cls` is "add", "del", "hunk", "meta" or "" (context). Text before the first file header goes
 * into a file without a path.
 */
export function parseDiff(patch) {
  const files = [];
  let file = null;
  for (const line of String(patch || "").split("\n")) {
    if (line.startsWith("diff --git ")) {
      const m = / b\/(.+)$/.exec(line);
      file = { path: m ? m[1] : line.slice(11), added: 0, removed: 0, lines: [] };
      files.push(file);
      continue;
    }
    if (!file) {
      file = { path: "", added: 0, removed: 0, lines: [] };
      files.push(file);
    }
    let cls = "";
    if (line.startsWith("+++") || line.startsWith("---") || /^(index|new file|deleted file|similarity|rename|old mode|new mode) /.test(line)) cls = "meta";
    else if (line.startsWith("@@")) cls = "hunk";
    else if (line.startsWith("+")) {
      cls = "add";
      file.added += 1;
    } else if (line.startsWith("-")) {
      cls = "del";
      file.removed += 1;
    }
    if (cls === "meta") continue; // the file header already says it
    file.lines.push({ cls, text: line });
  }
  for (const f of files) while (f.lines.length && f.lines[f.lines.length - 1].text === "") f.lines.pop();
  return files.filter((f) => f.path || f.lines.length);
}

function renderDiff(patch) {
  const files = parseDiff(patch);
  if (!files.length) return h("div", { class: "small muted", text: "（没有改动）" });
  return files.map((f) =>
    h(
      "div",
      { class: "diff-file" },
      h(
        "div",
        { class: "diff-file-head" },
        h("span", { class: "path", text: f.path || "改动", title: f.path }),
        h("span", { class: "add", text: `+${f.added}` }),
        h("span", { class: "del", text: `−${f.removed}` }),
      ),
      h("pre", { class: "diff-code" }, f.lines.map((l) => h("span", { class: l.cls, text: l.text || " " }))),
    ),
  );
}

function renderDetail(task, detail, ui) {
  const box = h("div", { class: "task-detail" });
  if (!detail) {
    box.appendChild(h("div", { class: "muted", text: "读取中…" }));
    return box;
  }
  if (detail.error) {
    box.appendChild(h("div", { class: "error-line", text: `读取详情失败：${detail.error}` }));
    return box;
  }
  const spec = detail.spec || {};
  const facts = [spec.kind, spec.size ? `规模 ${spec.size}` : null];
  const ref = spec.from_decision;
  if (ref && ref.id) facts.push(`来源决策 ${ref.id} v${ref.version}`);
  if (spec.inputs?.upstream?.length) facts.push(`依赖 ${spec.inputs.upstream.join("、")}`);
  box.appendChild(h("div", { class: "facts", text: facts.filter(Boolean).join(" · ") }));
  if (detail.questions?.length) {
    box.appendChild(section("等你回答", detail.questions.map((q) => h("div", { class: "question-box", text: q }))));
  }
  if (spec.objective) {
    const objective = h("div", { class: "md" });
    setRich(objective, spec.objective, api.fileBlob);
    box.appendChild(section("规格摘要", objective));
  }
  const results = detail.checks?.results || [];
  if (results.length) {
    box.appendChild(
      section(
        "检查结果",
        results.map((r) => [
          h(
            "div",
            { class: `check-row ${r.passed ? "pass" : "fail"}` },
            icon(r.passed ? "check" : "x"),
            h("span", { class: "mono", text: r.name }),
            h("span", { class: `pill ${r.passed ? "done" : "failed"}`, text: r.passed ? "通过" : "失败" }),
            h("span", {
              class: "exit",
              text: r.timed_out ? "超时" : r.exit_code !== null && r.exit_code !== undefined ? `退出码 ${r.exit_code}` : "",
            }),
          ),
          !r.passed && r.output_tail ? h("pre", { class: "output", text: r.output_tail }) : null,
        ]),
      ),
    );
  }
  if (detail.report) {
    const summary = h("div", { class: "md" });
    setRich(summary, detail.report.summary || "", api.fileBlob);
    const files = detail.report.files_changed || [];
    box.appendChild(
      section(
        `报告摘要（自检${detail.report.self_check?.passed ? "通过" : "未通过"} · 信心 ${detail.report.confidence}）`,
        summary,
        files.length ? h("div", { class: "file-list", title: `改动：${files.join("、")}` }, files.map((f) => h("span", { class: "tag", text: f }))) : null,
      ),
    );
  }
  const notes = [];
  if (detail.delivery?.unreported?.length) notes.push(`报告未提及：${detail.delivery.unreported.join("、")}`);
  if (detail.conflict_files?.length) notes.push(`冲突文件：${detail.conflict_files.join("、")}`);
  if (detail.integration_note) notes.push(detail.integration_note);
  if (detail.merge_commit) notes.push(`合并提交 ${String(detail.merge_commit).slice(0, 10)}`);
  if (notes.length) box.appendChild(section("交付", notes.map((n) => h("div", { class: "small", text: n }))));

  const diff = ui.diffs[task.id];
  box.appendChild(
    h(
      "div",
      { class: "diff-toggle" },
      h("button", {
        type: "button",
        class: "btn sm",
        text: diff ? "收起 diff" : "查看 diff",
        onclick: () => ui.toggleDiff(task.id),
      }),
    ),
  );
  if (diff) {
    if (diff.error) box.appendChild(h("div", { class: "error-line", text: `读取 diff 失败：${diff.error}` }));
    else if (diff.loading) box.appendChild(h("div", { class: "small muted", text: "读取中…" }));
    else box.appendChild(h("div", { class: "diff" }, renderDiff(diff.patch)));
  }
  return box;
}

/**
 * Fill the order drawer for `task` (null: the order is gone; the caller closes the drawer).
 * The head repeats the card (id, status, title, model, latest reason); the rest is the detail.
 */
export function renderOrderDrawer(body, title, task, detail, ui) {
  clear(body);
  if (!task) return;
  const pill = statusPill(task);
  const reason = reasonLine(task);
  title.textContent = `工单 ${task.id}${task.mission ? ` · ${task.mission}` : ""}`;
  body.appendChild(
    h(
      "div",
      { class: "od-top" },
      h("div", { class: "od-ids" }, h("span", { class: "mono", text: task.id }), h("span", { class: `pill ${pill.cls}`, text: pill.label }), task.branch ? h("span", { class: "mono", text: task.branch }) : null),
      h("div", { class: "od-title", text: task.title }),
      h("div", { class: "od-model", text: modelLine(task, detail) }),
      cautiousLine(task, detail) ? h("div", { class: "od-cautious", text: cautiousLine(task, detail) }) : null,
      reason ? h("div", { class: `od-reason${classOf(task) === "attention" ? " attention" : ""}`, text: reason }) : null,
    ),
  );
  body.appendChild(renderDetail(task, detail, ui));
}

/** The filter chips with their counts. */
export function renderOrderFilters(box, counts, current, onPick) {
  clear(box);
  for (const f of FILTERS) {
    box.appendChild(
      h("button", {
        type: "button",
        class: `chip${f.key === current ? " on" : ""}`,
        "aria-pressed": f.key === current ? "true" : "false",
        text: `${f.label} ${counts[f.key] || 0}`,
        onclick: () => onPick(f.key),
      }),
    );
  }
}

/**
 * Render the work-order panel. `orders` are the work orders of the selected task (all of them
 * when none is selected), `ui`: `{drawer, reasons:Set, diffs, filter, dir, toggle(id),
 * toggleDiff(id), toggleReason(id)}`; a click opens the order in the drawer (`toggle`);
 * `state.details` caches TaskDetail documents by task id.
 * Every card has the same three lines: id, title, status; the model; the latest reason.
 */
export function renderTasks(body, summary, state, ui, orders) {
  const all = orders || [];
  const counts = countByClass(all);
  summary.textContent = all.length ? `${all.length} 个` : "";
  clear(body);
  const shown = sortOrders(filterOrders(all, ui.filter), ui.dir);
  if (!shown.length) {
    body.appendChild(h("div", { class: "empty muted", text: all.length ? "这个筛选下没有工单" : "还没有工单" }));
    return counts;
  }
  for (const task of shown) {
    const pill = statusPill(task);
    const open = ui.drawer === task.id;
    const detail = state.details[task.id];
    const reason = reasonLine(task);
    const reasonOpen = ui.reasons.has(task.id);
    const oldTag = oldDecisionTag(task, detail);
    const tags = orderTags(task, state.mission).map((t) => h("span", { class: "tag", text: t }));
    const line3 = h(
      "div",
      { class: "line3" },
      tags,
      reason
        ? h("span", {
            class: `reason${reasonOpen ? " open" : ""}`,
            text: reason,
            title: "点击展开或收起",
            onclick: (event) => {
              event.stopPropagation();
              ui.toggleReason(task.id);
            },
          })
        : null,
    );
    const card = h(
      "div",
      {
        class: `order-card${isFaded(task) ? " faded" : ""} ${classOf(task)}${open ? " open" : ""}`,
        role: "button",
        tabindex: "0",
        "aria-haspopup": "dialog",
        "aria-current": open ? "true" : "false",
        title: "打开工单详情",
        onclick: () => {
          if (!selectionActive()) ui.toggle(task.id);
        },
        onkeydown: (event) => {
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            ui.toggle(task.id);
          }
        },
      },
      h(
        "div",
        { class: "line1" },
        h("span", { class: "mono id", text: task.id }),
        h("span", { class: `pill ${pill.cls}`, text: pill.label }),
        oldTag ? h("span", { class: "tag old-decision", text: oldTag.label, title: oldTag.title }) : null,
        h("span", { class: "title", text: task.title, title: task.title }),
      ),
      h("div", { class: "line2" }, h("span", { class: "model", text: modelLine(task, detail), title: modelLine(task, detail) })),
      line3,
    );
    body.appendChild(h("div", { class: "task-wrap" }, card));
  }
  return counts;
}

// ---------------------------------------------------------------- quota

const POOL_NAMES = VENDOR_NAMES;
const WINDOW_NAMES = { five_hour: "5 小时", weekly: "本周" };

export function barClass(pct) {
  if (pct >= 90) return "high";
  if (pct >= 70) return "warn";
  return "";
}

/** Render the quota panel. A pool never read since the kernel started shows estimates. */
export function renderQuota(body, summary, quota, now = new Date()) {
  clear(body);
  const vendors = quota?.vendors || [];
  const reads = vendors.map((v) => v.read_at).filter(Boolean).sort();
  summary.textContent = reads.length ? `读于 ${clock(reads[reads.length - 1])}` : "";
  if (!vendors.length) {
    body.appendChild(h("div", { class: "empty muted", text: "还没有额度数据" }));
    return;
  }
  for (const vendor of vendors) {
    const estimated = !vendor.read_at;
    const bars = h("div", { class: "quota-bars" });
    if (!vendor.windows?.length) bars.appendChild(h("div", { class: "small muted", text: "暂无数据" }));
    for (const w of vendor.windows || []) {
      const pct = percent(w.used_percent);
      const label = `${WINDOW_NAMES[w.name] || w.name} ${estimated ? "≈" : ""}${Math.round(pct)}%${estimated ? "（估算）" : ""}`;
      bars.appendChild(
        h(
          "div",
          { class: "bar-label" },
          h("span", { class: estimated ? "estimate" : "", text: label }),
          h("span", { text: resetText(w.resets_at, now) }),
        ),
      );
      bars.appendChild(
        h("div", { class: `bar ${barClass(pct)}`.trim() }, h("span", { style: `width:${pct}%` })),
      );
    }
    if (vendor.paused_until) {
      bars.appendChild(h("div", { class: "small muted", text: `已暂停，${resetText(vendor.paused_until, now).replace(" 重置", "")} 恢复` }));
    } else if (vendor.deferring) {
      bars.appendChild(h("div", { class: "small muted", text: "额度吃紧，暂缓派新单" }));
    }
    body.appendChild(
      h("div", { class: "quota-row" }, h("span", { class: "pool", text: POOL_NAMES[vendor.vendor] || vendor.vendor }), bars),
    );
  }
}

// ---------------------------------------------------------------- top bar

const MODE_LABELS = { explore: "探索模式", collab: "协作模式", night: "夜间模式" };

/** The mode pill of the selected task (or, with none selected, the only active one). */
export function renderTopbar(pill, state) {
  const missions = state.status?.missions || [];
  const active = state.status?.active_missions || [];
  const id = state.mission || (active.length === 1 ? active[0] : null);
  const current = missions.find((m) => m.id === id);
  pill.textContent = current ? `${current.id} ${MODE_LABELS[current.mode] || current.mode}` : "";
  pill.hidden = !current;
}

/** The error text shown beside a panel when its data could not be read. */
export function panelError(err) {
  return `读取失败：${describeError(err)}`;
}
