// Which events take approvals out of the pending list (T-050). The kernel is the source of
// truth: the console drops the ids named in the event at once, then re-reads the status.

const CLOSING_TYPES = new Set(["approval.resolved", "approval.expired", "approval.withdrawn"]);

/** Approval ids an event removes from the pending list (empty for other events). */
export function closedApprovalIds(type, payload) {
  const data = payload && typeof payload === "object" ? payload : {};
  const ids = [];
  if (Array.isArray(data.closed_approvals)) ids.push(...data.closed_approvals);
  if (CLOSING_TYPES.has(type) && typeof data.approval === "string") ids.push(data.approval);
  return ids.filter((id) => typeof id === "string");
}

/** True when a status refresh must follow the event right away (not just on the debounce). */
export function changesPendingApprovals(type, payload) {
  return (
    closedApprovalIds(type, payload).length > 0 ||
    type.startsWith("approval.") ||
    type.startsWith("mission.")
  );
}

/** The status without the approvals closed by this event; the same object when none apply. */
export function withoutClosedApprovals(status, type, payload) {
  const ids = closedApprovalIds(type, payload);
  if (!status || !ids.length) return status;
  const pending = status.pending_approvals || [];
  const kept = pending.filter((a) => !ids.includes(a.id));
  return kept.length === pending.length ? status : { ...status, pending_approvals: kept };
}
