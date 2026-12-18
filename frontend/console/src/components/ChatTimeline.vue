<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from "vue";
import type { DisabledNotice } from "../composables/useConsoleController";
import type {
  MemberView,
  MessageView,
  TurnView,
} from "../types/console";
import {
  groupMessagesByRound,
  memberDisplayName,
  noticeTitle,
  roundModeLabel,
  type StreamingBuffer,
} from "../utils/timeline";
import { messageTimeOrRound, useMinuteNow } from "../utils/time";
import UploadImage from "./UploadImage.vue";
import ConsoleIcon from "./ConsoleIcon.vue";
import MessageItem from "./MessageItem.vue";

const props = defineProps<{
  hasConversation: boolean;
  members: readonly MemberView[];
  messages: readonly MessageView[];
  turns: readonly TurnView[];
  collapsedMessages: ReadonlySet<string>;
  streamingByTurn: ReadonlyMap<string, StreamingBuffer>;
  errorMessage?: string | null;
  consoleDisabled?: DisabledNotice | null;
  fetchImageBlob?: (path: string) => Promise<Blob>;
  /** T-176: scroll to and flash this message (`n` changes on every request). */
  focusTarget?: { id: string; n: number } | null;
}>();

const emit = defineEmits<{
  toggleFold: [messageId: string];
  jumpToMessage: [messageId: string];
  stopTurn: [turnId: string];
  resendHistory: [memberId: string];
  quoteMessage: [message: MessageView];
  dismissError: [];
  newConversation: [projectId: string | null];
  addProject: [];
  addMember: [];
}>();

const flowRef = ref<HTMLElement | null>(null);
const highlightedMessageId = ref<string | null>(null);

const now = useMinuteNow();

const timeById = computed(() => {
  const map = new Map<string, string | null | undefined>();
  for (const m of props.messages) map.set(m.id, m.at);
  return map;
});

/** The time of a quoted message (falls back to its round when unknown). */
function quoteWhen(q: { message: string; round: number }): string {
  return messageTimeOrRound(timeById.value.get(q.message), q.round, now.value);
}

const roundGroups = computed(() => groupMessagesByRound(props.messages, props.turns));

const turnsById = computed(() => {
  const map = new Map<string, TurnView>();
  for (const t of props.turns) {
    map.set(t.turn, t);
  }
  return map;
});

function memberById(id: string): MemberView | undefined {
  return props.members.find((m) => m.id === id);
}

/** Distance from the bottom (px) within which the reader counts as "at the bottom". */
const BOTTOM_SLACK = 48;
const showJump = ref(false);
/** Set for a moment after a focus lands, so scroll events from the smooth scroll, resizes and
 * watchers firing on the same content change do not pull the view back to the bottom. */
let focusHeld = false;
let focusHoldTimer: ReturnType<typeof setTimeout> | null = null;
let stickToBottom = true;
let jumping = false;
let jumpTimer: ReturnType<typeof setTimeout> | null = null;
let resizeObserver: ResizeObserver | null = null;

function distanceFromBottom(el: HTMLElement): number {
  return el.scrollHeight - el.scrollTop - el.clientHeight;
}

function handleFlowScroll(): void {
  const el = flowRef.value;
  if (!el || jumping || focusHeld) {
    return;
  }
  const away = distanceFromBottom(el) > BOTTOM_SLACK;
  stickToBottom = !away;
  showJump.value = away;
}

function scrollToBottom(smooth: boolean): void {
  const el = flowRef.value;
  if (!el) {
    return;
  }
  if (typeof el.scrollTo === "function") {
    el.scrollTo({ top: el.scrollHeight, behavior: smooth ? "smooth" : "auto" });
  } else {
    el.scrollTop = el.scrollHeight;
  }
}

function jumpToLatest(): void {
  stickToBottom = true;
  showJump.value = false;
  jumping = true;
  if (jumpTimer) {
    clearTimeout(jumpTimer);
  }
  jumpTimer = setTimeout(() => {
    jumping = false;
    jumpTimer = null;
    handleFlowScroll();
  }, 600);
  scrollToBottom(true);
}

/** New content only pulls the view down when the reader was already at the bottom. */
function followIfAtBottom(): void {
  if (focusHeld) {
    return;
  }
  if (stickToBottom) {
    scrollToBottom(false);
  } else {
    const el = flowRef.value;
    if (el) {
      showJump.value = distanceFromBottom(el) > BOTTOM_SLACK;
    }
  }
}

const contentSignature = computed(() => {
  let streamed = 0;
  for (const buf of props.streamingByTurn.values()) {
    streamed += buf.text.length;
  }
  return `${props.messages.length}:${props.turns.length}:${streamed}`;
});

watch(contentSignature, () => {
  void nextTick(() => {
    if (!focusPending()) {
      followIfAtBottom();
    }
  });
});

// A different conversation starts at its newest message.
watch(
  () => props.messages[0]?.id ?? null,
  () => {
    stickToBottom = true;
    void nextTick(() => {
      if (!focusPending()) {
        scrollToBottom(false);
      }
    });
  },
);

onMounted(() => {
  const col = flowRef.value?.firstElementChild;
  if (typeof ResizeObserver !== "undefined" && col) {
    resizeObserver = new ResizeObserver(() => followIfAtBottom());
    resizeObserver.observe(col);
  }
  scrollToBottom(false);
});

onBeforeUnmount(() => {
  resizeObserver?.disconnect();
  if (jumpTimer) {
    clearTimeout(jumpTimer);
  }
  if (focusHoldTimer) {
    clearTimeout(focusHoldTimer);
  }
});

/** A message a search result asked to show (T-176). It wins over following the bottom: the
 * conversation may still be loading when the target arrives, so it is retried as content lands. */
let pendingFocus: string | null = null;

/** Show the pending message if it is rendered; true while a focus is still pending or just done. */
function focusPending(): boolean {
  if (focusHeld) {
    return true;
  }
  if (pendingFocus === null) {
    return false;
  }
  const id = pendingFocus;
  if (!flowRef.value?.querySelector(`[id="msg-${id}"]`)) {
    return true;
  }
  pendingFocus = null;
  stickToBottom = false;
  focusHeld = true;
  if (focusHoldTimer) {
    clearTimeout(focusHoldTimer);
  }
  focusHoldTimer = setTimeout(() => {
    focusHeld = false;
    focusHoldTimer = null;
    handleFlowScroll();
  }, 1000);
  handleJumpToMessage(id);
  return true;
}

watch(
  () => props.focusTarget,
  async (target) => {
    if (!target) return;
    pendingFocus = target.id;
    await nextTick();
    focusPending();
  },
);

function handleJumpToMessage(messageId: string): void {
  const target = flowRef.value?.querySelector(`[id="msg-${messageId}"]`);
  if (target && typeof target.scrollIntoView === "function") {
    target.scrollIntoView({ behavior: "smooth", block: "center" });
  }
  highlightedMessageId.value = messageId;
  setTimeout(() => {
    if (highlightedMessageId.value === messageId) {
      highlightedMessageId.value = null;
    }
  }, 1600);
  emit("jumpToMessage", messageId);
}
</script>

<template>
  <div v-if="errorMessage" class="error-banner" role="alert">
    <ConsoleIcon name="alert" />
    <span class="fill">{{ errorMessage }}</span>
    <button
      type="button"
      class="chip-move"
      aria-label="关闭错误提示"
      @click="emit('dismissError')"
    >
      ×
    </button>
  </div>

  <div class="flow-wrap">
  <div ref="flowRef" class="flow" @scroll.passive="handleFlowScroll">
    <div class="col">
      <div v-if="consoleDisabled" class="empty-stage" role="status">
        <ConsoleIcon name="alert" />
        <h2>Console V2 尚未启用</h2>
        <p>{{ consoleDisabled.reason }}</p>
        <p v-if="consoleDisabled.hint" class="minor">{{ consoleDisabled.hint }}</p>
      </div>

      <div v-else-if="!hasConversation" class="empty-stage">
        <svg class="mark" viewBox="0 0 100 100" style="margin: 0 auto; width: 48px; height: 48px" aria-hidden="true">
          <path
            d="M41 14 Q40 47 31 80 Q53 60 78 62 Q54 38 41 14Z"
            stroke="currentColor"
            stroke-width="10"
            fill="none"
            stroke-linejoin="round"
          />
        </svg>
        <h2>个人群聊工作台</h2>
        <p>选择左侧已有对话，或点击下方入口开启多模型协作。打开历史记录不会启动任何后台会话。</p>
        <div class="row" style="justify-content: center; margin-top: 14px; flex-wrap: wrap">
          <button
            type="button"
            class="pill-btn allow"
            @click="emit('newConversation', null)"
          >
            <ConsoleIcon name="edit" />
            <span>新建独立对话</span>
          </button>
          <button
            type="button"
            class="pill-btn"
            @click="emit('addProject')"
          >
            <ConsoleIcon name="folder" />
            <span>登记项目目录</span>
          </button>
        </div>
      </div>

      <div v-else-if="roundGroups.length === 0" class="empty-stage">
        <h2>对话已就绪</h2>
        <p>
          <template v-if="members.length === 0">
            先为本对话添加至少一名成员（Claude、Codex 或 Gemini），再开始讨论。
          </template>
          <template v-else>
            在下方输入问题并点选成员（Claude、Codex、Gemini），按顺序、随机或盲答方式讨论。
          </template>
        </p>
        <div v-if="members.length === 0" style="margin-top: 12px">
          <button
            type="button"
            class="pill-btn allow"
            @click="emit('addMember')"
          >
            <ConsoleIcon name="plus" />
            <span>添加成员</span>
          </button>
        </div>
      </div>

      <div
        v-for="group in roundGroups"
        :key="group.round"
        class="round-block"
      >
        <template v-if="group.userMessage">
          <div class="date-sep" :title="`第 ${group.round} 轮`">
            {{ messageTimeOrRound(group.userMessage.at, group.round, now) }}
          </div>
          <div
            :id="`msg-${group.userMessage.id}`"
            class="question"
            :class="{ 'msg-highlight': highlightedMessageId === group.userMessage.id }"
          >
            {{ group.userMessage.text }}
          </div>
          <div v-if="group.userMessage.attachments.length > 0" class="question-meta">
            <span
              v-for="attId in group.userMessage.attachments"
              :key="attId"
              class="quote-pill"
            >
              <ConsoleIcon name="file" />
              <span>附件 {{ attId }}</span>
              <UploadImage :upload="attId" :name="attId" :fetch-image-blob="fetchImageBlob" />
            </span>
          </div>
          <div v-if="group.userMessage.quotes.length > 0" class="question-meta">
            <button
              v-for="q in group.userMessage.quotes"
              :key="`${q.message}-${q.start ?? 0}`"
              type="button"
              class="quote-pill"
              @click="handleJumpToMessage(q.message)"
            >
              <ConsoleIcon name="quote" />
              <span>{{ memberDisplayName(memberById(q.author), q.author) }} · {{ quoteWhen(q) }} · {{ q.excerpt }}</span>
            </button>
          </div>
          <div class="group-sep">
            <ConsoleIcon name="turn" />
            <span>
              {{ roundModeLabel(group.userMessage.mode) }}
              <template v-if="group.userMessage.recipients.length > 0">
                · {{ group.memberMessages.length }} / {{ group.userMessage.recipients.length }} 已回答
              </template>
            </span>
          </div>
        </template>

        <div
          v-if="!group.userMessage && group.notices.length > 0"
          class="date-sep"
          :title="`第 ${group.round} 轮`"
        >
          {{ messageTimeOrRound(group.notices[0]!.at, group.round, now) }}
        </div>
        <details
          v-for="notice in group.notices"
          :id="`msg-${notice.id}`"
          :key="notice.id"
          class="delegation-notice"
          :class="{ 'msg-highlight': highlightedMessageId === notice.id }"
        >
          <summary>
            <ConsoleIcon name="turn" />
            <span class="delegation-notice-title">{{ noticeTitle(notice, members) }}</span>
          </summary>
          <pre class="delegation-notice-body">{{ notice.text }}</pre>
        </details>

        <MessageItem
          v-for="msg in group.memberMessages"
          :key="msg.id"
          :message="msg"
          :turn="msg.turn ? turnsById.get(msg.turn) : undefined"
          :member="memberById(msg.author)"
          :members="members"
          :collapsed="collapsedMessages.has(msg.id)"
          :class="{ 'msg-highlight': highlightedMessageId === msg.id }"
          :fetch-image-blob="fetchImageBlob"
          :quote-time="quoteWhen"
          @toggle-fold="emit('toggleFold', $event)"
          @jump-to-message="handleJumpToMessage"
          @stop-turn="emit('stopTurn', $event)"
          @resend-history="emit('resendHistory', $event)"
          @quote-message="emit('quoteMessage', $event)"
        />

        <MessageItem
          v-for="turn in group.activeTurns"
          :key="turn.turn"
          :turn="turn"
          :member="memberById(turn.member)"
          :members="members"
          :streaming-text="streamingByTurn.get(turn.turn)?.text ?? turn.partial_text ?? ''"
          :fetch-image-blob="fetchImageBlob"
          @stop-turn="emit('stopTurn', $event)"
          @resend-history="emit('resendHistory', $event)"
        />

        <MessageItem
          v-for="turn in group.endedTurnsWithoutMessage"
          :key="turn.turn"
          :turn="turn"
          :member="memberById(turn.member)"
          :members="members"
          :fetch-image-blob="fetchImageBlob"
          @resend-history="emit('resendHistory', $event)"
        />
      </div>
    </div>
  </div>
  <button
    v-if="showJump"
    type="button"
    class="jump-latest"
    aria-label="回到最新消息"
    title="回到最新消息"
    @click="jumpToLatest"
  >
    <ConsoleIcon name="down" />
  </button>
  </div>
</template>
