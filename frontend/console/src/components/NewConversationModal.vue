<script setup lang="ts">
import { computed, ref, watch } from "vue";
import { consoleApi, isConsoleApiError } from "../api/consoleApi";
import type {
  ConversationBody,
  MemberBody,
  ProjectBody,
  ProjectView,
  Vendor,
} from "../types/console";
import ConsoleIcon from "./ConsoleIcon.vue";

const props = defineProps<{
  open: boolean;
  projects: readonly ProjectView[];
  /** Set when opened beside a project: the conversation goes there and the choice is hidden. */
  defaultProjectId?: string | null;
  /** Why the last create attempt failed. */
  error?: string | null;
  busy?: boolean;
}>();

const emit = defineEmits<{
  close: [];
  submit: [body: ConversationBody, initialMembers: MemberBody[], newProject?: ProjectBody];
}>();

/** Value of the project menu entry that registers a new project first. */
const NEW_PROJECT = "__new__";

const title = ref("");
const projectId = ref<string>("");
const newPath = ref("");
const newName = ref("");
const browsing = ref(false);
const browseError = ref("");
const browseUnavailable = ref(false);

const lockedProject = computed(() => Boolean(props.defaultProjectId));
const lockedProjectTitle = computed(() => {
  const found = props.projects.find((p) => p.id === props.defaultProjectId);
  return found ? `${found.title}（${found.path}）` : (props.defaultProjectId ?? "");
});
const creatingProject = computed(() => !lockedProject.value && projectId.value === NEW_PROJECT);
const canSubmit = computed(
  () => !props.busy && (!creatingProject.value || newPath.value.trim().length > 0),
);
const DEFAULT_VENDORS: Vendor[] = ["claude", "codex", "agy"];
const selectedVendors = ref<Set<Vendor>>(new Set(DEFAULT_VENDORS));

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      title.value = "";
      projectId.value = props.defaultProjectId ?? "";
      newPath.value = "";
      newName.value = "";
      browseError.value = "";
      selectedVendors.value = new Set(DEFAULT_VENDORS);
    }
  },
);

function toggleVendor(vendor: Vendor): void {
  const next = new Set(selectedVendors.value);
  if (next.has(vendor)) {
    next.delete(vendor);
  } else {
    next.add(vendor);
  }
  selectedVendors.value = next;
}

async function browse(): Promise<void> {
  if (browsing.value) return;
  browsing.value = true;
  browseError.value = "";
  try {
    const chosen = await consoleApi.browseProjectFolder();
    if (chosen.path) newPath.value = chosen.path;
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
  if (!canSubmit.value) return;
  const cleanTitle = title.value.trim();
  // No model or effort: each member starts on the vendor default configured in the service.
  const members: MemberBody[] = DEFAULT_VENDORS.filter((vendor) =>
    selectedVendors.value.has(vendor),
  ).map((vendor) => ({ vendor }));
  if (creatingProject.value) {
    emit(
      "submit",
      { title: cleanTitle || null, project: null },
      members,
      { path: newPath.value.trim(), title: newName.value.trim() || null },
    );
    return;
  }
  emit(
    "submit",
    {
      title: cleanTitle || null,
      project: projectId.value || null,
    },
    members,
  );
}
</script>

<template>
  <div
    v-if="open"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    aria-label="新建对话"
    @click.self="emit('close')"
  >
    <div class="modal-card" style="max-width: 480px">
      <div class="row">
        <h3 style="margin: 0; font-size: 16px">新建对话</h3>
        <span class="fill" />
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">
          <ConsoleIcon name="x" />
        </button>
      </div>

      <form style="margin-top: 12px" @submit.prevent="handleSubmit">
        <label class="field-label" for="new-conv-title">对话标题（可选）</label>
        <input
          id="new-conv-title"
          v-model="title"
          type="text"
          class="field-input"
          placeholder="例如 架构评审、问题排查…"
        />

        <template v-if="lockedProject">
          <div class="field-label" style="margin-top: 12px">所属项目</div>
          <p class="minor" data-testid="locked-project" style="margin: 4px 0 0">
            {{ lockedProjectTitle }}
          </p>
        </template>
        <template v-else>
          <label class="field-label" for="new-conv-project" style="margin-top: 12px">
            所属项目目录
          </label>
          <select id="new-conv-project" v-model="projectId" class="field-input">
            <option value="">独立对话（不绑定项目）</option>
            <option v-for="p in projects" :key="p.id" :value="p.id">
              {{ p.title }}（{{ p.path }}）
            </option>
            <option :value="NEW_PROJECT">＋ 新建项目…</option>
          </select>
        </template>

        <template v-if="creatingProject">
          <label class="field-label" for="new-conv-path" style="margin-top: 12px">
            本地目录路径
          </label>
          <div class="row" style="gap: 8px">
            <input
              id="new-conv-path"
              v-model="newPath"
              type="text"
              class="field-input fill"
              placeholder="例如 D:\Projects\my-app"
            />
            <button
              type="button"
              class="pill-btn"
              data-testid="new-project-browse"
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
          <label class="field-label" for="new-conv-project-name" style="margin-top: 12px">
            项目名称（可选）
          </label>
          <input
            id="new-conv-project-name"
            v-model="newName"
            type="text"
            class="field-input"
            placeholder="留空则使用目录名"
          />
        </template>

        <div class="field-label" style="margin-top: 12px">初始成员（默认三位都加入；每条消息发给谁，在输入框上方选择）</div>
        <div class="row" style="flex-wrap: wrap; gap: 8px; margin-top: 4px">
          <button
            type="button"
            class="pill-btn"
            :class="{ allow: selectedVendors.has('claude') }"
            @click="toggleVendor('claude')"
          >
            Claude
          </button>
          <button
            type="button"
            class="pill-btn"
            :class="{ allow: selectedVendors.has('codex') }"
            @click="toggleVendor('codex')"
          >
            Codex
          </button>
          <button
            type="button"
            class="pill-btn"
            :class="{ allow: selectedVendors.has('agy') }"
            @click="toggleVendor('agy')"
          >
            Gemini
          </button>
        </div>

        <p v-if="error" class="minor" role="alert" style="margin: 12px 0 0; color: var(--st-danger)">
          {{ error }}
        </p>

        <div class="row" style="margin-top: 18px; justify-content: flex-end">
          <button type="button" class="pill-btn" @click="emit('close')">取消</button>
          <button type="submit" class="pill-btn allow" :disabled="!canSubmit">创建对话</button>
        </div>
      </form>
    </div>
  </div>
</template>
