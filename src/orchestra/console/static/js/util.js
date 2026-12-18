// Small DOM and formatting helpers shared by the console modules.

/** Build an element. Attributes: `class`, `text`, `on<event>` handlers, `dataset`, others as attributes. */
export function h(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === undefined || value === null || value === false) continue;
    if (key === "class") node.className = value;
    else if (key === "text") node.textContent = String(value);
    else if (key === "dataset") Object.assign(node.dataset, value);
    else if (key.startsWith("on") && typeof value === "function") {
      node.addEventListener(key.slice(2), value);
    } else if (value === true) node.setAttribute(key, "");
    else node.setAttribute(key, String(value));
  }
  append(node, children);
  return node;
}

/** Append strings (as text nodes), nodes and nested arrays; ignores null and false. */
export function append(parent, children) {
  for (const child of children) {
    if (child === null || child === undefined || child === false) continue;
    if (Array.isArray(child)) append(parent, child);
    else if (typeof child === "string" || typeof child === "number") {
      parent.appendChild(document.createTextNode(String(child)));
    } else parent.appendChild(child);
  }
}

/**
 * True while the user has text selected on the page (outside a text box). Repainting a panel
 * replaces its nodes, which drops the selection, so the console waits until it is released (T-047).
 */
export function selectionActive() {
  const sel = typeof getSelection === "function" ? getSelection() : null;
  if (!sel || sel.isCollapsed || sel.rangeCount === 0) return false;
  const tag = document.activeElement?.tagName;
  if (tag === "TEXTAREA" || tag === "INPUT") return false;
  return sel.toString().length > 0;
}

export function clear(node) {
  while (node.firstChild) node.removeChild(node.firstChild);
}

function pad(n) {
  return String(n).padStart(2, "0");
}

/** "HH:MM" in local time; empty for a missing or invalid value. */
export function clock(iso) {
  const d = parseDate(iso);
  return d ? `${pad(d.getHours())}:${pad(d.getMinutes())}` : "";
}

export function parseDate(iso) {
  if (!iso) return null;
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? null : d;
}

/** Reset time for the quota bars: "HH:MM" when it is today, else "MM-DD" (local time). */
export function resetText(iso, now = new Date()) {
  const d = parseDate(iso);
  if (!d) return "";
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  return sameDay ? `${clock(iso)} 重置` : `${pad(d.getMonth() + 1)}-${pad(d.getDate())} 重置`;
}

export function percent(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return 0;
  return Math.min(100, Math.max(0, n));
}

export function formatBytes(n) {
  const v = Number(n);
  if (!Number.isFinite(v)) return "";
  if (v < 1024) return `${v} B`;
  if (v < 1024 * 1024) return `${Math.round(v / 1024)} KB`;
  return `${(v / 1024 / 1024).toFixed(1)} MB`;
}

/** Last path segment of a project-relative path. */
export function baseName(path) {
  const parts = String(path || "").split(/[\/]/);
  return parts[parts.length - 1] || String(path || "");
}

export function isImagePath(path) {
  return /\.(png|jpe?g|gif|webp|bmp|svg)$/i.test(String(path || ""));
}

/** Text of an unknown value for display in an error line. */
export function describeError(err) {
  if (!err) return "未知错误";
  return err.message ? String(err.message) : String(err);
}

/** Coalesce rapid calls into one call `ms` later. */
export function debounce(fn, ms) {
  let timer = null;
  return (...args) => {
    if (timer !== null) clearTimeout(timer);
    timer = setTimeout(() => {
      timer = null;
      fn(...args);
    }, ms);
  };
}

/**
 * A copy of one of the page's inline icons (`<template id="icon-NAME">` in index.html), or an
 * empty span when the page has none (the node tests run without the page).
 */
export function icon(name, cls = "") {
  const tpl = typeof document !== "undefined" ? document.getElementById(`icon-${name}`) : null;
  const node = tpl?.content?.firstElementChild ? tpl.content.firstElementChild.cloneNode(true) : h("span", { class: "icon" });
  if (cls) node.classList.add(...cls.split(" ").filter(Boolean));
  return node;
}

/**
 * A copy of the beat loader (`<template id="beat-loader">`): a dot walking the logo's path. `size`
 * is "sm" (16px), "md" or "lg". Its color is the `color` of the place it sits in. Without the page
 * (node tests) an empty span stands in.
 */
export function beatLoader(size = "sm") {
  const tpl = typeof document !== "undefined" ? document.getElementById("beat-loader") : null;
  const node = tpl?.content?.firstElementChild ? tpl.content.firstElementChild.cloneNode(true) : h("span", { class: "beat-loader" });
  if (size !== "sm") node.classList.add(size);
  return node;
}
