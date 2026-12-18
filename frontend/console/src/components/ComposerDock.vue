<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type {
  ComposerSubmitPayload,
  MemberPatchPayload,
  MemberView,
  ModelDirectoryView,
  PendingAttachment,
  Quote,
  RoundMode,
  SteerNotice,
} from "../types/console";
import {
  compactFileName,
  filesFromTransfer,
  isImageName,
  transferHasFiles,
} from "../utils/attachments";
import { defaultSelection, recipientsFromOrder, resolveOrder } from "../utils/recipients";
import { memberDisplayName, steerResultText } from "../utils/timeline";
import ConsoleIcon from "./ConsoleIcon.vue";
import RecipientChips from "./RecipientChips.vue";
import UploadImage from "./UploadImage.vue";

const props = defineProps<{
  members: readonly MemberView[];
  busy: boolean;
  disabled?: boolean;
  sending?: boolean;
  externalDraftText?: string;
  externalRecipients?: readonly string[] | null;
  externalOrder?: readonly string[] | null;
  externalMode?: Exclude<RoundMode, "single">;
  pendingQuotes: readonly Quote[];
  pendingAttachments: readonly (string | PendingAttachment)[];
  fetchImageBlob?: (path: string) => Promise<Blob>;
  steerNotice?: SteerNotice | null;
  modelDirectory?: ModelDirectoryView | null;
  attachmentError?: string | null;
  uploadingCount?: number;
  /** Label for a quoted message's time; without it the quote shows its round. */
  quoteTime?: (quote: Quote) => string;
  /** The member a quoted delegation notice belongs to (T-186), or null for any other message. */
  noticeOwner?: (quote: Quote) => string | null;
}>();

const emit = defineEmits<{
  submit: [payload: ComposerSubmitPayload];
  stopAll: [];
  attach: [];
  uploadFiles: [files: FileList | File[]];
  removeQuote: [index: number];
  removeAttachment: [index: number];
  dismissSteer: [];
  dismissAttachmentError: [];
  addMember: [];
  updateMember: [payload: MemberPatchPayload];
  updateDraftText: [value: string];
  updateRecipients: [recipients: string[]];
  updateOrder: [order: string[]];
  updateMode: [mode: Exclude<RoundMode, "single">];
}>();

const localText = ref("");
const localSelected = ref<string[] | null>(null);
const localOrder = ref<string[] | null>(null);
const localMultiMode = ref<Exclude<RoundMode, "single">>("ordered");
const fileInputRef = ref<HTMLInputElement | null>(null);
const fileDragDepth = ref(0);

const text = computed<string>({
  get: () => props.externalDraftText ?? localText.value,
  set: (val) => {
    if (props.externalDraftText !== undefined) {
      emit("updateDraftText", val);
    } else {
      localText.value = val;
    }
  },
});

/** Members that may be addressed: a removed one stays in ``members`` for names only. */
const selectable = computed(() => props.members.filter((m) => !m.removed));
const validIds = computed(() => new Set(selectable.value.map((m) => m.id)));

/** Selected recipients in speaking order. A new conversation addresses only its first member. */
const selectedOrder = computed<string[]>(() => {
  const stored =
    props.externalRecipients !== undefined ? props.externalRecipients : localSelected.value;
  if (stored === null) return defaultSelection(props.members);
  return stored.filter((id) => validIds.value.has(id));
});

const displayOrder = computed<string[]>(() =>
  resolveOrder(
    props.members,
    props.externalOrder !== undefined ? props.externalOrder : localOrder.value,
    selectedOrder.value,
  ),
);

function applyChange(value: { order: string[]; selected: string[] }): void {
  const recipients = recipientsFromOrder(value.order, value.selected);
  if (props.externalRecipients !== undefined) {
    emit("updateOrder", value.order);
    emit("updateRecipients", recipients);
  } else {
    localOrder.value = value.order;
    localSelected.value = recipients;
  }
}

watch(
  () => props.members,
  () => {
    // Drop stale ids once members change, but never invent a selection the user cleared.
    if (props.externalRecipients === undefined && localSelected.value) {
      localSelected.value = localSelected.value.filter((id) => validIds.value.has(id));
    }
  },
);

const multiMode = computed<Exclude<RoundMode, "single">>({
  get: () => props.externalMode ?? localMultiMode.value,
  set: (val) => {
    if (props.externalMode !== undefined) {
      emit("updateMode", val);
    } else {
      localMultiMode.value = val;
    }
  },
});

const effectiveMode = computed<RoundMode>(() =>
  selectedOrder.value.length <= 1 ? "single" : multiMode.value,
);

const normalizedAttachments = computed<PendingAttachment[]>(() =>
  props.pendingAttachments.map((item) =>
    typeof item === "string" ? { id: item, name: item } : item,
  ),
);

const canSubmit = computed(
  () =>
    !props.disabled &&
    !props.sending &&
    text.value.trim().length > 0 &&
    selectedOrder.value.length > 0,
);

function uploadList(files: File[]): void {
  if (props.disabled || files.length === 0) return;
  emit("uploadFiles", files);
}

function handleAttachClick(): void {
  emit("attach");
  fileInputRef.value?.click();
}

function handleFileChange(event: Event): void {
  const input = event.target as HTMLInputElement;
  if (input.files && input.files.length > 0) {
    emit("uploadFiles", input.files);
    input.value = "";
  }
}

function handleDragEnter(event: DragEvent): void {
  if (!transferHasFiles(event.dataTransfer)) return;
  event.preventDefault();
  fileDragDepth.value += 1;
}

function handleDragOver(event: DragEvent): void {
  if (!transferHasFiles(event.dataTransfer)) return;
  event.preventDefault();
  if (event.dataTransfer) event.dataTransfer.dropEffect = props.disabled ? "none" : "copy";
}

function handleDragLeave(event: DragEvent): void {
  if (!transferHasFiles(event.dataTransfer)) return;
  fileDragDepth.value = Math.max(fileDragDepth.value - 1, 0);
}

function handleDrop(event: DragEvent): void {
  if (!transferHasFiles(event.dataTransfer)) return;
  event.preventDefault();
  fileDragDepth.value = 0;
  uploadList(filesFromTransfer(event.dataTransfer));
}

function handlePaste(event: ClipboardEvent): void {
  const files = filesFromTransfer(event.clipboardData);
  if (files.length === 0) return;
  // Pasting a copied file or screenshot attaches it instead of inserting its name as text.
  event.preventDefault();
  uploadList(files);
}

/** Members other than a quoted delegation notice's owner who would get the notice in full. */
const noticeReaders = computed<string[]>(() => {
  const owners = new Set<string>();
  for (const q of props.pendingQuotes) {
    const owner = props.noticeOwner?.(q);
    if (owner) owners.add(owner);
  }
  if (owners.size === 0) return [];
  return selectedOrder.value.filter((id) => owners.size > 1 || !owners.has(id));
});

function handleSubmit(): void {
  if (!canSubmit.value) return;
  emit("submit", {
    text: text.value.trim(),
    recipients: [...selectedOrder.value],
    mode: effectiveMode.value,
    quotes: [...props.pendingQuotes],
    attachments: normalizedAttachments.value.map((a) => a.id),
  });
  if (props.externalDraftText === undefined) {
    localText.value = "";
  }
}

function handleTextareaKeydown(event: KeyboardEvent): void {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    handleSubmit();
  }
}
</script>

<template>
  <div class="col dock">
    <div
      v-if="steerNotice"
      class="steer-banner"
      :class="steerNotice.steer === 'unknown' ? 'warn' : 'info'"
      role="status"
    >
      <span>
        <template v-if="steerNotice.duplicate">
          已识别重复提交，返回原发送结果（第 {{ steerNotice.round }} 轮）
        </template>
        <template v-else-if="steerNotice.steer">
          追加消息：{{ steerResultText(steerNotice.steer) }}（第 {{ steerNotice.round }} 轮）
        </template>
      </span>
      <button
        type="button"
        class="chip-move"
        aria-label="关闭提示"
        @click="emit('dismissSteer')"
      >
        ×
      </button>
    </div>

    <div
      class="composer"
      :class="{ 'file-drag': fileDragDepth > 0 }"
      @dragenter="handleDragEnter"
      @dragover="handleDragOver"
      @dragleave="handleDragLeave"
      @drop="handleDrop"
    >
      <div v-if="fileDragDepth > 0" class="drop-hint" aria-hidden="true">松开即可添加附件</div>

      <div v-if="pendingQuotes.length > 0" class="picker" style="margin-bottom: 2px">
        <span
          v-for="(q, idx) in pendingQuotes"
          :key="`${q.message}-${idx}`"
          class="quote-pill"
        >
          <ConsoleIcon name="quote" />
          <span>{{ memberDisplayName(members.find((m) => m.id === q.author), q.author) }} · {{ quoteTime ? quoteTime(q) : `第 ${q.round} 轮` }} · {{ q.excerpt }}</span>
          <button
            type="button"
            class="chip-move"
            aria-label="移除引用"
            @click="emit('removeQuote', idx)"
          >
            ×
          </button>
        </span>
      </div>

      <div v-if="noticeReaders.length > 0" class="notice-quote-hint" role="status">
        引用了委托通知：通知全文会发给{{
          noticeReaders.map((id) => memberDisplayName(members.find((m) => m.id === id), id)).join("、")
        }}。
      </div>

      <div
        v-if="normalizedAttachments.length > 0 || (uploadingCount ?? 0) > 0"
        class="attach-row"
        aria-label="待发送附件"
      >
        <div
          v-for="(att, idx) in normalizedAttachments"
          :key="`${att.id}-${idx}`"
          class="attach-item"
          :class="isImageName(att.name) ? 'is-image' : 'is-file'"
          :title="att.name"
        >
          <template v-if="isImageName(att.name)">
            <ConsoleIcon name="file" />
            <UploadImage :upload="att.id" :name="att.name" :fetch-image-blob="fetchImageBlob" />
          </template>
          <template v-else>
            <ConsoleIcon name="file" />
            <span class="attach-name">{{ compactFileName(att.name) }}</span>
          </template>
          <button
            type="button"
            class="attach-remove"
            :aria-label="`移除附件 ${att.name}`"
            @click="emit('removeAttachment', idx)"
          >
            <ConsoleIcon name="x" />
          </button>
        </div>
        <span v-if="(uploadingCount ?? 0) > 0" class="attach-item attach-pending" role="status">
          正在上传 {{ uploadingCount }} 个文件…
        </span>
      </div>
      <div v-if="attachmentError" class="attach-error" role="alert">
        <span>{{ attachmentError }}</span>
        <button
          type="button"
          class="chip-move"
          aria-label="关闭上传提示"
          @click="emit('dismissAttachmentError')"
        >
          ×
        </button>
      </div>

      <div class="picker">
        <template v-if="selectable.length === 0 && !disabled">
          <span class="minor" style="font-size: 12px">当前对话还没有成员</span>
          <button type="button" class="pill-btn" @click="emit('addMember')">
            <ConsoleIcon name="plus" />
            <span>添加成员</span>
          </button>
        </template>

        <RecipientChips
          v-else
          :members="selectable"
          :order="displayOrder"
          :selected="selectedOrder"
          :directory="modelDirectory"
          :disabled="disabled"
          @change="applyChange"
          @update-member="emit('updateMember', $event)"
          @add-member="emit('addMember')"
        />

        <span class="fill" />

        <select
          v-if="selectedOrder.length >= 2"
          v-model="multiMode"
          class="mode-select"
          aria-label="多成员回答方式"
        >
          <option value="ordered">顺序</option>
          <option value="random">随机</option>
          <option value="blind">盲答</option>
        </select>
      </div>

      <textarea
        v-model="text"
        aria-label="输入消息"
        placeholder="发消息，Enter 发送 · Shift+Enter 换行…"
        :disabled="disabled"
        @keydown="handleTextareaKeydown"
        @paste="handlePaste"
      />

      <input
        ref="fileInputRef"
        type="file"
        multiple
        hidden
        aria-label="选择附件文件"
        @change="handleFileChange"
      />

      <div class="base row">
        <button
          type="button"
          class="icon-btn"
          aria-label="添加附件"
          title="添加附件"
          :disabled="disabled"
          @click="handleAttachClick"
        >
          <ConsoleIcon name="plus" />
        </button>

        <span class="fill" />

        <button
          v-if="busy"
          type="button"
          class="send-btn stop"
          aria-label="停止当前回复"
          title="停止当前回复"
          @click="emit('stopAll')"
        >
          <ConsoleIcon name="stop" />
        </button>
        <button
          type="button"
          class="send-btn"
          aria-label="发送消息"
          title="发送消息"
          :disabled="!canSubmit"
          @click="handleSubmit"
        >
          <ConsoleIcon name="arrow" />
        </button>
      </div>
    </div>
  </div>
</template>
