// The group-chat members. The Google member is "Gemini" (T-076); logs, stored preferences and
// event payloads written before that call it "hydrogen" (after the model it ran), which is now
// only a model name. Pure: no DOM.

export const LEGACY_GEMINI = "hydrogen";

/** The current id of a member id read from old data. */
export function currentMember(member) {
  return member === LEGACY_GEMINI ? "gemini" : member;
}

/** A list of member ids with the old name mapped and repeats dropped. */
export function currentMembers(members) {
  return [...new Set((Array.isArray(members) ? members : []).map(currentMember))];
}

/** The remembered recipients of conversations (`{ thread: [member] }`) with old names mapped. */
export function migrateRecipients(map) {
  const out = {};
  for (const [thread, members] of Object.entries(map && typeof map === "object" ? map : {})) {
    out[thread] = currentMembers(members);
  }
  return out;
}
