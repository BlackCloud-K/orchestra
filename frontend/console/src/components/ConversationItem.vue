<script setup lang="ts">
import { nextTick, onBeforeUnmount, ref } from "vue";
import type { ConversationActions, ConversationSummary } from "../types/console";
import ConsoleIcon from "./ConsoleIcon.vue";

const props = defineProps<{
  conversation: ConversationSummary;
  selected: boolean;
  /** Without actions the row has no "..." menu. */
  actions?: ConversationActions;
  /** Standalone conversations show a chat icon; project ones do not. */
  withIcon?: boolean;
}>();

const emit = defineEmits<{ select: [conversationId: string] }>();

type Mode = "idle" | "rename" | "confirm-delete";
type Busy = "rename" | "suggest" | "delete" | null;

const rootRef = ref<HTMLElement | null>(null);
const inputRef = ref<HTMLInputElement | null>(null);
const menuButtonRef = ref<HTMLButtonElement | null>(null);
const menuOpen = ref(false);
const mode = ref<Mode>("idle");
const busy = ref<Busy>(null);
const draft = ref("");
const note = ref("");

function displayTitle(): string {
  return props.conversation.title || "未命名对话";
}

function onDocumentPointerDown(event: Event): void {
  if (rootRef.value && event.target instanceof Node && !rootRef.value.contains(event.target)) {
    closeMenu();
    if (mode.value !== "idle" && busy.value === null) endEdit();
  }
}

function closeMenu(): void {
  menuOpen.value = false;
  if (mode.value === "idle") document.removeEventListener("pointerdown", onDocumentPointerDown, true);
}

function listenOutside(): void {
  document.addEventListener("pointerdown", onDocumentPointerDown, true);
}

function menuItems(): HTMLElement[] {
  return Array.from(rootRef.value?.querySelectorAll<HTMLElement>('[role="menuitem"]') ?? []);
}

function toggleMenu(): void {
  if (menuOpen.value) {
    closeMenu();
    return;
  }
  note.value = "";
  mode.value = "idle";
  menuOpen.value = true;
  listenOutside();
  void nextTick(() => menuItems()[0]?.focus());
}

function onMenuKeydown(event: KeyboardEvent): void {
  if (event.key === "Escape") {
    event.preventDefault();
    event.stopPropagation();
    closeMenu();
    menuButtonRef.value?.focus();
    return;
  }
  if (event.key !== "ArrowDown" && event.key !== "ArrowUp") return;
  event.preventDefault();
  const items = menuItems();
  if (items.length === 0) return;
  const at = items.indexOf(document.activeElement as HTMLElement);
  const step = event.key === "ArrowDown" ? 1 : -1;
  items[(at + step + items.length) % items.length]?.focus();
}

function startRename(): void {
  closeMenu();
  mode.value = "rename";
  draft.value = props.conversation.title ?? "";
  note.value = "";
  listenOutside();
  void nextTick(() => {
    inputRef.value?.focus();
    inputRef.value?.select();
  });
}

function endEdit(): void {
  mode.value = "idle";
  document.removeEventListener("pointerdown", onDocumentPointerDown, true);
}

function cancelRename(): void {
  endEdit();
  void nextTick(() => menuButtonRef.value?.focus());
}

async function commitRename(event: KeyboardEvent): Promise<void> {
  // The Enter that picks an IME candidate must not save the title.
  if (event.isComposing || event.keyCode === 229) return;
  event.preventDefault();
  const next = draft.value.trim();
  if (!props.actions || !next || next === (props.conversation.title ?? "")) {
    cancelRename();
    return;
  }
  busy.value = "rename";
  const failure = await props.actions.rename(props.conversation.id, next);
  busy.value = null;
  if (failure) {
    note.value = failure;
    return;
  }
  cancelRename();
}

async function suggestTitle(): Promise<void> {
  if (!props.actions) return;
  closeMenu();
  note.value = "";
  busy.value = "suggest";
  const failure = await props.actions.suggestTitle(props.conversation.id);
  busy.value = null;
  if (failure) note.value = failure;
}

function askDelete(): void {
  closeMenu();
  note.value = "";
  mode.value = "confirm-delete";
  listenOutside();
}

async function confirmDelete(): Promise<void> {
  if (!props.actions) return;
  busy.value = "delete";
  const failure = await props.actions.remove(props.conversation.id);
  busy.value = null;
  if (failure) {
    note.value = failure;
    endEdit();
    return;
  }
  endEdit();
}

function onConfirmKeydown(event: KeyboardEvent): void {
  if (event.key !== "Escape") return;
  event.preventDefault();
  event.stopPropagation();
  endEdit();
  void nextTick(() => menuButtonRef.value?.focus());
}

onBeforeUnmount(() => {
  document.removeEventListener("pointerdown", onDocumentPointerDown, true);
});
</script>

<template>
  <div
    ref="rootRef"
    class="conv-item"
    :class="{ 'menu-open': menuOpen || mode !== 'idle' }"
    :data-conversation-id="conversation.id"
  >
    <input
      v-if="mode === 'rename'"
      ref="inputRef"
      v-model="draft"
      type="text"
      class="conv-rename"
      aria-label="对话名称"
      :disabled="busy === 'rename'"
      @keydown.enter="commitRename"
      @keydown.esc.prevent.stop="cancelRename"
    />
    <template v-else>
      <button
        type="button"
        class="wide"
        :class="{ selected }"
        @click="emit('select', conversation.id)"
      >
        <ConsoleIcon v-if="withIcon" name="chat" />
        <span class="truncate">{{ displayTitle() }}</span>
        <span class="fill" />
        <i v-if="conversation.busy" class="dot" title="生成中" />
      </button>
      <button
        v-if="actions"
        ref="menuButtonRef"
        type="button"
        class="conv-menu-btn"
        aria-haspopup="menu"
        :aria-expanded="menuOpen"
        :aria-label="`${displayTitle()} 的菜单`"
        title="更多"
        @click.stop="toggleMenu"
      >
        ⋯
      </button>
    </template>

    <div v-if="menuOpen" class="conv-menu" role="menu" aria-label="对话菜单" @keydown="onMenuKeydown">
      <button type="button" role="menuitem" @click="startRename">重命名</button>
      <button type="button" role="menuitem" @click="suggestTitle">AI 命名</button>
      <button type="button" role="menuitem" class="danger" @click="askDelete">删除</button>
    </div>

    <div
      v-if="mode === 'confirm-delete'"
      class="conv-confirm"
      role="alertdialog"
      aria-label="确认删除对话"
      @keydown="onConfirmKeydown"
    >
      <span>删除「{{ displayTitle() }}」？删除后它会从列表中隐藏。</span>
      <span class="row" style="gap: 8px; justify-content: flex-end">
        <button type="button" class="pill-btn" :disabled="busy === 'delete'" @click="endEdit">
          取消
        </button>
        <button
          type="button"
          class="pill-btn danger"
          :disabled="busy === 'delete'"
          @click="confirmDelete"
        >
          {{ busy === "delete" ? "删除中…" : "确认删除" }}
        </button>
      </span>
    </div>

    <div v-if="busy === 'suggest'" class="conv-note" role="status">AI 命名中…</div>
    <div v-if="note" class="conv-note error" role="alert">
      <span>{{ note }}</span>
      <button type="button" class="conv-note-close" aria-label="关闭提示" @click="note = ''">
        ×
      </button>
    </div>
  </div>
</template>
