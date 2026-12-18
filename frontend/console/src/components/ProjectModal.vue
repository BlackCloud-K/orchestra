<script setup lang="ts">
import { ref, watch } from "vue";
import { consoleApi, isConsoleApiError } from "../api/consoleApi";
import type { ProjectBody } from "../types/console";
import ConsoleIcon from "./ConsoleIcon.vue";

const props = defineProps<{
  open: boolean;
}>();

const emit = defineEmits<{
  close: [];
  submit: [body: ProjectBody];
}>();

const path = ref("");
const title = ref("");
const browsing = ref(false);
const browseError = ref("");
const browseUnavailable = ref(false);

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      path.value = "";
      title.value = "";
      browseError.value = "";
    }
  },
);

async function browse(): Promise<void> {
  if (browsing.value) return;
  browsing.value = true;
  browseError.value = "";
  try {
    const chosen = await consoleApi.browseProjectFolder();
    if (chosen.path) path.value = chosen.path;
  } catch (err) {
    if (isConsoleApiError(err) && err.code === "folder_picker_unavailable") {
      browseUnavailable.value = true;
    }
    const message = err instanceof Error ? err.message : "无法打开文件夹选择器";
    browseError.value = `${message}。也可以直接输入路径。`;
  } finally {
    browsing.value = false;
  }
}

function handleSubmit(): void {
  const cleanPath = path.value.trim();
  if (!cleanPath) return;
  const cleanTitle = title.value.trim();
  emit("submit", {
    path: cleanPath,
    title: cleanTitle || null,
  });
}
</script>

<template>
  <div
    v-if="open"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    aria-label="登记项目目录"
    @click.self="emit('close')"
  >
    <div class="modal-card" style="max-width: 480px">
      <div class="row">
        <h3 style="margin: 0; font-size: 16px">登记项目目录</h3>
        <span class="fill" />
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">
          <ConsoleIcon name="x" />
        </button>
      </div>

      <p class="minor" style="margin: 8px 0 12px">
        项目目录将作为其下新对话的工作目录（不要求 Git）。路径仅保存在本机私有存储，不写入事件日志。
      </p>

      <form @submit.prevent="handleSubmit">
        <label class="field-label" for="project-path-input">本地目录路径</label>
        <div class="row" style="gap: 8px">
          <input
            id="project-path-input"
            v-model="path"
            type="text"
            class="field-input fill"
            placeholder="例如 D:\Projects\my-app"
            required
          />
          <button
            type="button"
            class="pill-btn"
            data-testid="project-browse"
            :disabled="browsing || browseUnavailable"
            :title="browseUnavailable ? '此设备无法弹出文件夹选择器，请直接输入路径' : '选择本机文件夹'"
            @click="browse"
          >
            {{ browsing ? "选择中…" : "浏览…" }}
          </button>
        </div>
        <p v-if="browseError" class="minor" role="alert" style="margin: 6px 0 0">
          {{ browseError }}
        </p>

        <label class="field-label" for="project-title-input" style="margin-top: 12px">
          显示名称（可选）
        </label>
        <input
          id="project-title-input"
          v-model="title"
          type="text"
          class="field-input"
          placeholder="留空则使用目录名"
        />

        <div class="row" style="margin-top: 16px; justify-content: flex-end">
          <button type="button" class="pill-btn" @click="emit('close')">取消</button>
          <button
            type="submit"
            class="pill-btn allow"
            :disabled="path.trim().length === 0"
          >
            登记目录
          </button>
        </div>
      </form>
    </div>
  </div>
</template>
