// "知道了" for failed work orders in the tray (T-074). Pure.
//
// The user can mark a failed or blocked order as seen. The mark remembers which failure it was:
// the status, the reason and the event number at that moment. It stops hiding the order when
//  * a later event shows the order moving again or failing again (a retry that fails once more
//    brings the notice back), or
//  * the order is seen in another status or with another reason (covers events missed while the
//    console was closed), or
//  * the order is no longer one that needs attention (the mark is dropped).
// The orders list and the drawer ignore all of this: they keep showing the failure.

/** Events of one order that end the mark made before them. */
const RESET_EVENTS = new Set([
  "task.queued",
  "task.ready",
  "task.dispatched",
  "task.started",
  "task.answered",
  "task.failed",
  "task.interrupted",
  "task.blocked",
  "task.rejected",
]);

/** The pref key: marks are kept per project. */
export function ackKey(project) {
  return `acks.${project || ""}`;
}

/** Stored marks without anything malformed: `{ "T-0001": { status, reason, seq } }`. */
export function cleanAcks(raw) {
  const out = {};
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return out;
  for (const [id, mark] of Object.entries(raw)) {
    if (mark && typeof mark === "object" && typeof mark.status === "string" && Number.isFinite(mark.seq)) {
      out[id] = { status: mark.status, reason: typeof mark.reason === "string" ? mark.reason : null, seq: mark.seq };
    }
  }
  return out;
}

function sameFailure(mark, task) {
  return mark.status === String(task.status) && mark.reason === (task.reason ? String(task.reason) : null);
}

/** Whether the order's current failure was marked as seen. */
export function isAcknowledged(acks, task) {
  const mark = acks?.[task.id];
  return Boolean(mark) && sameFailure(mark, task);
}

/** The marks with `task` marked at event number `seq`. */
export function acknowledge(acks, task, seq) {
  return {
    ...acks,
    [task.id]: { status: String(task.status), reason: task.reason ? String(task.reason) : null, seq },
  };
}

/** The marks with all of `tasks` marked. */
export function acknowledgeAll(acks, tasks, seq) {
  return tasks.reduce((all, task) => acknowledge(all, task, seq), acks);
}

/** The marks after one event: the order's mark ends when it moves or fails again after it. */
export function afterEvent(acks, type, taskId, seq) {
  const mark = taskId ? acks?.[taskId] : null;
  if (!mark || !RESET_EVENTS.has(type) || !(seq > mark.seq)) return acks;
  const next = { ...acks };
  delete next[taskId];
  return next;
}

/** The marks without the ones of orders that need no attention any more. */
export function prune(acks, attentionIds, knownIds) {
  const keep = new Set(attentionIds);
  const known = new Set(knownIds);
  let changed = false;
  const next = {};
  for (const [id, mark] of Object.entries(acks || {})) {
    // an order the status does not list yet is left alone (the status may still be loading)
    if (keep.has(id) || !known.has(id)) next[id] = mark;
    else changed = true;
  }
  return changed ? next : acks;
}

/** The orders the tray still shows: needing attention and not marked as seen. */
export function unseen(attention, acks) {
  return attention.filter((task) => !isAcknowledged(acks, task));
}
