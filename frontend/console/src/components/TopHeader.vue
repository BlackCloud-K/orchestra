<script setup lang="ts">
import { computed } from "vue";
import type { ConsoleTheme, MemberView, ProjectView } from "../types/console";
import ConsoleIcon from "./ConsoleIcon.vue";
import VendorAvatar from "./VendorAvatar.vue";

const props = defineProps<{
  project: ProjectView | null;
  conversationTitle: string;
  members: readonly MemberView[];
  showSide: boolean;
  theme: ConsoleTheme;
}>();

const present = computed(() => props.members.filter((m) => !m.removed));

const emit = defineEmits<{
  toggleNav: [];
  toggleSide: [];
  toggleTheme: [];
  openMore: [];
}>();
</script>

<template>
  <header class="top-header">
    <button
      type="button"
      class="icon-btn menu-btn"
      aria-label="展开导航"
      title="展开导航"
      @click="emit('toggleNav')"
    >
      <ConsoleIcon name="left" />
    </button>

    <span class="path" :title="project?.path ?? '独立工作区'">
      <ConsoleIcon name="folder" />
      <span>{{ project ? project.title : "独立对话" }}</span>
    </span>
    <span class="slash">/</span>
    <strong>{{ conversationTitle || "新对话" }}</strong>

    <span class="fill" />

    <div v-if="present.length > 0" class="face-set" aria-label="成员头像">
      <VendorAvatar
        v-for="m in present"
        :key="m.id"
        :vendor="m.vendor"
      />
    </div>

    <span class="sep" />

    <button
      type="button"
      class="btn"
      :title="theme === 'warm' ? '当前暖纸主题，点击切换白瓷' : '当前白瓷主题，点击切换暖纸'"
      @click="emit('toggleTheme')"
    >
      <ConsoleIcon :name="theme === 'warm' ? 'sun' : 'moon'" />
      <span>{{ theme === "warm" ? "暖纸" : "白瓷" }}</span>
    </button>

    <button
      id="panelBtn"
      type="button"
      class="btn"
      :class="{ on: showSide }"
      :aria-expanded="showSide"
      aria-label="切换协作右栏"
      @click="emit('toggleSide')"
    >
      <ConsoleIcon name="side" />
      <span>协作</span>
    </button>

    <button
      type="button"
      class="icon-btn"
      title="更多操作"
      aria-label="更多操作"
      @click="emit('openMore')"
    >
      <ConsoleIcon name="dots" />
    </button>
  </header>
</template>
