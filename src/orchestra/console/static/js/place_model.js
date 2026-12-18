// Where the console opens (T-075): the conversation the user was in when the console was last
// used, or the start page of a new one. Pure: no DOM, no storage; the caller reads and writes
// the preference `place.<project>` and passes what it found.

export const START = "start";

/** The preference key for a project's last place. */
export function placeKey(project) {
  return `place.${project || ""}`;
}

/** A stored place if it is usable: the start-page marker or a non-empty conversation id. */
export function cleanPlace(value) {
  return value === START || (typeof value === "string" && value.length > 0) ? value : null;
}

/** The value to store for the open conversation (`null`: the start page). */
export function placeOf(threadId) {
  return threadId ? String(threadId) : START;
}

/**
 * Where to open. `requested` is a conversation the address names, `stored` what was saved,
 * `threads` the conversations that exist (deleted ones are not listed). The address wins; then
 * the stored place; a stored conversation that is gone opens the start page; with nothing
 * stored the caller keeps its own default. Returns `{ kind: "thread", id }`, `{ kind: "start" }`
 * or `{ kind: "default" }`.
 */
export function choosePlace({ requested = null, stored = null, threads = [] }) {
  const ids = new Set((threads || []).map((t) => t.id));
  if (requested && ids.has(requested)) return { kind: "thread", id: requested };
  const place = cleanPlace(stored);
  if (place === null) return { kind: "default" };
  if (place === START) return { kind: "start" };
  return ids.has(place) ? { kind: "thread", id: place } : { kind: "start" };
}
