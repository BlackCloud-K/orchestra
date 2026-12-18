// Group-chat view (messages) and composer (CHT-02..08, CON-03).

import { api } from "./api.js";
import {
  buildTimeline,
  clickRecipient,
  effectiveRecipients,
  isNearBottom,
  memberName,
  mentionDeletion,
  sendFields,
  textRecipients,
} from "./chat_model.js";
import { BRAINS, recipientState, recipientSummary } from "./threads_model.js";
import { setRich } from "./render_bridge.js";
import { h, clear, clock, baseName, formatBytes, isImagePath, describeError, icon, beatLoader } from "./util.js";

// The members the @ popup offers, in this order (CHT-03).
const MENTIONS = [
  { member: "claude", label: "Claude", note: "加为收件人" },
  { member: "gemini", label: "Gemini", note: "加为收件人" },
  { member: "codex", label: "Codex", note: "加为收件人" },
];

/** The "@word" being typed just before the caret, or null: `{ start, query }`. */
export function mentionAt(text, caret) {
  const m = /(^|\s)@([A-Za-z]*)$/.exec(String(text).slice(0, caret));
  return m ? { start: caret - m[2].length - 1, query: m[2].toLowerCase() } : null;
}

/**
 * The members whose name starts with the query, leaving out those the text already mentions:
 * a second "@Claude" changes nothing, so it is not offered (typing it by hand still works).
 */
export function mentionOptions(query, text = "") {
  const named = new Set(textRecipients(text));
  return MENTIONS.filter(
    (o) => !named.has(o.member) && (o.label.toLowerCase().startsWith(query) || o.member.startsWith(query)),
  );
}

const REPORT_PILLS = {
  verified: ["done", "已验证"],
  merged: ["done", "已合并"],
  done: ["done", "完成"],
  passed: ["done", "通过"],
  failed: ["failed", "失败"],
  blocked: ["waiting", "被阻塞"],
  approval: ["waiting", "待审批"],
  approval_requested: ["waiting", "待审批"],
  pending: ["waiting", "等待"],
  approved: ["done", "已批准"],
  rejected: ["failed", "已拒绝"],
};

function pillClass(status) {
  return (REPORT_PILLS[String(status || "").toLowerCase()] || ["idle"])[0];
}

function pillFor(status) {
  const key = String(status || "").toLowerCase();
  const [cls, label] = REPORT_PILLS[key] || ["idle", status || "报告"];
  return h("span", { class: `pill ${cls}`, text: label });
}

function initial(author) {
  if (author === "user") return "你";
  return memberName(author).slice(0, 1).toUpperCase();
}

function whoClass(author) {
  return ["user", "claude", "gemini", "codex"].includes(author) ? `who-${author}` : "who-system";
}

async function downloadFile(path) {
  const blob = await api.fileBlob(path);
  const url = URL.createObjectURL(blob);
  const link = h("a", { href: url, download: baseName(path) });
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 30000);
}

/** Attachment links (and inline images) of one message. */
function attachmentsOf(paths, onError) {
  if (!paths.length) return null;
  const box = h("div", { class: "attachments" });
  for (const path of paths) {
    if (isImagePath(path)) {
      const holder = h("div", { class: "attachment-image" });
      setRich(holder, `![${baseName(path)}](<${path}>)`, api.fileBlob);
      box.appendChild(holder);
    }
    box.appendChild(
      h(
        "a",
        {
          class: "attachment",
          href: "#",
          title: `下载 ${baseName(path)}`,
          onclick: (event) => {
            event.preventDefault();
            downloadFile(path).catch((err) => onError(describeError(err)));
          },
        },
        icon("doc"),
        baseName(path),
      ),
    );
  }
  return box;
}

function richDiv(cls, text) {
  const node = h("div", { class: cls });
  setRich(node, text, api.fileBlob);
  return node;
}

/** Render one timeline entry; `ctx` has the commander, typing set and delivery cursors. */
function renderEntry(entry, ctx) {
  if (entry.type === "user") return renderUser(entry.item, ctx);
  if (entry.type === "report") return renderReport(entry.item);
  return renderBrain(entry, ctx);
}

function renderUser(item, ctx) {
  const tags = [];
  if (item.both) {
    const order = item.to.length >= 2 ? item.to.map(memberName).join(" → ") : "";
    tags.push(h("span", { class: "tag", text: `大家都答 · ${item.both === "blind" ? "盲答" : `顺序${order ? ` ${order}` : ""}`}` }));
  }
  for (const member of item.queuedFor) {
    if ((ctx.delivered[member] || 0) < (item.seq ?? 0)) {
      tags.push(h("span", { class: "tag queued", text: `${memberName(member)} 排队中` }));
    }
  }
  return h(
    "div",
    { class: "msg who-user" },
    h("div", { class: "avatar", text: "你" }),
    h(
      "div",
      null,
      h("div", { class: "msg-head" }, h("span", { class: "name", text: "你" }), h("span", { class: "muted", text: clock(item.ts) }), tags),
      h("div", { class: "msg-body" }, richDiv("md", item.text), attachmentsOf(item.attachments, ctx.onError)),
    ),
  );
}

function renderReport(item) {
  const report = item.report || {};
  const summary = report.summary || item.text.split("\n")[0];
  const detail = h("div", { class: "report-detail" });
  detail.hidden = true;
  // The detail is rendered when first opened; the search fills it before it looks (T-075).
  detail.fill = () => {
    if (!detail.firstChild) setRich(detail, item.text, api.fileBlob);
  };
  const row = h(
    "div",
    {
      class: "report",
      onclick: () => {
        if (detail.hidden) detail.fill();
        detail.hidden = !detail.hidden;
      },
    },
    pillFor(report.status),
    report.task ? h("span", { class: "mono", text: report.task }) : null,
    h("span", { class: "report-summary", text: summary, title: summary }),
    item.ts ? h("span", { class: "when", text: clock(item.ts) }) : null,
  );
  return h("div", { class: `report-wrap ${pillClass(report.status)}` }, row, detail);
}

function renderBrain(entry, ctx) {
  const { author } = entry;
  const typing = ctx.typing.has(author);
  const sealed = entry.parts.some((p) => p.kind === "sealed");
  const body = h("div", { class: "msg-body" });
  let notes = null;
  let noteCount = 0;
  const lastProgress = typing ? entry.parts.map((p) => p.kind).lastIndexOf("progress") : -1;
  entry.parts.forEach((part, index) => {
    if (part.kind === "notes") {
      if (!notes) {
        noteCount = 0;
        notes = { details: h("details", { class: "notes" }), list: h("ol") };
        notes.summary = h("summary");
        notes.details.append(notes.summary, notes.list);
        body.appendChild(notes.details);
      }
      noteCount += 1;
      const li = h("li");
      setRich(li, part.item.text, api.fileBlob);
      notes.list.appendChild(li);
      notes.summary.textContent = `工作笔记 · ${noteCount} 步`;
      return;
    }
    notes = null;
    if (part.kind === "progress") {
      body.appendChild(richDiv(index === lastProgress ? "progress-line latest" : "progress-line", part.item.text));
    }
    else if (part.kind === "sealed") {
      body.appendChild(
        h("div", { class: "sealed-box", text: "回答已封存，对方写完后两份同时公开。" }),
      );
    } else {
      body.appendChild(richDiv("md", part.item.text));
      const files = attachmentsOf(part.item.attachments, ctx.onError);
      if (files) body.appendChild(files);
    }
  });
  const head = h(
    "div",
    { class: "msg-head" },
    h("span", { class: "name", text: memberName(author) }),
    ctx.commander === author ? h("span", { class: "role", text: "总指挥" }) : null,
    h("span", { class: "muted", text: clock(entry.ts) }),
    sealed ? h("span", { class: "tag sealed", text: "已写完 · 待同时公开" }) : null,
    typing ? h("span", { class: "typing-dots", title: "正在写…", "aria-label": "正在写…" }, beatLoader("sm"), "正在写") : null,
  );
  return h(
    "div",
    { class: `msg ${whoClass(author)}` },
    h("div", { class: "avatar", text: initial(author) }),
    h("div", null, head, body),
  );
}

/** Keyed list rendering: unchanged entries keep their DOM node (and any open <details>). */
export function createMessageList(container, jumpButton = null, jumpCount = null) {
  const cache = new Map();
  let unseen = 0; // entries that arrived while the user was scrolled up

  function syncJump(atBottom) {
    if (atBottom) unseen = 0;
    if (!jumpButton) return;
    jumpButton.hidden = atBottom;
    if (jumpCount) jumpCount.textContent = unseen > 0 ? ` (${unseen})` : "";
  }

  if (jumpButton) {
    container.addEventListener("scroll", () => syncJump(isNearBottom(container)));
    jumpButton.addEventListener("click", () => {
      container.scrollTop = container.scrollHeight;
      syncJump(true);
    });
  }

  return {
    update(model, ctx) {
      const nearBottom = isNearBottom(container);
      const known = cache.size;
      const timeline = buildTimeline(model);
      const nodes = [];
      const live = new Set();
      for (const entry of timeline) {
        const key =
          entry.type === "brain" ? entry.key : `${entry.type[0]}${entry.item.seq ?? entry.item.id}`;
        live.add(key);
        const sig = JSON.stringify([
          entry,
          ctx.commander === entry.author,
          ctx.typing.has(entry.author),
          entry.type === "user" ? ctx.delivered : null,
        ]);
        const cached = cache.get(key);
        if (cached && cached.sig === sig) {
          nodes.push(cached.node);
        } else {
          const node = renderEntry(entry, ctx);
          if (cached && cached.node.querySelector) {
            const wasOpen = cached.node.querySelector("details.notes")?.open;
            const fresh = node.querySelector("details.notes");
            if (wasOpen && fresh) fresh.open = true;
          }
          cache.set(key, { sig, node });
          nodes.push(node);
        }
      }
      for (const key of [...cache.keys()]) if (!live.has(key)) cache.delete(key);
      container.replaceChildren(...nodes);
      if (nearBottom) container.scrollTop = container.scrollHeight;
      else unseen += Math.max(0, nodes.length - known);
      syncJump(nearBottom);
    },
  };
}

/** The composer: @ switches, "both answer" mode, uploads, Enter to send. */
export function createComposer({ onSent, onError, getThread, resolveThread, onPick, onStop } = {}) {
  const $ = (id) => document.getElementById(id);
  const input = $("input");
  const sendButton = $("send-btn");
  const fileInput = $("file-input");
  const attachmentsBox = $("attachments");
  const errorLine = $("send-error");
  const chips = { claude: $("chip-claude"), gemini: $("chip-gemini"), codex: $("chip-codex") };
  const bothChip = $("chip-both");
  // The position of a picked member in the answer order, shown on its button (T-075).
  const badges = {};
  for (const [member, chip] of Object.entries(chips)) {
    badges[member] = h("span", { class: "order-badge", "aria-hidden": "true" });
    chip.appendChild?.(badges[member]);
  }
  const bothMode = $("both-mode");
  const summaryLine = $("recipient-summary");
  let picked = recipientState(["claude"]); // the buttons' default; the text's @ never changes it
  let defaultOrder = BRAINS; // what "both" picks: the configuration's sequential order
  let hint = ""; // why a button click left the text alone (an @ in mid-sentence)
  let attachments = [];
  let busy = 0;
  let answering = []; // the brains answering in this conversation: the button stops them (T-050)
  const pop = $("mention-pop");
  let mention = null; // { start, query, options, active } while the @ popup is open

  /** The input grows with its text up to a cap set in CSS, then scrolls. */
  function autoGrow() {
    if (!input.style) return;
    input.style.height = "auto";
    input.style.height = `${input.scrollHeight}px`;
  }

  function closeMention() {
    mention = null;
    if (pop) pop.hidden = true;
    input.setAttribute("aria-expanded", "false");
  }

  function paintMention() {
    if (!pop || !mention) return;
    pop.replaceChildren(
      ...mention.options.map((o, i) =>
        h(
          "button",
          {
            type: "button",
            role: "option",
            class: `mention-option who-${o.member}${i === mention.active ? " active" : ""}`,
            "aria-selected": i === mention.active ? "true" : "false",
            onmousedown: (event) => {
              event.preventDefault(); // keep the focus in the input
              chooseMention(o);
            },
          },
          h("span", { class: "avatar", text: o.label[0] }),
          h("span", { text: o.label }),
          h("span", { class: "who-note", text: o.note }),
        ),
      ),
    );
    pop.hidden = false;
    input.setAttribute("aria-expanded", "true");
  }

  function updateMention() {
    const at = typeof input.selectionStart === "number" ? mentionAt(input.value, input.selectionStart) : null;
    const options = at ? mentionOptions(at.query, input.value) : [];
    if (!at || !options.length) {
      closeMention();
      return;
    }
    mention = { ...at, options, active: Math.min(mention?.active ?? 0, options.length - 1) };
    paintMention();
  }

  /** Put "@Name " in place of the typed "@wo". The text now decides; the default stays. */
  function chooseMention(option) {
    if (!mention) return;
    const caret = input.selectionStart;
    const before = input.value.slice(0, mention.start);
    const after = input.value.slice(caret);
    input.value = `${before}@${option.label} ${after}`;
    const pos = before.length + option.label.length + 2;
    input.setSelectionRange?.(pos, pos);
    closeMention();
    autoGrow();
    paintChips();
  }

  function paintSendButton() {
    const stop = answering.length > 0;
    sendButton.textContent = stop ? "停止" : "发送";
    sendButton.classList.toggle("stop", stop);
    sendButton.setAttribute("aria-label", stop ? "停止大脑的回复" : "发送");
  }

  async function stopAnswering() {
    sendButton.disabled = true;
    try {
      await onStop?.([...answering]);
      showError("");
    } catch (err) {
      showError(`停止失败：${describeError(err)}`);
      onError?.(err);
    } finally {
      sendButton.disabled = false;
    }
  }

  function showError(message) {
    errorLine.textContent = message || "";
    errorLine.hidden = !message;
  }

  /** The buttons and the summary always show who the message really goes to. */
  function paintChips() {
    const eff = effectiveRecipients(input.value, picked);
    for (const [member, chip] of Object.entries(chips)) {
      chip.classList.toggle("on", eff.mentions.has(member));
      chip.setAttribute("aria-pressed", eff.mentions.has(member) ? "true" : "false");
    }
    for (const member of Object.keys(chips)) {
      const at = eff.order.indexOf(member);
      badges[member].textContent = eff.order.length >= 2 && at >= 0 ? String(at + 1) : "";
    }
    bothChip.classList.toggle("on", eff.both);
    bothChip.setAttribute("aria-pressed", eff.both ? "true" : "false");
    bothMode.disabled = !eff.both; // sequential or blind only matters with two or more recipients
    bothMode.value = eff.blind ? "blind" : "sequential";
    if (summaryLine) {
      const note = eff.fromText ? "（按文字里的 @）" : "";
      summaryLine.textContent = `${recipientSummary(eff)}${note}${hint ? ` ${hint}` : ""}`;
    }
  }

  /** Click a button: see `clickRecipient`; the default and the text's leading @ run follow. */
  function clickChip(key) {
    const result = clickRecipient(input.value, picked, key, defaultOrder);
    picked = result.picked;
    hint = result.hint || "";
    if (result.text !== input.value) {
      input.value = result.text;
      autoGrow();
    }
    paintChips();
    onPick?.([...picked.order], picked.blind);
  }

  bothMode.addEventListener("change", () => {
    picked = { ...picked, blind: bothMode.value === "blind" };
    paintChips();
    onPick?.([...picked.order], picked.blind);
  });

  /** Remove a whole mention with Backspace/Delete, keeping the browser's undo history. */
  function deleteMention(event) {
    const range = mentionDeletion(input.value, input.selectionStart, input.selectionEnd, event.key);
    if (!range) return false;
    event.preventDefault();
    input.focus();
    input.setSelectionRange(range.start, range.end);
    const before = input.value;
    let done = false;
    try {
      done = document.execCommand?.("delete") === true && input.value !== before;
    } catch {
      done = false;
    }
    if (!done) {
      // setRangeText has no undo entry in every browser, but the input event keeps the model right.
      input.setRangeText("", range.start, range.end, "end");
      input.dispatchEvent(new Event("input", { bubbles: true }));
    }
    return true;
  }

  function paintAttachments() {
    clear(attachmentsBox);
    attachments.forEach((file, index) => {
      attachmentsBox.appendChild(
        h(
          "span",
          { class: "attachment" },
          `${file.name} · ${formatBytes(file.size)} `,
          h("a", {
            href: "#",
            class: "remove",
            text: "✕",
            "aria-label": `移除 ${file.name}`,
            onclick: (event) => {
              event.preventDefault();
              attachments = attachments.filter((_, i) => i !== index);
              paintAttachments();
            },
          }),
        ),
      );
    });
    if (busy > 0) attachmentsBox.appendChild(h("span", { class: "attachment", text: "上传中…" }));
  }

  async function uploadFiles(files) {
    for (const file of files) {
      busy += 1;
      paintAttachments();
      try {
        const result = await api.upload(file);
        attachments.push({
          path: String(result.path),
          name: String(result.name || file.name),
          size: Number(result.size ?? file.size),
        });
        showError("");
      } catch (err) {
        showError(`上传 ${file.name || "文件"} 失败：${describeError(err)}`);
        onError?.(err);
      } finally {
        busy -= 1;
        paintAttachments();
      }
    }
  }

  async function send() {
    const typed = input.value.trim();
    if (!typed && attachments.length === 0) return;
    if (busy > 0) {
      showError("还有文件在上传，等它完成再发送");
      return;
    }
    // The kernel requires some text; a message that is only files says which ones.
    const text = typed || `附件：${attachments.map((a) => a.name || a.path).join("、")}`;
    sendButton.disabled = true;
    let thread = getThread ? getThread() : "thread-1";
    // Creating the conversation switches to it, which sets the recipients to that
    // conversation's default; what the user picked on the start page must stay (T-050).
    const chosen = picked;
    const fields = sendFields(typed, chosen);
    if (!thread && resolveThread) {
      try {
        thread = await resolveThread(text);
        picked = chosen;
        paintChips();
      } catch (err) {
        showError(`新建对话失败：${describeError(err)}`);
        onError?.(err);
        sendButton.disabled = false;
        return;
      }
    }
    const message = {
      text,
      thread,
      mentions: fields.mentions,
      both: fields.both,
      attachments: attachments.map((a) => a.path),
    };
    // ChatMessageBody has no mission field (the chat belongs to the project) and refuses extras.
    try {
      await api.sendChat(message);
      input.value = "";
      autoGrow();
      hint = "";
      paintChips();
      attachments = [];
      showError("");
      paintAttachments();
      onSent?.();
    } catch (err) {
      showError(`发送失败：${describeError(err)}`);
      onError?.(err);
    } finally {
      sendButton.disabled = false;
      input.focus();
    }
  }

  for (const [member, chip] of Object.entries(chips)) {
    chip.addEventListener("click", () => clickChip(member));
  }
  bothChip.addEventListener("click", () => clickChip("both"));
  sendButton.addEventListener("click", () => (answering.length ? stopAnswering() : send()));
  input.addEventListener("input", () => {
    autoGrow();
    updateMention();
    hint = "";
    paintChips();
  });
  input.addEventListener("blur", () => closeMention());
  input.addEventListener("keydown", (event) => {
    if (mention && !event.isComposing) {
      if (event.key === "ArrowDown" || event.key === "ArrowUp") {
        event.preventDefault();
        const n = mention.options.length;
        mention.active = (mention.active + (event.key === "ArrowDown" ? 1 : n - 1)) % n;
        paintMention();
        return;
      }
      if (event.key === "Enter" || event.key === "Tab") {
        event.preventDefault();
        chooseMention(mention.options[mention.active]);
        return;
      }
      if (event.key === "Escape") {
        event.preventDefault();
        event.stopPropagation();
        closeMention();
        return;
      }
    }
    if (
      (event.key === "Backspace" || event.key === "Delete") &&
      !event.isComposing &&
      !event.ctrlKey &&
      !event.metaKey &&
      !event.altKey &&
      deleteMention(event)
    ) {
      return;
    }
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing && event.keyCode !== 229) {
      event.preventDefault();
      send();
    }
  });
  $("upload-btn").addEventListener("click", () => fileInput.click());
  fileInput.addEventListener("change", () => {
    const files = [...fileInput.files];
    fileInput.value = "";
    uploadFiles(files);
  });
  input.addEventListener("paste", (event) => {
    const files = [...(event.clipboardData?.files || [])];
    if (files.length) {
      event.preventDefault();
      uploadFiles(files);
    }
  });
  const dropZone = $("chat");
  dropZone.addEventListener("dragover", (event) => {
    if (event.dataTransfer?.types?.includes("Files")) {
      event.preventDefault();
      dropZone.classList.add("dragging");
    }
  });
  dropZone.addEventListener("dragleave", (event) => {
    if (event.target === dropZone) dropZone.classList.remove("dragging");
  });
  dropZone.addEventListener("drop", (event) => {
    dropZone.classList.remove("dragging");
    const files = [...(event.dataTransfer?.files || [])];
    if (files.length) {
      event.preventDefault();
      uploadFiles(files);
    }
  });

  paintChips();
  paintAttachments();
  paintSendButton();
  showError("");
  return {
    /** The brains answering in the conversation on screen; any of them turns "发送" into "停止". */
    setAnswering(members) {
      const next = [...(members || [])];
      if (next.join() === answering.join()) return;
      answering = next;
      paintSendButton();
    },
    /** Set who the next message goes to (a non-empty list of brains). */
    setRecipients(members, blind = true) {
      picked = recipientState(members, blind);
      paintChips();
    },
    /** The order "both answer" picks: the configuration's sequential order (T-075). */
    setDefaultOrder(order) {
      const known = (order || []).filter((m) => BRAINS.includes(m));
      defaultOrder = known.length ? known : BRAINS;
    },
    /** Put text in the input (used by "ask a question" on approval cards). */
    prefill(text) {
      input.value = text;
      autoGrow();
      paintChips();
      input.focus();
    },
  };
}

/** Render the details of the system reports that were never opened, so a search finds them. */
export function fillReportDetails(container) {
  for (const detail of container.querySelectorAll(".report-detail")) detail.fill?.();
}
