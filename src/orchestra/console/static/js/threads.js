// The conversation sidebar (CHT-11): list, per-conversation menu (rename, AI name, delete).

import { h, clear, beatLoader } from "./util.js";
import { commandLabel, deleteBlockReason, orderThreads } from "./threads_model.js";

/**
 * `root` is the list element. `actions`: `{select(id), rename(id, title), aiName(id),
 * remove(id)}`, all async; a failure is thrown and shown on the item. `state()` returns
 * `{threads, current, generating:Set}`.
 */
export function createThreadList(root, actions, state) {
  let menuFor = null; // thread id whose menu is open
  let confirming = null; // thread id asked "delete?"
  let renaming = null;
  const notes = new Map(); // thread id -> text shown in its menu

  function close() {
    menuFor = null;
    confirming = null;
    renaming = null;
  }

  async function run(id, fn, keepOpen = false) {
    notes.delete(id);
    try {
      await fn();
      if (!keepOpen) close();
    } catch (err) {
      notes.set(id, String(err?.message || err));
    }
    render();
  }

  function menu(thread, blocked) {
    const box = h("div", { class: "thread-menu", onclick: (e) => e.stopPropagation() });
    if (confirming === thread.id) {
      box.appendChild(h("span", { class: "note", text: `删除「${thread.title}」？删除后不再显示，大脑会话也会结束。` }));
      box.appendChild(h("button", { type: "button", class: "btn danger", text: "确认删除", onclick: () => run(thread.id, () => actions.remove(thread.id)) }));
      box.appendChild(h("button", { type: "button", class: "btn", text: "取消", onclick: () => { confirming = null; render(); } }));
    } else {
      box.appendChild(h("button", { type: "button", class: "btn", text: "重命名", onclick: () => { renaming = thread.id; menuFor = null; render(); } }));
      box.appendChild(h("button", { type: "button", class: "btn", text: "AI 命名", title: "用最便宜的模型调用一次", onclick: () => run(thread.id, () => actions.aiName(thread.id)) }));
      box.appendChild(h("button", { type: "button", class: "btn danger", text: "删除", title: blocked || "", onclick: () => {
        if (blocked) { notes.set(thread.id, blocked); render(); } else { confirming = thread.id; render(); }
      } }));
    }
    const note = notes.get(thread.id);
    if (note) box.appendChild(h("span", { class: "note error-line", text: note }));
    return box;
  }

  function render() {
    const { threads, current, generating } = state();
    clear(root);
    for (const thread of orderThreads(threads)) {
      const label = commandLabel(thread);
      const busy = generating.has(thread.id);
      const blocked = deleteBlockReason(thread, busy);
      const item = h("li", {
        class: `thread-item${thread.id === current ? " current" : ""}`,
        dataset: { thread: thread.id },
        onclick: () => actions.select(thread.id),
      });
      if (renaming === thread.id) {
        const input = h("input", { class: "rename-input", value: thread.title, "aria-label": "对话名", onclick: (e) => e.stopPropagation() });
        input.addEventListener("keydown", (e) => {
          if (e.key === "Enter" && !e.isComposing) run(thread.id, () => actions.rename(thread.id, input.value.trim()));
          if (e.key === "Escape") { renaming = null; render(); }
        });
        item.appendChild(input);
        if (notes.get(thread.id)) item.appendChild(h("span", { class: "sub error-line", text: notes.get(thread.id) }));
        root.appendChild(item);
        queueMicrotask(() => input.focus());
        continue;
      }
      item.appendChild(h("span", { class: "name", text: thread.title, title: thread.title }));
      item.appendChild(h("button", { type: "button", class: "menu-btn", text: "⋯", "aria-label": "对话菜单", onclick: (e) => {
        e.stopPropagation();
        menuFor = menuFor === thread.id ? null : thread.id;
        confirming = null;
        render();
      } }));
      if (label) item.appendChild(h("span", { class: "sub cmd", text: label }));
      if (busy) item.appendChild(h("span", { class: "sub gen" }, beatLoader("sm"), "生成中"));
      if (menuFor === thread.id || confirming === thread.id) item.appendChild(menu(thread, blocked));
      root.appendChild(item);
    }
  }

  return { render };
}
