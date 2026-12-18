// The "I'm away" switch beside 额度余量 in the composer (T-079): what it says and does for a given presence.

/**
 * `{label, title, active, disabled, away}` for the switch. `presence` is `status.presence`:
 * `{present, away_reason, away_switch}`. While an unattended run is active the user counts as
 * away whatever the switch says, so the switch only shows that.
 */
export function awaySwitch(presence) {
  const p = presence || { present: true, away_reason: null, away_switch: false };
  if (p.present) {
    return {
      label: "我先离开",
      title: "你不在时，大脑要的敏感操作不再等你，记进待确认清单，大脑去做别的",
      active: false,
      disabled: false,
      away: true, // clicking says "away"
    };
  }
  if (p.away_reason === "无人值守" && !p.away_switch) {
    return {
      label: "已离开 · 无人值守",
      title: "无人值守运行期间自动算你不在；运行结束后恢复在场",
      active: true,
      disabled: true,
      away: false,
    };
  }
  return {
    label: "我回来了",
    title: "恢复在场：大脑要的敏感操作会重新弹给你确认。离开期间照样可以发消息，不会自动恢复",
    active: true,
    disabled: false,
    away: false, // clicking says "back"
  };
}
