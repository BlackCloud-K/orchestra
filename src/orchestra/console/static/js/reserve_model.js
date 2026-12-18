// The "额度余量" setting (T-051): how much of each quota window is kept back. The kernel
// validates too (0 to 50); this keeps a bad value from being sent at all.

export const RESERVE_MIN = 0;
export const RESERVE_MAX = 50;

/** A reserve typed by the user as a number in range, or null when it is not one. */
export function parseReserve(text) {
  const raw = String(text ?? "").trim();
  if (!raw) return null;
  const value = Number(raw);
  if (!Number.isFinite(value) || value < RESERVE_MIN || value > RESERVE_MAX) return null;
  return value;
}

/** The two fields as a request body, or an error line saying what to fix. */
export function reserveRequest(fiveHourText, weeklyText) {
  const fiveHour = parseReserve(fiveHourText);
  const weekly = parseReserve(weeklyText);
  if (fiveHour === null || weekly === null) {
    const which = fiveHour === null ? "五小时" : "周";
    return { error: `${which}余量要填 ${RESERVE_MIN} 到 ${RESERVE_MAX} 之间的数字` };
  }
  return { five_hour: fiveHour, weekly };
}

/** One line for the button's tooltip and the panel: the values now in force. */
export function reserveSummary(view) {
  if (!view) return "额度余量: 读取中";
  const source = view.is_default ? "配置文件默认值" : "已调整";
  return `五小时 ${view.five_hour}%，周 ${view.weekly}%（${source}）`;
}
