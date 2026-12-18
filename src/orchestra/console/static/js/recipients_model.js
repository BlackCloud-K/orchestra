// Who a message goes to (CHT-03, T-074). Pure: no DOM, no clock.
//
// Two independent pieces of state decide the recipients:
//   * the DEFAULT (`picked`): what the buttons last chose, a `recipientState`; and
//   * the TEXT: the complete "@Claude" / "@Gemini" / "@Codex" mentions typed in the message.
// The effective recipients are the text's mentions when there are any, else the default. Typing
// or deleting an @ never changes the stored default, so removing the @ brings the default back.
// A button click while the text has an @ rewrites the leading run of mentions and also sets the
// default. The kernel does not read the text: it delivers to the `mentions` / `both` it is given,
// so what the composer sends is exactly what it shows.

import { currentMember } from "./members.js";
import { BRAINS, MEMBER_LABELS, pickRecipient, recipientState } from "./threads_model.js";

/** Complete mention: "@Name" after the start or whitespace, before whitespace or the end. "@Hydrogen"
 * (the old name of the member) is still recognised, but only "@Gemini" is offered and written. */
const MENTION = /(^|\s)@(claude|gemini|codex|hydrogen)(?=\s|$)/gi;

/** Every complete mention in `text`: `{ start, end, member }` (`end` exclusive, `@` included). */
export function findMentions(text) {
  const out = [];
  const source = String(text ?? "");
  MENTION.lastIndex = 0;
  for (let m = MENTION.exec(source); m; m = MENTION.exec(source)) {
    const start = m.index + m[1].length;
    out.push({ start, end: start + 1 + m[2].length, member: currentMember(m[2].toLowerCase()) });
  }
  return out;
}

/** The members the text mentions, in the order mentioned, without repeats. */
export function textRecipients(text) {
  return [...new Set(findMentions(text).map((m) => m.member))];
}

/**
 * The recipient state that actually applies: the text's mentions when there are any, else the
 * default `picked`. `fromText` says which. Never changes `picked`.
 */
export function effectiveRecipients(text, picked) {
  const members = textRecipients(text);
  if (!members.length) return { ...picked, fromText: false };
  return { ...recipientState(members, picked.blind), single: picked.single, fromText: true };
}

/**
 * The `{ mentions, both }` body fields for a send, from the effective recipients. `mentions` is
 * in answer order: for a sequential round the kernel answers in the order named (T-075).
 */
export function sendFields(text, picked) {
  const eff = effectiveRecipients(text, picked);
  return {
    mentions: [...eff.order],
    both: eff.both ? (eff.blind ? "blind" : "sequential") : null,
  };
}

/** The end (exclusive) of the run of mentions at the start of the text, or -1 if none. */
function leadingRunEnd(text) {
  const mentions = findMentions(text);
  if (!mentions.length || text.slice(0, mentions[0].start).trim() !== "") return -1;
  let end = mentions[0].end;
  for (const m of mentions.slice(1)) {
    if (text.slice(end, m.start).trim() !== "") break;
    end = m.end;
  }
  return end;
}

/** "@Gemini @Claude" for the members, in the order given. */
function mentionRun(order) {
  return order.map((b) => `@${MEMBER_LABELS[b] || b}`).join(" ");
}

/**
 * A click on a button (`key`: "claude", "gemini", "codex", "both"). Returns `{ picked, text, hint }`.
 * It is the ordered pick (`pickRecipient`) of what applies now: the default without an @ in the
 * text, the text's mentions with one. With an @ the leading run of mentions is rewritten to the
 * picked order, the body untouched. An @ in the middle of a sentence is never rewritten: the text
 * then stays in charge and `hint` says so. The stored default always follows the click.
 * `defaultOrder` is what "both" picks (the configuration's sequential order).
 */
export function clickRecipient(text, picked, key, defaultOrder = BRAINS) {
  const source = String(text ?? "");
  const eff = effectiveRecipients(source, picked);
  if (!eff.fromText) {
    return { picked: pickRecipient(picked, key, defaultOrder), text: source, hint: null };
  }
  const next = pickRecipient({ ...eff }, key, defaultOrder);
  const nextPicked = {
    mentions: next.mentions,
    order: next.order,
    both: next.both,
    single: next.single,
    blind: picked.blind,
  };
  const end = leadingRunEnd(source);
  if (end < 0) {
    return {
      picked: nextPicked,
      text: source,
      hint: "文字中间的 @ 不会被改写；要改收件人，请删掉这个 @，或把它移到句首。",
    };
  }
  const lead = source.slice(0, source.length - source.trimStart().length);
  return { picked: nextPicked, text: lead + mentionRun(next.order) + source.slice(end), hint: null };
}

/**
 * The range a Backspace or Delete removes when it hits a complete mention, or `null` (the
 * browser then does its normal thing). Backspace works when the caret is at the end of or inside
 * a mention, Delete when it is at the start of or inside one; a selection is left alone. The
 * range includes the one space after the mention.
 */
export function mentionDeletion(text, selStart, selEnd, key) {
  if (selStart !== selEnd) return null;
  const source = String(text ?? "");
  for (const m of findMentions(source)) {
    const hit =
      key === "Backspace"
        ? selStart > m.start && selStart <= m.end
        : key === "Delete"
          ? selStart >= m.start && selStart < m.end
          : false;
    if (hit) return { start: m.start, end: m.end + (source[m.end] === " " ? 1 : 0) };
  }
  return null;
}
