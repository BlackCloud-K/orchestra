// Approval cards (CON-07): pending approvals from /status, shown in the tray above the composer.
// Each approval is one compact row (kind, title, one meta line) with 批准 / 拒绝 right there;
// a click on the row opens the full text (T-073). The click is the user's consent; the optional
// note is recorded verbatim.

import { api } from "./api.js";
import { setRich } from "./render_bridge.js";
import { h, clear, describeError, icon } from "./util.js";
import { planCard, selectedDrafts } from "./unattended_model.js";

const KIND_LABELS = {
  metric_change: "修改指标",
  primary_metric_change: "修改主指标",
  delete_data: "删除数据",
  merge_main: "合并到主线",
  external_op: "外部操作",
  task_over_quota: "工单超额度",
  over_budget: "超出预算",
  night_plan: "夜间计划",
  requirements_review: "工程需求规格",
  mission_proposal: "任务提议",
  mission_lifecycle: "任务状态变更",
  seat_transfer: "指挥权转移",
  repo_init: "初始化仓库",
  tool_permission: "工具权限",
  other: "其他",
};

/** `"night" | "requirements" | "mission_proposal" | "seat" | "repo_init" | "tool" | "decision"`: which card layout an approval gets. */
export function cardKind(approval) {
  if (approval.kind === "night_plan") return "night";
  if (approval.kind === "requirements_review") return "requirements";
  if (approval.kind === "mission_proposal") return "mission_proposal";
  if (approval.kind === "repo_init") return "repo_init";
  if (approval.kind === "tool_permission" && approval.tool_permission) return "tool";
  if (approval.kind === "seat_transfer" || (approval.kind === "other" && /transfer|指挥权|seat/i.test(approval.question || ""))) {
    return "seat";
  }
  return "decision";
}

const TITLES = {
  night: "夜间计划",
  requirements: "工程需求规格",
  mission_proposal: "任务提议",
  seat: "指挥权转移",
  repo_init: "初始化仓库",
  tool: "工具权限",
  decision: "L3 决策",
};

const ICONS = {
  night: "moon",
  requirements: "doc",
  mission_proposal: "flag",
  seat: "swap",
  repo_init: "repo",
  tool: "shield",
  decision: "shield",
};

/** The first non-empty line of a text without Markdown marks, at most `max` characters. */
export function plainLine(text, max = 60) {
  const line = String(text || "").split("\n").find((l) => l.trim()) || "";
  const plain = line
    .replace(/^\s*(#+|>|[-*]|\d+\.)\s+/, "")
    .replace(/\*\*|__|`/g, "")
    .trim();
  return plain.length > max ? `${plain.slice(0, max)}…` : plain;
}

function firstLine(text) {
  return plainLine(text, 60);
}

/** Text put in the composer when the user chooses "问一句" on a card. */
export function askText(approval) {
  return `关于审批 ${approval.id}（${firstLine(approval.question)}）：`;
}

/**
 * What the compact row shows: `{ layout, kind, title, meta }`. The kind is the red line for an
 * L3 decision and the card type otherwise; the title is one plain line; the meta line names the
 * work order, the mission and the approval id.
 */
export function approvalHead(approval, unattended = null) {
  const layout = cardKind(approval);
  const kind = layout === "decision" ? KIND_LABELS[approval.kind] || approval.kind : TITLES[layout];
  let title = firstLine(approval.question);
  const meta = [];
  if (layout === "night") {
    const plan = planCard(approval, unattended);
    title = plan
      ? `${plan.drafts.length || plan.tickets.length} 个工单 · 预算 ${plan.budget} · 结束 ${plan.endsAt}`
      : firstLine(approval.question);
  } else if (layout === "mission_proposal" && approval.proposed_mission) {
    title = approval.proposed_mission.title;
  } else if (layout === "seat" && approval.seat_transfer) {
    const st = approval.seat_transfer;
    title = `${st.from_thread_title} → ${st.to_thread_title}`;
    meta.push(`任务 ${st.mission}`);
  } else if (layout === "repo_init" && approval.repo_init) {
    title = approval.repo_init.will_init ? "执行 git init 并创建首次提交" : "创建首次 Git 提交";
  } else if (layout === "tool") {
    const tp = approval.tool_permission;
    title = `${tp.tool}: ${plainLine(tp.summary, 80)}`;
    meta.push(brainName(tp.brain));
    meta.push(approval.deferred ? "已记下 · 大脑已继续做别的" : "等你确认 · 大脑这一轮挂起");
  }
  if (approval.task) meta.push(`工单 ${approval.task}`);
  if (approval.mission && layout !== "seat") meta.push(approval.mission);
  meta.push(approval.id);
  return { layout, kind, title, meta: meta.join(" · ") };
}

/** The name the chat shows for a brain's harness. */
export function brainName(vendor) {
  return vendor === "claude" ? "Claude" : vendor === "agy" ? "Gemini" : vendor === "codex" ? "Codex" : String(vendor);
}

/** The labels of the two buttons: a question that was put off is "执行" / "不用了" (T-079). */
export function decisionLabels(approval, layout) {
  if (layout === "night") return { approve: "批准计划", reject: "拒绝计划" };
  if (layout === "mission_proposal") return { approve: "批准并激活", reject: "拒绝" };
  if (layout === "tool") {
    return approval.deferred ? { approve: "执行", reject: "不用了" } : { approve: "允许", reject: "拒绝" };
  }
  return { approve: "批准", reject: "拒绝" };
}

function toolBody(approval) {
  const tp = approval.tool_permission;
  const state = approval.deferred
    ? approval.deferred === "away"
      ? "你不在时被拦下，大脑已继续做别的；点“执行”会通知它可以去做"
      : "你没有及时回应，大脑已继续做别的；点“执行”会通知它可以去做"
    : "大脑这一轮在等你确认";
  return h(
    "div",
    { class: "proposal-spec" },
    facts([
      ["大脑", brainName(tp.brain)],
      ["工具", tp.tool],
      ["内容", h("code", { class: "mono", text: tp.summary })],
      ["为什么问你", tp.reason || null],
      ["所在对话", tp.thread],
      ["状态", state],
    ]),
  );
}

function ensureTicks(plan, ticks) {
  if (plan && !ticks.initialised) {
    for (const d of plan.drafts) ticks.set.add(d.index);
    ticks.initialised = true;
  }
}

/**
 * The night plan card: a tick box and a title per work order, the budget and the end time, one
 * line each (T-060). The commander explained the plan in the conversation, so no long text here.
 * `ticks` (kept in `ui.ticks`) is the set of draft positions left ticked; all start ticked.
 */
function nightBody(approval, view, ticks) {
  const plan = planCard(approval, view);
  if (!plan) return h("div", { class: "small muted", dataset: { slot: "plan" }, text: "计划详情读取中…" });
  ensureTicks(plan, ticks);
  const rows = plan.drafts.map((d) =>
    h(
      "li",
      {},
      h(
        "label",
        { class: "plan-draft" },
        h("input", {
          type: "checkbox",
          "aria-label": `执行 ${d.title}`,
          checked: ticks.set.has(d.index),
          onchange: (event) => {
            if (event.target.checked) ticks.set.add(d.index);
            else ticks.set.delete(d.index);
          },
        }),
        h("span", { text: d.title }),
        d.vendor ? h("span", { class: "vendor", text: d.vendor }) : null,
      ),
    ),
  );
  const orders = plan.drafts.length
    ? h("ul", { class: "plan-tickets" }, ...rows)
    : h("ul", { class: "plan-tickets" }, ...plan.tickets.map((t) => h("li", { class: "plan-draft", text: t })));
  return h(
    "div",
    { class: "plan-spec", dataset: { slot: "plan" } },
    orders,
    h("div", { class: "plan-facts" }, h("span", { text: `预算：${plan.budget}` }), h("span", { text: `结束时间：${plan.endsAt}` })),
  );
}

function facts(rows) {
  const list = h("dl", { class: "appr-facts" });
  for (const [label, value] of rows) {
    if (value === null || value === undefined) continue;
    list.append(h("dt", { text: label }), h("dd", {}, value));
  }
  return list;
}

function proposalBody(approval) {
  const spec = approval.proposed_mission;
  const criteria = (spec.success_criteria || []).map((c) => h("li", { text: c }));
  const budgetText = `Claude ${spec.budget.claude_weekly_pct}% · Codex ${spec.budget.codex_weekly_pct}% · agy ${spec.budget.agy_weekly_pct}%`;
  const commanderText =
    approval.proposer_commands === true
      ? "建好后由提议者担任"
      : approval.proposer_commands === false
        ? "无（建好后在新对话里接手）"
        : "建好后由提议者担任（如果它没有在指挥其他任务）";
  return h(
    "div",
    { class: "proposal-spec" },
    facts([
      ["标题", spec.title],
      ["目标", spec.goal],
      ["模式", spec.mode],
      ["总指挥", commanderText],
      ["预算（周额度）", budgetText],
      ["成功标准", criteria.length ? h("ul", {}, ...criteria) : null],
    ]),
    ...(approval.budget_warnings || []).map((w) => h("div", { class: "warning", text: `预算警告：${w}` })),
  );
}

function repoInitBody(repoInit) {
  const fileItems = (repoInit.files || []).map((f) => h("li", { class: "mono", text: f }));
  const moreCount = Math.max(0, (repoInit.total_files || 0) - fileItems.length);
  const files = repoInit.total_files
    ? h(
        "div",
        {},
        h("span", { text: `共 ${repoInit.total_files} 个` }),
        h("ul", {}, ...fileItems),
        moreCount > 0 ? h("div", { class: "muted", text: `… 另有 ${moreCount} 个文件` }) : null,
      )
    : h("span", { class: "muted", text: "无工作区文件（将创建空初始提交）" });
  return h(
    "div",
    { class: "proposal-spec" },
    facts([
      ["操作", repoInit.will_init ? "执行 git init 并创建首次提交" : "创建首次 Git 提交（仓库已存在）"],
      ["提交说明", repoInit.commit_message],
      ["待提交文件", files],
    ]),
    ...(repoInit.warnings || []).map((w) => h("div", { class: "warning", text: w })),
  );
}

/** The full text of an approval, shown when its row is opened. */
function renderDetail(approval, layout, ui, ctx, ticks) {
  const detail = ctx.details[approval.id];
  const box = h("div", { class: "appr-detail" });
  if (layout === "night") box.appendChild(nightBody(approval, ctx.unattended, ticks));
  else if (layout === "mission_proposal" && approval.proposed_mission) box.appendChild(proposalBody(approval));
  else if (layout === "repo_init" && approval.repo_init) box.appendChild(repoInitBody(approval.repo_init));
  else if (layout === "tool") box.appendChild(toolBody(approval));
  else {
    const question = h("div", { class: "md" });
    setRich(question, approval.question, api.fileBlob);
    box.appendChild(question);
  }
  if (layout === "requirements") {
    if (detail?.requirements_sha256) {
      box.appendChild(h("div", { class: "small muted", text: `版本 ${String(detail.requirements_sha256).slice(0, 10)}` }));
    }
    if (detail?.requirements_text) {
      box.appendChild(
        h(
          "details",
          { class: "requirements-text" },
          h("summary", { text: "查看需求文档全文" }),
          h("pre", { text: detail.requirements_text }),
        ),
      );
    }
  }
  const note = h("textarea", {
    rows: "1",
    placeholder: "附一句话（可选，会原样记录）",
    "aria-label": "附一句话",
    oninput: () => {
      ui.notes[approval.id] = note.value;
    },
  });
  note.value = ui.notes[approval.id] || "";
  box.appendChild(
    h(
      "div",
      { class: "appr-foot" },
      note,
      h("button", { type: "button", class: "btn ghost sm", text: "问一句", onclick: () => ctx.ask(approval) }),
    ),
  );
  return box;
}

function renderCard(approval, phase, ui, ctx) {
  const head = approvalHead(approval, ctx.unattended);
  const { layout } = head;
  const open = ui.open.has(approval.id);
  const ticks = (ui.ticks[approval.id] ||= { set: new Set(), initialised: false });
  const busy = phase.state !== "idle";
  const done = phase.state === "submitted";

  const approve = () => {
    const plan = layout === "night" ? planCard(approval, ctx.unattended) : null;
    ensureTicks(plan, ticks); // a quick approval of a plan takes every order, as the card starts
    const picked = plan && plan.drafts.length ? selectedDrafts(plan, ticks.set) : null;
    if (picked && !picked.length) {
      ui.phases[approval.id] = { state: "idle", error: "至少勾选一个工单，或者拒绝计划" };
      ctx.rerender();
      return;
    }
    const mode = layout === "mission_proposal" ? "activate" : null;
    ctx.resolve(approval, true, ui.notes[approval.id] || "", mode, picked);
  };
  const { approve: approveLabel, reject: rejectLabel } = decisionLabels(approval, layout);

  const quick = done
    ? h(
        "span",
        { class: "appr-done" },
        icon(phase.approved === false ? "x" : "check"),
        phase.approved === false ? "已拒绝 · 等待内核确认" : "已批准 · 等待内核确认",
      )
    : h(
        "span",
        { class: "appr-quick" },
        h("button", {
          type: "button",
          class: "btn danger",
          text: rejectLabel,
          disabled: busy,
          onclick: () => ctx.resolve(approval, false, ui.notes[approval.id] || "", null),
        }),
        h("button", { type: "button", class: "btn primary", text: approveLabel, disabled: busy, onclick: approve }),
      );

  const row = h(
    "div",
    { class: "appr-row" },
    h(
      "button",
      {
        type: "button",
        class: "appr-open",
        "aria-expanded": open ? "true" : "false",
        title: open ? "收起详情" : "展开详情",
        onclick: () => {
          if (open) ui.open.delete(approval.id);
          else ui.open.add(approval.id);
          ctx.rerender();
        },
      },
      h("span", { class: "appr-icon" }, icon(approval.kind === "merge_main" ? "merge" : ICONS[layout])),
      h(
        "span",
        { class: "appr-text" },
        h("span", { class: "appr-title" }, h("span", { class: "appr-kind", text: head.kind }), h("span", { class: "appr-name", text: head.title, title: head.title })),
        h("span", { class: "appr-meta", text: head.meta }),
      ),
      icon("chevron", "chev"),
    ),
    quick,
  );
  const phaseLine =
    phase.state === "submitting"
      ? h("div", { class: "appr-phase muted", text: "提交中…" })
      : phase.error
        ? h("div", { class: "appr-phase error-line", text: phase.error })
        : null;
  return h(
    "article",
    {
      class: `appr card-${layout}${open ? " open" : ""}${done ? " resolved" : ""}${done && phase.approved === false ? " rejected" : ""}`,
      dataset: { approval: approval.id },
    },
    row,
    phaseLine,
    open && !done ? renderDetail(approval, layout, ui, ctx, ticks) : null,
  );
}

/**
 * Keyed rendering of the approval list. `ui`: `{notes, phases, ticks, open}` kept across renders;
 * `ctx`: `{details, unattended, resolve(approval, approved, note, mode, selected), ask(approval), rerender()}`.
 */
export function createApprovalList(body, count) {
  const cache = new Map();
  return {
    update(approvals, ui, ctx) {
      ui.open ||= new Set();
      count.textContent = approvals.length ? String(approvals.length) : "";
      if (!approvals.length) {
        cache.clear();
        clear(body);
        body.appendChild(h("div", { class: "empty muted", text: "没有待审批的事项" }));
        return;
      }
      const nodes = [];
      const live = new Set();
      for (const approval of approvals) {
        live.add(approval.id);
        const phase = ui.phases[approval.id] || { state: "idle", error: "" };
        const sig = JSON.stringify([
          approval,
          phase,
          ui.open.has(approval.id),
          ctx.details[approval.id]?.requirements_sha256,
          ctx.details[approval.id]?.requirements_text,
          ctx.unattended,
        ]);
        const cached = cache.get(approval.id);
        if (cached && cached.sig === sig) {
          nodes.push(cached.node);
          continue;
        }
        const node = renderCard(approval, phase, ui, ctx);
        cache.set(approval.id, { sig, node });
        nodes.push(node);
      }
      for (const id of [...cache.keys()]) {
        if (!live.has(id)) {
          cache.delete(id);
          delete ui.phases[id];
          delete ui.notes[id];
          delete ui.ticks[id];
          ui.open.delete(id);
        }
      }
      body.replaceChildren(...nodes);
    },
  };
}

/** Submit a decision; resolves to `{state, error, approved}` for the card's phase. */
export async function submitDecision(approval, approved, note, resolutionMode = null, selected = null) {
  try {
    await api.resolveApproval(approval.id, approved, approval.question, note.trim(), resolutionMode, selected);
    return { state: "submitted", error: "", approved };
  } catch (err) {
    return { state: "idle", error: `提交失败：${describeError(err)}` };
  }
}
