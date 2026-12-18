// The two selectors in the top bar: each chat brain's model and thinking effort (CON-06).
// The choices come from the kernel's whitelist; the kernel checks them again. Changing a model
// that may lose its prompt cache asks first.

import { h, clear } from "./util.js";
import {
  BRAIN_NAMES,
  CONFIRM_TEXT,
  effortFor,
  effortItems,
  listNote,
  modelItems,
  needsConfirm,
  overrideTitle,
  signature,
  statusText,
  statusTitle,
} from "./brains_model.js";

function selectOf(label, items, current, onChange) {
  const select = h("select", { class: "select", "aria-label": label });
  for (const item of items) {
    select.appendChild(h("option", { value: item.value, text: item.label, selected: item.value === current }));
  }
  select.addEventListener("change", () => onChange(select));
  return select;
}

/**
 * `root` is the container in the top bar. `load()` returns the kernel's brains view (or null
 * when this kernel hosts no brains), `choose(member, {model, effort})` sends a choice,
 * `confirm(text)` asks the user, `onFailure(err)` shows an error. The view is that of the open
 * conversation (T-075): `restore(member)` drops the conversation's own setting, `makeDefault(
 * member, choice)` writes the current one as the default of new conversations, `startPage()` says
 * the bar shows the defaults for a conversation not yet created.
 */
export function createBrainBar(root, { load, choose, confirm, onFailure, restore, makeDefault, startPage, refreshModels }) {
  let shown = "";
  let brains = [];
  let scope = null;

  async function act(run) {
    try {
      await run();
    } catch (err) {
      onFailure(err);
    }
    shown = "";
    document.activeElement?.blur?.(); // the redraw is skipped while a control of the bar has focus
    await refresh();
  }

  async function change(brain, model, effort, revert) {
    if (needsConfirm(brain) && !confirm(CONFIRM_TEXT)) {
      revert();
      return;
    }
    try {
      await choose(brain.member, { model, effort });
    } catch (err) {
      revert();
      onFailure(err);
    }
    shown = "";
    document.activeElement?.blur?.(); // the list that was just used still has focus; let the bar redraw
    await refresh();
  }

  function render() {
    clear(root);
    for (const brain of brains) {
      const status = statusText(brain);
      const model = selectOf(`${BRAIN_NAMES[brain.member] || brain.member} 模型`, modelItems(brain), brain.model, (select) =>
        change(brain, select.value, effortFor(brain, select.value), () => {
          select.value = brain.model;
        }),
      );
      const effort = selectOf(
        `${BRAIN_NAMES[brain.member] || brain.member} 思考强度`,
        effortItems(brain).map((value) => ({ value, label: value })),
        brain.effort,
        (select) =>
          change(brain, brain.model, select.value, () => {
            select.value = brain.effort;
          }),
      );
      const name = BRAIN_NAMES[brain.member] || brain.member;
      const marks = brain.overridden && restore
        ? [
            h("button", {
              type: "button",
              class: "brain-restore",
              text: "↺",
              title: overrideTitle(brain, Boolean(startPage?.())),
              "aria-label": `${name} 恢复默认`,
              onclick: () => act(() => restore(brain.member)),
            }),
            h("button", {
              type: "button",
              class: "brain-default",
              text: "设为默认",
              title: "把这个设置用作新对话的默认",
              onclick: () => act(() => makeDefault(brain.member, { model: brain.model, effort: brain.effort })),
            }),
          ]
        : [];
      root.appendChild(
        h(
          "span",
          {
            class: `brain${brain.status === "answering" ? " answering" : ""}${brain.status === "error" ? " error" : ""}${brain.overridden ? " own" : ""}`,
            dataset: { member: brain.member },
          },
          h("span", { class: "brain-dot", "aria-hidden": "true" }),
          h("span", { class: "brain-name", text: name }),
          model,
          effort,
          ...marks,
          status
            ? h("span", { class: `pill brain-status ${brain.status}`, text: status, title: statusTitle(brain) })
            : null,
        ),
      );
    }
    if (refreshModels) {
      const note = listNote(brains);
      root.appendChild(
        h("button", {
          type: "button",
          class: "brain-refresh",
          text: "刷新模型",
          title: "重新读取各 CLI 的模型列表",
          onclick: () => act(refreshModels),
        }),
      );
      if (note) root.appendChild(h("span", { class: "brain-note", text: note.text, title: note.title }));
    }
  }

  /** Read the brains again; the bar is redrawn only when something changed and no list is open. */
  async function refresh() {
    let view = null;
    try {
      view = await load();
    } catch (err) {
      onFailure(err);
      return;
    }
    if (!view || !Array.isArray(view.brains)) {
      root.hidden = true;
      return;
    }
    root.hidden = false;
    scope = view.thread ?? null;
    const next = signature(view.brains, scope ?? (startPage?.() ? "start" : null));
    brains = view.brains;
    if (next === shown) return;
    if (root.contains(document.activeElement)) return; // do not close a list the user is using
    shown = next;
    render();
  }

  return { refresh };
}
