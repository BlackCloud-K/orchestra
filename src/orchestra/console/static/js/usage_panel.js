// The "本项目消耗" page: per-vendor stacked bars from `GET /usage` (QTA-09).

import { h, clear } from "./util.js";
import { RANGES, VENDOR_NAMES, barLayout, chatNote, colorOrder, windowNote } from "./usage_model.js";

const HEADLINE_TITLE = "按账户额度读数换算的估算值";

export function renderRanges(box, current, onPick) {
  clear(box);
  for (const r of RANGES) {
    box.appendChild(
      h("button", {
        type: "button",
        class: `chip${r.key === current ? " on" : ""}`,
        "aria-pressed": r.key === current ? "true" : "false",
        text: r.label,
        onclick: () => onPick(r.key),
      }),
    );
  }
}

/** `view` is a UsageView (or null while loading); `selectedMission` switches the bar to tasks. */
export function renderUsage(body, view, selectedMission) {
  clear(body);
  if (!view) {
    body.appendChild(h("div", { class: "muted small", text: "读取中…" }));
    return;
  }
  const order = colorOrder(view);
  for (const vendor of view.vendors) {
    const layout = barLayout(vendor, order);
    const stack = h("div", { class: "stack" });
    for (const item of layout.items) {
      stack.appendChild(h("span", { style: `width:${item.width}%;background:${item.color}`, title: item.title }));
    }
    const legend = h("div", { class: "legend" });
    for (const item of layout.items) {
      legend.appendChild(h("span", { title: item.title }, h("i", { style: `background:${item.color}` }), item.label));
    }
    const block = h(
      "div",
      { class: "usage-vendor" },
      h("div", { class: "bar-label" }, h("span", { text: VENDOR_NAMES[vendor.vendor] || vendor.vendor }), h("span", { text: layout.headline, title: layout.headline.includes("≈") ? HEADLINE_TITLE : "" })),
      stack,
      legend,
    );
    const note = windowNote(vendor, view.range);
    if (note) block.appendChild(h("div", { class: "usage-note", text: note }));
    if (selectedMission && vendor.top_tasks?.length) {
      block.appendChild(
        h(
          "div",
          { class: "small muted" },
          "用得最多的工单：",
          vendor.top_tasks.map((t) => h("div", { title: `${t.tokens.toLocaleString("en-US")} token` }, `${t.task} ${t.title} · ${t.quota_pct === null || t.quota_pct === undefined ? "未统计" : `≈${t.quota_pct.toFixed(1)}%`}`)),
        ),
      );
    }
    body.appendChild(block);
  }
  const chat = chatNote(view);
  if (chat) body.appendChild(h("div", { class: "usage-note", text: chat }));
}
