import { ref, watch } from "vue";
import type { ConsoleTheme } from "../types/console";

const PREFS_PREFIX = "orchestra.v2.";
const THEME_KEY = `${PREFS_PREFIX}theme`;
const SIDE_KEY = `${PREFS_PREFIX}showSide`;
const NAV_KEY = `${PREFS_PREFIX}hideNav`;
const COLLAPSED_PROJECTS_KEY = `${PREFS_PREFIX}collapsedProjects`;
const COLLAPSED_MESSAGES_KEY = `${PREFS_PREFIX}collapsedMessages`;

function safeGetStorage(key: string): string | null {
  try {
    return window.localStorage.getItem(key);
  } catch {
    return null;
  }
}

function safeSetStorage(key: string, value: string): void {
  try {
    window.localStorage.setItem(key, value);
  } catch {
    // Ignore storage errors in restricted environments
  }
}

function parseBoolean(raw: string | null, fallback: boolean): boolean {
  if (raw === "true") return true;
  if (raw === "false") return false;
  return fallback;
}

function parseTheme(raw: string | null): ConsoleTheme {
  if (raw === "porcelain" || raw === "warm") {
    return raw;
  }
  return "warm";
}

function parseStringSet(raw: string | null): Set<string> {
  if (!raw) return new Set();
  try {
    const parsed: unknown = JSON.parse(raw);
    if (Array.isArray(parsed)) {
      return new Set(parsed.filter((item): item is string => typeof item === "string"));
    }
  } catch {
    // Ignore malformed JSON
  }
  return new Set();
}

export function applyThemeToDocument(theme: ConsoleTheme): void {
  if (typeof document !== "undefined" && document.documentElement) {
    document.documentElement.setAttribute("data-console-theme", theme);
  }
}

export function usePrefs() {
  const theme = ref<ConsoleTheme>(parseTheme(safeGetStorage(THEME_KEY)));
  // Right panel is collapsed by default per PCH-13 / W8 spec
  const showSide = ref<boolean>(parseBoolean(safeGetStorage(SIDE_KEY), false));
  const hideNav = ref<boolean>(parseBoolean(safeGetStorage(NAV_KEY), false));
  const collapsedProjects = ref<Set<string>>(
    parseStringSet(safeGetStorage(COLLAPSED_PROJECTS_KEY)),
  );
  const collapsedMessages = ref<Set<string>>(
    parseStringSet(safeGetStorage(COLLAPSED_MESSAGES_KEY)),
  );

  applyThemeToDocument(theme.value);

  watch(theme, (val) => {
    applyThemeToDocument(val);
    safeSetStorage(THEME_KEY, val);
  });

  watch(showSide, (val) => {
    safeSetStorage(SIDE_KEY, String(val));
  });

  watch(hideNav, (val) => {
    safeSetStorage(NAV_KEY, String(val));
  });

  watch(
    collapsedProjects,
    (val) => {
      safeSetStorage(COLLAPSED_PROJECTS_KEY, JSON.stringify([...val]));
    },
    { deep: true },
  );

  watch(
    collapsedMessages,
    (val) => {
      safeSetStorage(COLLAPSED_MESSAGES_KEY, JSON.stringify([...val]));
    },
    { deep: true },
  );

  function setTheme(next: ConsoleTheme): void {
    theme.value = next;
  }

  function toggleTheme(): void {
    theme.value = theme.value === "warm" ? "porcelain" : "warm";
  }

  function setShowSide(next: boolean): void {
    showSide.value = next;
  }

  function toggleSide(): void {
    showSide.value = !showSide.value;
  }

  function toggleNav(): void {
    hideNav.value = !hideNav.value;
  }

  function toggleProjectCollapsed(projectId: string): void {
    const next = new Set(collapsedProjects.value);
    if (next.has(projectId)) {
      next.delete(projectId);
    } else {
      next.add(projectId);
    }
    collapsedProjects.value = next;
  }

  function setMessageCollapsed(messageId: string, collapsed: boolean): void {
    const next = new Set(collapsedMessages.value);
    if (collapsed) {
      next.add(messageId);
    } else {
      next.delete(messageId);
    }
    collapsedMessages.value = next;
  }

  return {
    theme,
    showSide,
    hideNav,
    collapsedProjects,
    collapsedMessages,
    setTheme,
    toggleTheme,
    setShowSide,
    toggleSide,
    toggleNav,
    toggleProjectCollapsed,
    setMessageCollapsed,
  };
}
