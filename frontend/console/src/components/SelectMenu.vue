<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref, watch } from "vue";
import type { SelectOption } from "../utils/modelOptions";
import ConsoleIcon from "./ConsoleIcon.vue";

const props = defineProps<{
  modelValue: string;
  options: readonly SelectOption[];
  label: string;
  disabled?: boolean;
  id?: string;
}>();

const emit = defineEmits<{ "update:modelValue": [value: string] }>();

const rootRef = ref<HTMLElement | null>(null);
const open = ref(false);
const activeIndex = ref(0);
const uid = `select-${Math.random().toString(36).slice(2, 9)}`;
const listId = `${uid}-list`;

const selectedOption = computed(
  () => props.options.find((o) => o.value === props.modelValue) ?? props.options[0],
);

function optionId(index: number): string {
  return `${uid}-opt-${index}`;
}

function onDocumentPointerDown(event: Event): void {
  if (rootRef.value && event.target instanceof Node && !rootRef.value.contains(event.target)) {
    close();
  }
}

function openMenu(): void {
  if (props.disabled) return;
  const idx = props.options.findIndex((o) => o.value === props.modelValue);
  activeIndex.value = idx >= 0 ? idx : 0;
  open.value = true;
  document.addEventListener("pointerdown", onDocumentPointerDown, true);
  void nextTick(() => document.getElementById(optionId(activeIndex.value))?.scrollIntoView?.({ block: "nearest" }));
}

function close(): void {
  open.value = false;
  document.removeEventListener("pointerdown", onDocumentPointerDown, true);
}

function choose(index: number): void {
  const option = props.options[index];
  if (option) emit("update:modelValue", option.value);
  close();
}

function move(delta: number): void {
  const count = props.options.length;
  if (count === 0) return;
  activeIndex.value = (activeIndex.value + delta + count) % count;
  void nextTick(() => document.getElementById(optionId(activeIndex.value))?.scrollIntoView?.({ block: "nearest" }));
}

function onKeydown(event: KeyboardEvent): void {
  if (props.disabled) return;
  if (!open.value) {
    if (event.key === "ArrowDown" || event.key === "ArrowUp" || event.key === "Enter" || event.key === " ") {
      event.preventDefault();
      openMenu();
    }
    return;
  }
  switch (event.key) {
    case "ArrowDown":
      event.preventDefault();
      move(1);
      break;
    case "ArrowUp":
      event.preventDefault();
      move(-1);
      break;
    case "Home":
      event.preventDefault();
      activeIndex.value = 0;
      break;
    case "End":
      event.preventDefault();
      activeIndex.value = Math.max(props.options.length - 1, 0);
      break;
    case "Enter":
    case " ":
      event.preventDefault();
      choose(activeIndex.value);
      break;
    case "Escape":
      // Close only this menu; the surrounding popover or modal stays open.
      event.preventDefault();
      event.stopPropagation();
      close();
      break;
    case "Tab":
      close();
      break;
  }
}

watch(
  () => props.disabled,
  (disabled) => {
    if (disabled) close();
  },
);

onBeforeUnmount(close);
</script>

<template>
  <div ref="rootRef" class="select-menu">
    <button
      :id="id"
      type="button"
      class="select-trigger"
      role="combobox"
      aria-haspopup="listbox"
      :aria-expanded="open"
      :aria-controls="listId"
      :aria-label="label"
      :aria-activedescendant="open ? optionId(activeIndex) : undefined"
      :disabled="disabled"
      @click="open ? close() : openMenu()"
      @keydown="onKeydown"
    >
      <span class="select-value truncate">{{ selectedOption?.label ?? "" }}</span>
      <ConsoleIcon name="down" />
    </button>
    <ul v-if="open" :id="listId" class="select-list" role="listbox" :aria-label="label">
      <li
        v-for="(option, index) in options"
        :id="optionId(index)"
        :key="option.value"
        role="option"
        class="select-option"
        :class="{ active: index === activeIndex, chosen: option.value === modelValue }"
        :aria-selected="option.value === modelValue"
        :title="option.hint"
        @mousemove="activeIndex = index"
        @click="choose(index)"
      >
        <span class="truncate">{{ option.label }}</span>
        <ConsoleIcon v-if="option.value === modelValue" name="check" />
      </li>
    </ul>
  </div>
</template>
