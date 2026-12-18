// The event stream: a fetch-based SSE reader (so the token goes in a header) that reconnects
// after a drop and resumes from the last seq it handled.

import { headers, streamUrl, failureOf } from "./api.js";
import { createSseParser } from "./sse.js";

const IDLE_LIMIT_MS = 60000;
const BACKOFF_MS = [500, 1000, 2000, 4000, 8000];

/**
 * Run the stream until `stop()`.
 * - `getAfter()`: the seq to resume from;
 * - `onEvent(envelope)`: each parsed event envelope, in arrival order (the caller de-duplicates);
 * - `onState("connecting" | "open" | "down", info)`: transport state changes;
 * - `onPing()`: a keep-alive comment arrived.
 */
export function startStream({ getAfter, getThread = () => null, onEvent, onState, onPing }) {
  let stopped = false;
  let controller = null;

  async function readOnce() {
    controller = new AbortController();
    const idle = { timer: null };
    const arm = () => {
      clearTimeout(idle.timer);
      idle.timer = setTimeout(() => controller.abort(), IDLE_LIMIT_MS);
    };
    onState("connecting", {});
    try {
      arm();
      const response = await fetch(streamUrl(getAfter(), getThread()), {
        headers: headers({ Accept: "text/event-stream" }),
        signal: controller.signal,
        cache: "no-store",
      });
      if (!response.ok || !response.body) {
        throw await failureOf(response);
      }
      onState("open", {});
      const reader = response.body.getReader();
      const decoder = new TextDecoder("utf-8");
      const parser = createSseParser();
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        arm();
        for (const frame of parser.push(decoder.decode(value, { stream: true }))) {
          if (frame.comment !== undefined) {
            onPing();
            continue;
          }
          let envelope;
          try {
            envelope = JSON.parse(frame.data);
          } catch {
            continue; // a frame we cannot read is skipped, not fatal
          }
          if (envelope && typeof envelope === "object") onEvent(envelope);
        }
      }
    } finally {
      clearTimeout(idle.timer);
    }
  }

  async function loop() {
    let attempt = 0;
    while (!stopped) {
      const before = getAfter();
      let failure = null;
      try {
        await readOnce();
      } catch (err) {
        failure = err;
      }
      if (stopped) break;
      if (getAfter() > before) attempt = 0;
      onState("down", { error: failure });
      const delay = BACKOFF_MS[Math.min(attempt, BACKOFF_MS.length - 1)];
      attempt += 1;
      await new Promise((resolve) => setTimeout(resolve, delay));
    }
  }

  loop();
  return {
    stop() {
      stopped = true;
      if (controller) controller.abort();
    },
  };
}
