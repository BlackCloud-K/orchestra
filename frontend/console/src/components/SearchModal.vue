<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from "vue";
import { consoleApi } from "../api/consoleApi";
import type { ConversationSummary, ProjectView, SearchMessageHit } from "../types/console";
import { messageTimeOrRound, useMinuteNow } from "../utils/time";
import ConsoleIcon from "./ConsoleIcon.vue";

const DEBOUNCE_MS = 250;
const MESSAGE_LIMIT = 20;

const now = useMinuteNow();

const props = defineProps<{
  open: boolean;
  conversations: readonly ConversationSummary[];
  projects: readonly ProjectView[];
}>();

const emit = defineEmits<{
  close: [];
  select: [conversationId: string];
  selectMessage: [conversationId: string, messageId: string];
}>();

const keyword = ref("");
const hits = ref<readonly SearchMessageHit[]>([]);
const moreHits = ref(false);
const searching = ref(false);
const searchError = ref<string | null>(null);

let timer: ReturnType<typeof setTimeout> | null = null;
let inflight: AbortController | null = null;
let requestSeq = 0;

function cancelPending(): void {
  if (timer !== null) clearTimeout(timer);
  timer = null;
  inflight?.abort();
  inflight = null;
  requestSeq += 1;
}

function resetHits(): void {
  hits.value = [];
  moreHits.value = false;
  searching.value = false;
  searchError.value = null;
}

async function runSearch(query: string): Promise<void> {
  const mine = ++requestSeq;
  inflight?.abort();
  const controller = new AbortController();
  inflight = controller;
  searching.value = true;
  searchError.value = null;
  try {
    const result = await consoleApi.searchConsole(query, MESSAGE_LIMIT, controller.signal);
    if (mine !== requestSeq) return;
    hits.value = result.messages;
    moreHits.value = result.more_messages;
  } catch (err) {
    if (mine !== requestSeq) return;
    hits.value = [];
    moreHits.value = false;
    searchError.value = err instanceof Error ? err.message : String(err);
  } finally {
    if (mine === requestSeq) searching.value = false;
  }
}

watch(keyword, (value) => {
  cancelPending();
  const query = value.trim();
  if (!query) {
    resetHits();
    return;
  }
  searching.value = true;
  timer = setTimeout(() => {
    timer = null;
    void runSearch(query);
  }, DEBOUNCE_MS);
});

watch(
  () => props.open,
  (isOpen) => {
    cancelPending();
    resetHits();
    if (isOpen) keyword.value = "";
  },
);

onBeforeUnmount(cancelPending);

const projectMap = computed(() => {
  const map = new Map<string, ProjectView>();
  for (const p of props.projects) {
    map.set(p.id, p);
  }
  return map;
});

const filtered = computed(() => {
  const q = keyword.value.trim().toLowerCase();
  return props.conversations
    .filter((c) => !c.hidden)
    .filter((c) => {
      if (!q) return true;
      const proj = c.project ? projectMap.value.get(c.project) : null;
      return (
        c.title.toLowerCase().includes(q) ||
        c.id.toLowerCase().includes(q) ||
        (proj?.title.toLowerCase().includes(q) ?? false) ||
        (proj?.path.toLowerCase().includes(q) ?? false)
      );
    });
});

const hasQuery = computed(() => keyword.value.trim().length > 0);

/** Split `text` around case-insensitive occurrences of the keyword, for highlighting. */
function segments(text: string): { text: string; hit: boolean }[] {
  const q = keyword.value.trim().toLowerCase();
  if (!q) return [{ text, hit: false }];
  const lower = text.toLowerCase();
  if (lower.length !== text.length) return [{ text, hit: false }];
  const out: { text: string; hit: boolean }[] = [];
  let at = 0;
  for (let i = lower.indexOf(q); i >= 0; i = lower.indexOf(q, at)) {
    if (i > at) out.push({ text: text.slice(at, i), hit: false });
    out.push({ text: text.slice(i, i + q.length), hit: true });
    at = i + q.length;
  }
  if (at < text.length) out.push({ text: text.slice(at), hit: false });
  return out;
}

function handlePick(id: string): void {
  emit("select", id);
  emit("close");
}

function handlePickMessage(hit: SearchMessageHit): void {
  emit("selectMessage", hit.conversation, hit.message);
  emit("close");
}
</script>

<template>
  <div
    v-if="open"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    aria-label="搜索对话"
    @click.self="emit('close')"
  >
    <div class="modal-card" style="max-width: 520px">
      <div class="row">
        <ConsoleIcon name="search" />
        <input
          v-model="keyword"
          type="text"
          class="field-input"
          style="flex: 1"
          placeholder="搜索对话标题、编号、项目路径或消息内容…"
          aria-label="搜索关键词"
          autofocus
        />
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">
          <ConsoleIcon name="x" />
        </button>
      </div>

      <div style="margin-top: 12px; max-height: 420px; overflow: auto">
        <div
          v-if="filtered.length === 0 && hits.length === 0 && !searching && !searchError"
          class="minor"
          style="padding: 16px 0; text-align: center"
          data-testid="search-empty"
        >
          {{ hasQuery ? "没有匹配的对话或消息" : "没有对话" }}
        </div>

        <div v-if="filtered.length > 0 && hasQuery" class="minor" style="padding: 4px 10px">
          对话
        </div>
        <button
          v-for="conv in filtered"
          :key="conv.id"
          type="button"
          class="wide"
          style="width: 100%; justify-content: flex-start; padding: 8px 10px"
          data-testid="search-conversation"
          @click="handlePick(conv.id)"
        >
          <ConsoleIcon :name="conv.project ? 'folder' : 'chat'" />
          <span class="truncate">
            <template v-for="(seg, i) in segments(conv.title || '未命名对话')" :key="i">
              <mark v-if="seg.hit" data-testid="search-mark">{{ seg.text }}</mark>
              <template v-else>{{ seg.text }}</template>
            </template>
          </span>
          <span class="fill" />
          <span class="minor" style="font-size: 12px">
            {{ conv.project ? projectMap.get(conv.project)?.title : "独立对话" }}
          </span>
        </button>

        <template v-if="hasQuery">
          <div class="minor" style="padding: 10px 10px 4px">
            消息内容
            <span v-if="searching">（搜索中…）</span>
          </div>
          <div v-if="searchError" class="minor" role="alert" style="padding: 4px 10px">
            消息搜索失败：{{ searchError }}
          </div>
          <div
            v-else-if="!searching && hits.length === 0"
            class="minor"
            style="padding: 4px 10px"
            data-testid="search-no-messages"
          >
            没有匹配的消息
          </div>
          <button
            v-for="hit in hits"
            :key="hit.message"
            type="button"
            class="wide"
            style="
              width: 100%;
              flex-direction: column;
              align-items: flex-start;
              padding: 8px 10px;
              gap: 2px;
            "
            data-testid="search-message"
            @click="handlePickMessage(hit)"
          >
            <span class="minor" style="font-size: 12px">
              {{ hit.conversation_title || hit.conversation }} · {{ hit.author_label }} ·
              {{ messageTimeOrRound(hit.at, hit.round, now) }}
            </span>
            <span class="truncate" style="max-width: 100%">
              {{ hit.before }}<mark data-testid="search-mark">{{ hit.match }}</mark>{{ hit.after }}
            </span>
          </button>
          <div v-if="moreHits" class="minor" style="padding: 4px 10px">
            还有更多匹配，请输入更具体的关键词
          </div>
        </template>
      </div>
    </div>
  </div>
</template>
