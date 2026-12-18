// What the top bar shows about the two chat brains. Pure: no DOM, so it can be checked under node.

export const BRAIN_NAMES = { claude: "Claude", gemini: "Gemini", codex: "Codex" };
export const CONFIRM_TEXT = "更换后可能丢失缓存，继续吗？";

const STATUS_TEXT = { answering: "生成中", starting: "启动中", error: "出错" };

/** Short text for a brain's state; empty when it is idle. */
export function statusText(brain) {
  if (brain?.status === "answering" && brain.waiting) return "等你确认";
  return STATUS_TEXT[brain?.status] || "";
}

/** Tooltip for the state: the error, or the change that waits for the next turn. */
export function statusTitle(brain) {
  if (!brain) return "";
  if (brain.status === "error" && brain.error) return brain.error;
  if (brain.waiting) return "这一轮挂起，等你在上面的卡片里确认一个操作";
  if (brain.running) return `下一轮起改用 ${brain.model}（${brain.effort}）；现在跑的是 ${brain.running.model}（${brain.running.effort}）`;
  return "";
}

/** Whether changing this brain's model asks the user first. */
export function needsConfirm(brain) {
  return Boolean(brain?.cache_warning);
}

/** The options a select lists: the whitelist, plus the current value if it is not on it. */
export function optionsFor(list, current) {
  const items = Array.isArray(list) ? [...list] : [];
  if (current && !items.includes(current)) items.unshift(current);
  return items;
}

/** The text of a model in a select: its name, with a mark when the kernel calls it cautious. */
export function modelLabel(option) {
  const name = option?.name && option.name !== option.key ? option.name : option?.key || "";
  return option?.cautious ? `${name} · 谨慎` : name;
}

/**
 * What a brain's model select lists: `{ value, label, efforts }` from the kernel's
 * `model_options` (read from the CLI, T-076), else from the plain `models` list. The current
 * model is always on it.
 */
export function modelItems(brain) {
  const options = Array.isArray(brain?.model_options) ? brain.model_options : [];
  const items = options.length
    ? options.map((o) => ({ value: o.key, label: modelLabel(o), efforts: o.efforts || [] }))
    : optionsFor(brain?.models, null).map((value) => ({ value, label: value, efforts: [] }));
  if (brain?.model && !items.some((i) => i.value === brain.model)) {
    items.unshift({ value: brain.model, label: brain.model, efforts: [] });
  }
  return items;
}

/** The efforts `model` supports (agy puts them in the model's id, so they differ per model). */
export function effortItems(brain, model = brain?.model) {
  const item = modelItems(brain).find((i) => i.value === model);
  const list = item && item.efforts.length ? item.efforts : brain?.efforts;
  return optionsFor(list, model === brain?.model ? brain?.effort : null);
}

/** The effort to use with a newly chosen `model`: the current one if it supports it, else the middle. */
export function effortFor(brain, model) {
  const list = effortItems(brain, model);
  if (list.includes(brain?.effort)) return brain.effort;
  return list[Math.floor((list.length - 1) / 2)] ?? brain?.effort;
}

/** The note about where the model lists came from when they are not the CLIs' own, or `null`. */
export function listNote(brains) {
  const failed = (brains || []).find((b) => b.models_error);
  if (!failed) return null;
  return { text: `模型列表用的是配置：${failed.models_error}`, title: failed.models_error };
}

/** A key that changes when something the bar shows changes. */
export function signature(brains, thread = null) {
  return JSON.stringify([
    thread,
    (brains || []).map((b) => [
      b.member,
      b.model,
      b.effort,
      b.models,
      b.model_options ?? null,
      b.models_source ?? null,
      b.models_error ?? null,
      b.efforts,
      b.status,
      b.error,
      b.running,
      b.cache_warning,
      b.overridden === true,
      b.default_model ?? null,
      b.default_effort ?? null,
    ]),
  ]);
}

/**
 * The brains view of the start page (no conversation yet): the defaults, with what the user
 * chose there (`pending`, member -> `{ model, effort }`) laid over them. Nothing has a session
 * there, so changing a model loses no cache.
 */
export function withPending(brains, pending) {
  return (brains || []).map((b) => {
    const own = pending?.[b.member];
    const base = { ...b, cache_warning: false, running: null };
    return own ? { ...base, model: own.model, effort: own.effort, overridden: true } : base;
  });
}

/** The tooltip of the mark that says a conversation has a setting of its own. */
export function overrideTitle(brain, onStartPage = false) {
  const back = brain?.default_model ? `${brain.default_model}（${brain.default_effort}）` : "默认";
  return onStartPage
    ? `新对话将用这个设置；点击恢复默认 ${back}`
    : `这个对话用的是自己的设置；点击恢复默认 ${back}`;
}
