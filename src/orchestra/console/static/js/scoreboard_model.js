// The mission checklist the commander keeps (T-052), as the task card shows it. Pure: no DOM.

/** How many lines show before the rest folds into a "还有 N 条" note. */
export const SCOREBOARD_VISIBLE = 20;

/**
 * What a mission's card shows of its checklist: `null` when there is nothing to show, else
 * `{ tally, allDone, rows, hidden }` where `rows` are `{ id, title, done, note }` (first
 * {@link SCOREBOARD_VISIBLE}) and `hidden` counts the rest.
 */
export function scoreboardView(mission) {
  const board = mission && mission.scoreboard;
  const items = (board && board.items) || [];
  if (!items.length) return null;
  const done = Number.isInteger(board.done_count) ? board.done_count : items.filter((i) => i.done).length;
  const total = Number.isInteger(board.total) ? board.total : items.length;
  return {
    tally: `${done} / ${total}`,
    allDone: total > 0 && done === total,
    rows: items.slice(0, SCOREBOARD_VISIBLE).map((i) => ({
      id: i.id,
      title: i.title,
      done: Boolean(i.done),
      note: i.note || "",
    })),
    hidden: Math.max(0, items.length - SCOREBOARD_VISIBLE),
  };
}

/** The pref key: folded checklists are kept per project. */
export function foldKey(project) {
  return `scoreboard.folded.${project || ""}`;
}

/** The ids of the folded checklists from what was stored; anything malformed is dropped. An id of
 * a task that is gone does no harm: it matches nothing. */
export function cleanFolded(raw) {
  if (!Array.isArray(raw)) return [];
  return [...new Set(raw.filter((id) => typeof id === "string" && id))].slice(-500);
}

/** `ids` with `id` folded or unfolded. A checklist that was never folded is open. */
export function withFolded(ids, id, fold) {
  const rest = ids.filter((x) => x !== id);
  return fold ? [...rest, id] : rest;
}
