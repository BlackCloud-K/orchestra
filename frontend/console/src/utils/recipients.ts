import type { MemberView } from "../types/console";

/** Members that may be addressed by default: the first non-unavailable one, else the first. */
export function defaultSelection(all: readonly MemberView[]): string[] {
  const members = all.filter((m) => !m.removed);
  if (members.length === 0) return [];
  const first = members.find((m) => m.status !== "unavailable") ?? members[0];
  return first ? [first.id] : [];
}

/**
 * Chip display order. Starts from the stored order (or the selected recipients in speaking
 * order when nothing is stored), drops unknown ids and appends members that are not listed.
 */
export function resolveOrder(
  all: readonly MemberView[],
  order: readonly string[] | null,
  recipients: readonly string[],
): string[] {
  const members = all.filter((m) => !m.removed);
  const valid = new Set(members.map((m) => m.id));
  const seen = new Set<string>();
  const result: string[] = [];
  const push = (id: string): void => {
    if (valid.has(id) && !seen.has(id)) {
      seen.add(id);
      result.push(id);
    }
  };
  if (order) {
    order.forEach(push);
  } else {
    recipients.forEach(push);
  }
  members.forEach((m) => push(m.id));
  return result;
}

/** Recipients in speaking order: the display order restricted to the selected ids. */
export function recipientsFromOrder(
  order: readonly string[],
  selected: ReadonlySet<string> | readonly string[],
): string[] {
  const set = selected instanceof Set ? selected : new Set(selected);
  return order.filter((id) => set.has(id));
}

/** Move ``id`` next to ``targetId`` (before or after). Returns the same order when nothing changes. */
export function moveNextTo(
  order: readonly string[],
  id: string,
  targetId: string,
  side: "before" | "after",
): string[] {
  if (id === targetId) return [...order];
  const rest = order.filter((item) => item !== id);
  const at = rest.indexOf(targetId);
  if (at < 0 || !order.includes(id)) return [...order];
  rest.splice(side === "before" ? at : at + 1, 0, id);
  return rest;
}

/** Shift ``id`` one slot left or right. */
export function shiftInOrder(order: readonly string[], id: string, delta: -1 | 1): string[] {
  const idx = order.indexOf(id);
  const target = idx + delta;
  if (idx < 0 || target < 0 || target >= order.length) return [...order];
  const copy = [...order];
  const current = copy[idx];
  const other = copy[target];
  if (current === undefined || other === undefined) return copy;
  copy[idx] = other;
  copy[target] = current;
  return copy;
}

const RECIPIENT_PREFIX = "orchestra.v2.recipients.";

export interface StoredRecipients {
  order: string[];
  selected: string[];
}

function stringArray(value: unknown): string[] | null {
  if (!Array.isArray(value)) return null;
  return value.filter((item): item is string => typeof item === "string");
}

/** Per-conversation recipient choice, kept in localStorage like the other console prefs. */
export function loadStoredRecipients(conversationId: string): StoredRecipients | null {
  try {
    const raw = window.localStorage.getItem(`${RECIPIENT_PREFIX}${conversationId}`);
    if (!raw) return null;
    const parsed: unknown = JSON.parse(raw);
    if (typeof parsed !== "object" || parsed === null) return null;
    const record = parsed as Record<string, unknown>;
    const order = stringArray(record.order);
    const selected = stringArray(record.selected);
    if (!order || !selected) return null;
    return { order, selected };
  } catch {
    return null;
  }
}

export function saveStoredRecipients(conversationId: string, value: StoredRecipients): void {
  try {
    window.localStorage.setItem(`${RECIPIENT_PREFIX}${conversationId}`, JSON.stringify(value));
  } catch {
    // Ignore storage errors in restricted environments.
  }
}
