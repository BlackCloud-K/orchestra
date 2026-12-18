import { onBeforeUnmount, onMounted, ref, type Ref } from "vue";

function pad(n: number): string {
  return String(n).padStart(2, "0");
}

/**
 * Format a message time in the browser's local zone, 24-hour clock.
 * Today: `14:05`; earlier this year: `12月3日 14:05`; earlier years: `2025年12月3日 14:05`.
 * `now` is a parameter so tests (and a midnight refresh) control it. Returns `null` when
 * `at` is empty or not a valid date, so callers can fall back to the round label.
 */
export function formatMessageTime(
  at: string | null | undefined,
  now: Date,
): string | null {
  if (!at) return null;
  const date = new Date(at);
  if (Number.isNaN(date.getTime())) return null;
  const clock = `${pad(date.getHours())}:${pad(date.getMinutes())}`;
  if (
    date.getFullYear() === now.getFullYear() &&
    date.getMonth() === now.getMonth() &&
    date.getDate() === now.getDate()
  ) {
    return clock;
  }
  const day = `${date.getMonth() + 1}月${date.getDate()}日`;
  if (date.getFullYear() === now.getFullYear()) return `${day} ${clock}`;
  return `${date.getFullYear()}年${day} ${clock}`;
}

/** The time label, or `第 N 轮` when the message has no time. */
export function messageTimeOrRound(
  at: string | null | undefined,
  round: number,
  now: Date,
): string {
  return formatMessageTime(at, now) ?? `第 ${round} 轮`;
}

/** A `now` that refreshes every minute, so "today" rolls over at midnight. */
export function useMinuteNow(): Ref<Date> {
  const now = ref(new Date());
  let timer: ReturnType<typeof setInterval> | null = null;
  onMounted(() => {
    now.value = new Date();
    timer = setInterval(() => {
      now.value = new Date();
    }, 60_000);
  });
  onBeforeUnmount(() => {
    if (timer !== null) clearInterval(timer);
  });
  return now;
}
