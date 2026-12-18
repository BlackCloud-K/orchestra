// Small persistent preferences (sort direction, filters, ranges) kept in localStorage. The
// storage is passed in so the logic runs under node; a blocked or missing storage just means the
// choice is not remembered. Never used for the access token.

const PREFIX = "orchestra.";

/** `storage` is anything with getItem/setItem (localStorage); `null` keeps nothing. */
export function createPrefs(storage) {
  return {
    /** The saved value if `allowed(value)` accepts it, else `fallback`. */
    get(key, fallback, allowed = () => true) {
      try {
        const raw = storage?.getItem(PREFIX + key);
        if (raw === null || raw === undefined) return fallback;
        const value = JSON.parse(raw);
        return allowed(value) ? value : fallback;
      } catch {
        return fallback;
      }
    },
    set(key, value) {
      try {
        storage?.setItem(PREFIX + key, JSON.stringify(value));
      } catch {
        // not remembered
      }
    },
  };
}

/** The page's localStorage, or `null` when the browser blocks it. */
export function browserStorage() {
  try {
    return window.localStorage;
  } catch {
    return null;
  }
}

const FLUSH_DELAY_MS = 400;
const LOAD_TIMEOUT_MS = 4000;

/** Every `orchestra.*` entry of `storage` as `{key: value}` (prefix removed, JSON parsed). */
export function readAll(storage) {
  const found = {};
  try {
    const length = storage?.length ?? 0;
    for (let i = 0; i < length; i += 1) {
      const name = storage.key(i);
      if (typeof name !== "string" || !name.startsWith(PREFIX)) continue;
      try {
        found[name.slice(PREFIX.length)] = JSON.parse(storage.getItem(name));
      } catch {
        // an unreadable entry is not carried over
      }
    }
  } catch {
    // storage cannot be listed
  }
  return found;
}

/**
 * Preferences kept by the kernel, so they survive a restart on another port (the browser's
 * localStorage belongs to one address). Same `get`/`set` as `createPrefs`; reads come from
 * memory, writes update memory and the local storage at once and reach the kernel after a short
 * pause, several at a time. `remote` is `{load(): Promise<{exists, values}>,
 * save({values, remove}): Promise}`. When the kernel cannot be reached the page falls back to
 * `createPrefs(local)`; when the kernel holds nothing yet, what `local` has is uploaded once.
 */
export async function createKernelPrefs(
  local,
  remote,
  { delay = FLUSH_DELAY_MS, timers = globalThis, loadMs = LOAD_TIMEOUT_MS } = {},
) {
  let loaded;
  let gaveUp = null;
  try {
    const slow = new Promise((_, reject) => {
      gaveUp = timers.setTimeout(() => reject(new Error("kernel preferences timed out")), loadMs);
    });
    loaded = await Promise.race([remote.load(), slow]);
  } catch {
    return createPrefs(local);
  } finally {
    if (gaveUp !== null) timers.clearTimeout(gaveUp);
  }
  const memory = loaded?.exists ? { ...loaded.values } : readAll(local);
  let pending = {};
  let timer = null;
  let sending = null;

  const send = async () => {
    if (sending) return sending;
    const values = pending;
    pending = {};
    if (Object.keys(values).length === 0) return undefined;
    sending = (async () => {
      try {
        await remote.save({ values, remove: [] });
      } catch {
        // keep for the next write; the page keeps working from memory and local storage
        pending = { ...values, ...pending };
      } finally {
        sending = null;
      }
    })();
    return sending;
  };
  const schedule = () => {
    if (timer !== null) return;
    timer = timers.setTimeout(() => {
      timer = null;
      send();
    }, delay);
  };

  if (!loaded?.exists && Object.keys(memory).length > 0) {
    pending = { ...memory };
    send();
  }

  const mirror = createPrefs(local);
  return {
    get(key, fallback, allowed = () => true) {
      if (!Object.hasOwn(memory, key)) return fallback;
      try {
        const value = JSON.parse(JSON.stringify(memory[key]));
        return allowed(value) ? value : fallback;
      } catch {
        return fallback;
      }
    },
    set(key, value) {
      try {
        memory[key] = JSON.parse(JSON.stringify(value));
      } catch {
        return;
      }
      pending[key] = memory[key];
      mirror.set(key, value);
      schedule();
    },
    /** Send what is waiting now (page hiding, tests); resolves when the kernel has answered. */
    async flush() {
      if (timer !== null) {
        timers.clearTimeout(timer);
        timer = null;
      }
      if (sending) await sending;
      await send();
    },
  };
}
