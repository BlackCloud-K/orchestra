// The task column (PRJ-04): every mission with its status and commander, and a selection that
// filters the work orders and usage. It only shows: the model opens and completes missions (T-049).

import { h, clear, selectionActive } from "./util.js";
import {
  MISSION_STATUS_LABELS,
  commanderOf,
  flipDirection,
  sortMissions,
} from "./tasks_model.js";
import { scoreboardView } from "./scoreboard_model.js";

const SORT_TEXT = { desc: "编号 ↓", asc: "编号 ↑" };

/** The read-only checklist block of a task card, or null when the task has none. A checklist is
 * open until the user folds it; `ctx.isFolded(id)` and `ctx.setFolded(id, bool)` keep that choice
 * (a view setting only, never sent to the kernel). */
function scoreboardBlock(mission, ctx) {
  const view = scoreboardView(mission);
  if (!view) return null;
  const list = h("ul", { class: "scoreboard-list" });
  for (const row of view.rows) {
    list.appendChild(
      h(
        "li",
        { class: `scoreboard-row${row.done ? " done" : ""}`, dataset: { item: row.id } },
        h("input", { type: "checkbox", checked: row.done, disabled: true, "aria-label": row.title }),
        h("span", { class: "sb-title", text: row.title, title: row.title }),
        row.note ? h("span", { class: "sb-note muted", text: row.note, title: row.note }) : null,
      ),
    );
  }
  if (view.hidden) list.appendChild(h("li", { class: "scoreboard-more muted", text: `还有 ${view.hidden} 条` }));
  const isFolded = () => Boolean(ctx.isFolded?.(mission.id));
  const toggle = h("button", {
    type: "button",
    class: "scoreboard-toggle",
    "aria-expanded": isFolded() ? "false" : "true",
    onclick: (e) => {
      e.stopPropagation();
      const fold = !isFolded();
      ctx.setFolded?.(mission.id, fold);
      list.hidden = fold;
      toggle.setAttribute("aria-expanded", fold ? "false" : "true");
      toggle.firstChild.textContent = fold ? "▸" : "▾";
    },
  });
  toggle.appendChild(h("span", { class: "caret-text", text: isFolded() ? "▸" : "▾" }));
  toggle.appendChild(h("span", { text: " 清单 " }));
  toggle.appendChild(h("span", { class: `sb-tally${view.allDone ? " all-done" : ""}`, text: view.tally }));
  list.hidden = isFolded();
  const [done, total] = view.tally.split("/").map((n) => Number(n.trim()));
  const meter = total > 0 ? h("span", { class: "sb-meter", "aria-hidden": "true" }, h("span", { style: `width: ${Math.round((100 * done) / total)}%` })) : null;
  return h("div", { class: "sub scoreboard", onclick: (e) => e.stopPropagation() }, toggle, meter, list);
}

/** `ctx`: `selected`, `dir`, `threads`, `isFolded`, `setFolded`, and the handlers `select` and `jump`. */
export function renderMissions(body, summary, sortButton, missions, ctx) {
  summary.textContent = missions.length ? `${missions.length} 个` : "";
  sortButton.textContent = SORT_TEXT[ctx.dir];
  sortButton.title = `按编号${ctx.dir === "desc" ? "从大到小" : "从小到大"}，点击切换`;
  clear(body);
  if (!missions.length) {
    body.appendChild(h("div", { class: "empty muted", text: "还没有任务" }));
    return;
  }
  for (const mission of sortMissions(missions, ctx.dir)) {
    const selected = ctx.selected === mission.id;
    const cmd = commanderOf(mission, ctx.threads);
    const item = h("div", {
      class: `mission-item${selected ? " selected" : ""}`,
      role: "button",
      tabindex: "0",
      "aria-pressed": selected ? "true" : "false",
      dataset: { mission: mission.id },
      onclick: () => {
        if (!selectionActive()) ctx.select(selected ? null : mission.id);
      },
      onkeydown: (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          ctx.select(selected ? null : mission.id);
        }
      },
    });
    item.appendChild(
      h(
        "span",
        { class: "head" },
        h("span", { class: "mono", text: mission.id }),
        h("span", { class: "title", text: mission.title, title: mission.title }),
      ),
    );
    item.appendChild(h("span", { class: `pill ${mission.status === "active" ? "running" : mission.status === "completed" ? "done" : "idle"}`, text: MISSION_STATUS_LABELS[mission.status] || mission.status }));
    if (mission.status !== "completed") {
      const cmdText = cmd.none ? cmd.text : `总指挥：${cmd.text}`;
      item.appendChild(h("span", { class: "sub cmd-line", text: cmdText, title: cmdText }));
    }
    const board = scoreboardBlock(mission, ctx);
    if (board) item.appendChild(board);
    // Only a mission with a commander has a conversation to jump to.
    if (cmd.thread) {
      item.appendChild(
        h(
          "span",
          { class: "sub actions", onclick: (e) => e.stopPropagation() },
          h("button", {
            type: "button",
            class: "btn",
            text: "跳到对话",
            onclick: () => ctx.jump(cmd.thread),
          }),
        ),
      );
    }
    body.appendChild(item);
  }
}

export { flipDirection };
