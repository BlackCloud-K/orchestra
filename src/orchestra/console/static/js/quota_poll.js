// Pure quota polling scheduler: refreshes every 60s, coalesces in-flight refreshes,
// and restarts the 60s countdown after any manual or scheduled refresh completes.

export const QUOTA_REFRESH_MS = 60000;

export function createQuotaPoller({
  refresh,
  setTimeoutFn = setTimeout,
  clearTimeoutFn = clearTimeout,
  intervalMs = QUOTA_REFRESH_MS,
}) {
  let timer = null;
  let inFlight = false;
  let started = false;

  function schedule() {
    if (!started) return;
    if (timer !== null) {
      clearTimeoutFn(timer);
      timer = null;
    }
    timer = setTimeoutFn(() => {
      timer = null;
      void trigger();
    }, intervalMs);
  }

  async function trigger() {
    if (inFlight) return;
    if (timer !== null) {
      clearTimeoutFn(timer);
      timer = null;
    }
    inFlight = true;
    try {
      await refresh();
    } finally {
      inFlight = false;
      schedule();
    }
  }

  return {
    start({ immediate = false } = {}) {
      started = true;
      if (immediate) {
        void trigger();
      } else {
        schedule();
      }
    },
    stop() {
      started = false;
      if (timer !== null) {
        clearTimeoutFn(timer);
        timer = null;
      }
    },
    trigger,
    isRefreshing: () => inFlight,
  };
}
