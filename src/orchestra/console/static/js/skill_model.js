// What the console says about the project's Orchestra skills (T-084). Pure: a view of
// `GET /skills/status` in, the notice to show (or null) out.

export const INSTALL_HINT =
  "会在项目里写入 .agents/skills 和 .claude/skills 下的 Orchestra skill 文件（被 git 跟踪时会出现改动），不动其他文件。";

/** The notice for a skill status view; `null` when nothing is to be said (current, or unknown). */
export function skillNotice(view) {
  if (!view || typeof view !== "object") return null;
  if (view.state === "missing") {
    return {
      text: "这个项目还没有安装指挥手册（skill）。托管的大脑每轮只带精简说明，完整的指挥规则装进项目后它们才读得到。",
      button: "安装指挥手册",
      hint: INSTALL_HINT,
    };
  }
  if (view.state === "outdated") {
    const gaps = Array.isArray(view.files) ? view.files.filter((f) => f.state !== "current").length : 0;
    const what = gaps > 0 ? `（${gaps} 个文件需要更新）` : "";
    return {
      text: `项目里的指挥手册（skill）是旧版或不完整${what}，托管的大脑读到的规则可能过时。`,
      button: "更新指挥手册",
      hint: INSTALL_HINT,
    };
  }
  return null;
}
