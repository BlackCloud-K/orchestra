<script setup lang="ts">
export type IconName =
  | "left"
  | "edit"
  | "search"
  | "folder"
  | "plus"
  | "down"
  | "right"
  | "chat"
  | "gauge"
  | "gear"
  | "side"
  | "dots"
  | "x"
  | "turn"
  | "arrow"
  | "stop"
  | "sliders"
  | "branch"
  | "file"
  | "quote"
  | "sun"
  | "moon"
  | "alert"
  | "refresh"
  | "copy"
  | "check";

defineProps<{
  name: IconName;
  cls?: string;
}>();

const PATHS: Record<IconName, string> = {
  left: "M3 4H21V20H3ZM9 4V20",
  edit: "M13 4H5Q3 4 3 6V19Q3 21 5 21H18Q20 21 20 19V12M9 15L10 11L19 2L22 5L13 14Z",
  search: "M17 17L22 22M18 10.5A7.5 7.5 0 1 1 3 10.5A7.5 7.5 0 1 1 18 10.5",
  folder: "M2 7Q2 5 4 5H10L12 7H20Q22 7 22 9V18Q22 20 20 20H4Q2 20 2 18Z",
  plus: "M12 4V20M4 12H20",
  down: "M6 9L12 15L18 9",
  right: "M9 6L15 12L9 18",
  chat: "M5 4H19Q21 4 21 6V16Q21 18 19 18H10L4 21V6Q4 4 5 4Z",
  gauge: "M4 19A10 10 0 1 1 20 19ZM12 14L17 8M13 14A1 1 0 1 1 11 14A1 1 0 1 1 13 14",
  gear: "M9 3L10 1H14L15 4L18 5L21 5L23 9L21 11V14L22 16L20 19L17 19L15 21L14 23H10L9 20L6 19H3L1 15L3 13V10L2 8L4 5H7ZM16 12A4 4 0 1 1 8 12A4 4 0 1 1 16 12",
  side: "M3 4H21V20H3ZM15 4V20",
  dots: "M4 12h.6M12 12h.6M20 12h.6",
  x: "M6 6L18 18M18 6L6 18",
  turn: "M4 5H14M4 12H20M4 19H14M17 16L20 19L17 22",
  arrow: "M12 20V4M5 11L12 4L19 11",
  stop: "M7 7H17V17H7Z",
  sliders: "M3 7H9M13 7H21M3 17H14M18 17H21M9 4V10H13V4ZM14 14V20H18V14Z",
  branch:
    "M6 7V17M6 11C7 14 18 15 18 7M8 5A2 2 0 1 1 4 5A2 2 0 1 1 8 5M8 19A2 2 0 1 1 4 19A2 2 0 1 1 8 19M20 5A2 2 0 1 1 16 5A2 2 0 1 1 20 5",
  file: "M5 2H14L20 8V22H5ZM14 2V8H20M9 13H16M9 17H14",
  quote: "M4 6H10V13L6 18M14 6H20V13L16 18",
  sun: "M12 2V4M12 20V22M4.9 4.9L6.3 6.3M17.7 17.7L19.1 19.1M2 12H4M20 12H22M4.9 19.1L6.3 17.7M17.7 6.3L19.1 4.9M16 12A4 4 0 1 1 8 12A4 4 0 1 1 16 12",
  moon: "M21 13A9 9 0 1 1 11 3A7 7 0 0 0 21 13Z",
  alert: "M12 3L21 19H3ZM12 9V13M12 16.5V17",
  copy: "M9 9H20V21H9ZM5 15H4V3H15V4",
  check: "M5 12L10 17L19 7",
  refresh: "M20 11A8 8 0 0 0 5.6 6.4L3 9M3 4V9H8M4 13A8 8 0 0 0 18.4 17.6L21 15M21 20V15H16",
};
</script>

<template>
  <svg
    viewBox="0 0 24 24"
    stroke="currentColor"
    stroke-width="1.7"
    fill="none"
    stroke-linecap="round"
    stroke-linejoin="round"
    :class="cls"
    aria-hidden="true"
  >
    <path :d="PATHS[name]" />
  </svg>
</template>
