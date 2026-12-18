<script setup lang="ts">
import { computed } from "vue";
import type {
  ConnectionState,
  ConsoleTheme,
  ConversationActions,
  ConversationSummary,
  ProjectView,
} from "../types/console";
import ConsoleIcon from "./ConsoleIcon.vue";
import ConversationItem from "./ConversationItem.vue";

const props = defineProps<{
  projects: readonly ProjectView[];
  conversations: readonly ConversationSummary[];
  activeConversationId: string | null;
  collapsedProjects: ReadonlySet<string>;
  connection: ConnectionState;
  latestSeq: number;
  theme: ConsoleTheme;
  conversationActions?: ConversationActions;
}>();

const emit = defineEmits<{
  selectConversation: [conversationId: string];
  newConversation: [projectId: string | null];
  addProject: [];
  openSearch: [];
  openQuota: [];
  openSettings: [];
  toggleTheme: [];
  toggleNav: [];
  toggleProject: [projectId: string];
}>();

const visibleConversations = computed(() =>
  props.conversations.filter((c) => !c.hidden),
);

const conversationsByProject = computed(() => {
  const map = new Map<string, ConversationSummary[]>();
  for (const proj of props.projects) {
    map.set(proj.id, []);
  }
  for (const conv of visibleConversations.value) {
    if (conv.project && map.has(conv.project)) {
      map.get(conv.project)?.push(conv);
    }
  }
  return map;
});

const standaloneConversations = computed(() =>
  visibleConversations.value.filter((c) => !c.project),
);

const connectionText = computed(() => {
  switch (props.connection) {
    case "live":
      return `个人服务在线 · #${props.latestSeq}`;
    case "syncing":
      return `补齐中 · #${props.latestSeq}`;
    case "disconnected":
      return `未连接 · #${props.latestSeq}`;
  }
});
</script>

<template>
  <nav class="nav-rail" aria-label="对话导航">
    <div class="brand row">
      <svg class="mark" viewBox="0 0 100 100" aria-hidden="true">
        <path
          d="M41 14 Q40 47 31 80 Q53 60 78 62 Q54 38 41 14Z"
          stroke="currentColor"
          stroke-width="12"
          fill="none"
          stroke-linejoin="round"
        />
      </svg>
      <span>Orchestra</span>
      <span class="fill" />
      <button
        type="button"
        class="icon-btn"
        aria-label="收起导航"
        title="收起导航"
        @click="emit('toggleNav')"
      >
        <ConsoleIcon name="left" />
      </button>
    </div>

    <button
      type="button"
      class="wide new-chat"
      @click="emit('newConversation', null)"
    >
      <ConsoleIcon name="edit" />
      <span>新对话</span>
      <span class="fill" />
      <span class="shortcut">Ctrl N</span>
    </button>

    <button type="button" class="wide" @click="emit('openSearch')">
      <ConsoleIcon name="search" />
      <span>搜索</span>
      <span class="fill" />
      <span class="shortcut">Ctrl K</span>
    </button>

    <div class="scroller">
      <div class="navlabel">
        <span>项目</span>
        <span class="fill" />
        <button
          type="button"
          aria-label="添加项目目录"
          title="添加项目目录"
          @click="emit('addProject')"
        >
          <ConsoleIcon name="plus" />
        </button>
      </div>

      <div v-if="projects.length === 0" class="nav-empty">
        暂无项目目录，可直接开启独立对话。
      </div>

      <details
        v-for="proj in projects"
        :key="proj.id"
        class="folder-group"
        :open="!collapsedProjects.has(proj.id)"
      >
        <summary
          :title="proj.path"
          @click.prevent="emit('toggleProject', proj.id)"
        >
          <ConsoleIcon name="folder" />
          <span class="truncate">{{ proj.title }}</span>
          <span class="fill" />
          <ConsoleIcon name="down" cls="chev" />
        </summary>
        <div class="nested">
          <ConversationItem
            v-for="conv in conversationsByProject.get(proj.id) ?? []"
            :key="conv.id"
            :conversation="conv"
            :selected="conv.id === activeConversationId"
            :actions="conversationActions"
            @select="emit('selectConversation', $event)"
          />
          <button
            type="button"
            class="wide"
            style="opacity: 0.72"
            @click="emit('newConversation', proj.id)"
          >
            <ConsoleIcon name="plus" />
            <span>在此目录新建</span>
          </button>
        </div>
      </details>

      <div class="navlabel">
        <span>独立对话</span>
      </div>

      <div v-if="standaloneConversations.length === 0" class="nav-empty">
        暂无独立对话
      </div>

      <ConversationItem
        v-for="conv in standaloneConversations"
        :key="conv.id"
        :conversation="conv"
        :selected="conv.id === activeConversationId"
        :actions="conversationActions"
        with-icon
        @select="emit('selectConversation', $event)"
      />
    </div>

    <div class="foot">
      <div class="row">
        <button
          type="button"
          class="wide"
          style="flex: 1; width: auto"
          @click="emit('openQuota')"
        >
          <ConsoleIcon name="gauge" />
          <span>模型与额度</span>
        </button>
        <button
          type="button"
          class="icon-btn"
          title="全局设置（成员审批）"
          aria-label="全局设置"
          @click="emit('openSettings')"
        >
          <ConsoleIcon name="gear" />
        </button>
        <button
          type="button"
          class="icon-btn"
          :title="theme === 'warm' ? '切换为白瓷主题' : '切换为暖纸主题'"
          aria-label="切换主题"
          @click="emit('toggleTheme')"
        >
          <ConsoleIcon :name="theme === 'warm' ? 'sun' : 'moon'" />
        </button>
      </div>
      <div class="wide row" role="status">
        <i
          class="dot"
          :class="{
            syncing: connection === 'syncing',
            down: connection === 'disconnected',
          }"
          style="margin: 0 4px"
        />
        <span class="minor truncate">{{ connectionText }}</span>
      </div>
    </div>
  </nav>
</template>
