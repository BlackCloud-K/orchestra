// A minimal observable state store. State is replaced, never mutated in place: `set` merges a
// patch into a new top-level object, so subscribers can compare references of sub-trees.

export function createStore(initial) {
  let state = initial;
  const listeners = new Set();
  return {
    get() {
      return state;
    },
    set(patch) {
      const next = typeof patch === "function" ? patch(state) : patch;
      state = { ...state, ...next };
      for (const fn of [...listeners]) {
        try {
          fn(state);
        } catch (err) {
          console.error("store subscriber failed", err);
        }
      }
    },
    subscribe(fn) {
      listeners.add(fn);
      return () => listeners.delete(fn);
    },
  };
}
