<script setup lang="ts">
import { computed, onBeforeUnmount, ref } from "vue";
import type { MemberView, MessageView, TurnView } from "../types/console";
import {
  computeFoldScrollAdjustment,
  isCollapsibleMessage,
  memberDisplayName,
  turnOutcomeText,
} from "../utils/timeline";
import UploadImage from "./UploadImage.vue";
import ConsoleIcon from "./ConsoleIcon.vue";
import MarkdownContent from "./MarkdownContent.vue";
import VendorAvatar from "./VendorAvatar.vue";

const props = defineProps<{
  message?: MessageView;
  turn?: TurnView;
  member?: MemberView;
  members: readonly MemberView[];
  collapsed?: boolean;
  streamingText?: string;
  fetchImageBlob?: (path: string) => Promise<Blob>;
  /** Label for a quoted message's time (the parent knows the messages). */
  quoteTime?: (quote: { message: string; round: number }) => string;
}>();

const emit = defineEmits<{
  toggleFold: [messageId: string];
  jumpToMessage: [messageId: string];
  stopTurn: [turnId: string];
  resendHistory: [memberId: string];
  quoteMessage: [message: MessageView];
}>();

const articleRef = ref<HTMLElement | null>(null);

const authorId = computed(() => props.message?.author ?? props.turn?.member ?? "");
const resolvedMember = computed(
  () => props.member ?? props.members.find((m) => m.id === authorId.value),
);
const displayName = computed(() => memberDisplayName(resolvedMember.value, authorId.value));
const modelLabel = computed(() => {
  if (!resolvedMember.value) return "";
  const parts: string[] = [];
  const model = resolvedMember.value.model;
  if (model && model !== displayName.value) parts.push(model);
  if (resolvedMember.value.effort) {
    parts.push(resolvedMember.value.effort);
  }
  return parts.join(" · ");
});

const isActive = computed(() => Boolean(props.turn && props.turn.phase !== "ended"));
const isSealed = computed(() => Boolean(props.message?.sealed));

const canFold = computed(() => {
  if (!props.message) return false;
  return isCollapsibleMessage(props.message);
});

const effectiveText = computed(() => {
  if (isSealed.value) return "";
  if (props.streamingText !== undefined && isActive.value) {
    return props.streamingText;
  }
  if (props.message) return props.message.text;
  return props.turn?.partial_text ?? "";
});

const statusLabel = computed(() => {
  if (!props.turn) return "";
  // An ended turn is never "stopping", even if an older snapshot still says so (report #9).
  if (props.turn.phase !== "ended") return props.turn.stopping ? "正在停止" : "";
  if (props.turn.outcome === "completed") return "";
  return turnOutcomeText(props.turn.outcome, props.turn.reason_code, false);
});

const statusTone = computed(() => {
  if (!props.turn) return "";
  if (
    props.turn.outcome === "failed" ||
    props.turn.reason_code === "send_failed" ||
    props.turn.reason_code === "open_failed" ||
    props.turn.reason_code === "resume_failed"
  ) {
    return "danger";
  }
  if (
    props.turn.outcome === "unconfirmed" ||
    props.turn.reason_code === "rate_limited" ||
    props.turn.reason_code === "delivery_unknown" ||
    props.turn.reason_code === "stop_unconfirmed"
  ) {
    return "warn";
  }
  return "";
});

const canCopy = computed(
  () => Boolean(props.message) && !isSealed.value && effectiveText.value.length > 0,
);
const copied = ref(false);
const copyFailed = ref(false);
let copyTimer: ReturnType<typeof setTimeout> | null = null;

async function writeClipboard(value: string): Promise<boolean> {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(value);
      return true;
    }
  } catch {
    // Fall through to the legacy path below.
  }
  try {
    const area = document.createElement("textarea");
    area.value = value;
    area.setAttribute("readonly", "");
    area.style.position = "fixed";
    area.style.opacity = "0";
    document.body.appendChild(area);
    area.select();
    const ok = document.execCommand("copy");
    area.remove();
    return ok;
  } catch {
    return false;
  }
}

/** Copy the answer's original Markdown source, not the rendered text. */
async function handleCopy(): Promise<void> {
  const ok = await writeClipboard(effectiveText.value);
  copied.value = ok;
  copyFailed.value = !ok;
  if (copyTimer) clearTimeout(copyTimer);
  copyTimer = setTimeout(() => {
    copied.value = false;
    copyFailed.value = false;
  }, 1600);
}

onBeforeUnmount(() => {
  if (copyTimer) clearTimeout(copyTimer);
});

function handleToggleFold(): void {
  if (!props.message) return;
  const el = articleRef.value;
  if (el && !props.collapsed) {
    const flow = el.closest(".flow");
    if (flow) {
      const nextScroll = computeFoldScrollAdjustment(
        el.getBoundingClientRect().top,
        flow.getBoundingClientRect().top,
        flow.scrollTop,
      );
      flow.scrollTop = nextScroll;
    }
  }
  emit("toggleFold", props.message.id);
}
</script>

<template>
  <article
    ref="articleRef"
    :id="message ? `msg-${message.id}` : undefined"
    class="msg-article"
    :class="{ collapsed: Boolean(collapsed && canFold) }"
  >
    <div class="head">
      <button
        v-if="canFold && message"
        type="button"
        class="fold-btn"
        :aria-label="`折叠或展开 ${displayName}`"
        :aria-expanded="!collapsed"
        @click="handleToggleFold"
      >
        <ConsoleIcon name="down" />
      </button>
      <span v-else class="fold-spacer" />

      <VendorAvatar :vendor="resolvedMember?.vendor ?? 'claude'" />
      <strong>{{ displayName }}</strong>
      <span v-if="modelLabel" class="minor">{{ modelLabel }}</span>
      <span class="fill" />

      <button
        v-if="canCopy"
        type="button"
        class="btn copy-btn"
        :class="{ done: copied, failed: copyFailed }"
        :title="copyFailed ? '复制失败，请手动选择文字' : '复制回答（Markdown 原文）'"
        :aria-label="copied ? '已复制' : '复制回答'"
        @click="handleCopy"
      >
        <ConsoleIcon :name="copied ? 'check' : 'copy'" />
        <span v-if="copied" role="status">已复制</span>
        <span v-else-if="copyFailed" role="status">复制失败</span>
      </button>
      <button
        v-if="isActive && turn && !turn.stopping"
        type="button"
        class="btn"
        style="color: var(--st-danger)"
        @click="emit('stopTurn', turn.turn)"
      >
        <ConsoleIcon name="stop" />
        <span>停止</span>
      </button>
      <button
        v-else-if="message && !isSealed"
        type="button"
        class="btn"
        title="引用此消息"
        @click="emit('quoteMessage', message)"
      >
        <ConsoleIcon name="quote" />
      </button>
    </div>

    <div class="copy">
      <div v-if="turn && turn.omitted.length > 0 && resolvedMember" class="gap-notice">
        <span
          >早前的 {{ turn.omitted.length }} 条没有直接发给 {{ displayName }}，它需要时会读对话记录文件</span
        >
      </div>

      <div v-if="isSealed" class="sealed-box">
        回答已封存，等待揭晓
      </div>

      <template v-else>
        <MarkdownContent
          v-if="effectiveText"
          :text="effectiveText"
          :fetch-image-blob="fetchImageBlob"
        />

        <div v-if="isActive" class="live-indicator">
          <span class="typing"><i /><i /><i /></span>
          <span>{{ turn?.stopping ? "正在停止" : "正在思考与回复" }}</span>
        </div>

        <div v-if="statusLabel" class="turn-status-line" :class="statusTone">
          <span>{{ statusLabel }}</span>
          <span v-if="turn?.resets_at"> · 重置时间 {{ turn.resets_at }}</span>
        </div>

        <div
          v-if="message && message.attachments.length > 0"
          class="question-meta"
          style="justify-content: flex-start; margin-top: 8px"
        >
          <span
            v-for="attId in message.attachments"
            :key="attId"
            class="quote-pill"
          >
            <ConsoleIcon name="file" />
            <span>附件 {{ attId }}</span>
            <UploadImage :upload="attId" :name="attId" :fetch-image-blob="fetchImageBlob" />
          </span>
        </div>

        <div
          v-if="message && message.quotes.length > 0"
          class="question-meta"
          style="justify-content: flex-start; margin-top: 8px"
        >
          <button
            v-for="q in message.quotes"
            :key="`${q.message}-${q.start ?? 0}`"
            type="button"
            class="quote-pill"
            @click="emit('jumpToMessage', q.message)"
          >
            <ConsoleIcon name="quote" />
            <span>{{ memberDisplayName(members.find((m) => m.id === q.author), q.author) }} · {{ quoteTime ? quoteTime(q) : `第 ${q.round} 轮` }} · {{ q.excerpt }}</span>
          </button>
        </div>
      </template>
    </div>

    <button
      v-if="collapsed && canFold && message"
      type="button"
      class="more-btn"
      @click="handleToggleFold"
    >
      展开全文
    </button>
  </article>
</template>
