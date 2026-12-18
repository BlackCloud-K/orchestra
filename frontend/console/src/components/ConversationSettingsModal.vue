<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type {
  ApprovalMode,
  ConversationPatch,
  ConversationView,
  ProjectView,
} from "../types/console";
import ConsoleIcon from "./ConsoleIcon.vue";

const props = defineProps<{
  open: boolean;
  conversation: ConversationView | null;
  projects: readonly ProjectView[];
  /** The global default, shown next to "follow global". */
  approvalDefault?: ApprovalMode;
}>();

const emit = defineEmits<{
  close: [];
  save: [conversationId: string, patch: ConversationPatch];
  setApproval: [conversationId: string, mode: ApprovalMode | null];
  openInNewDirectory: [projectId: string | null];
}>();

const title = ref("");
const targetProject = ref<string>("none");
const approval = ref<ApprovalMode | "follow">("follow");

const approvalLabel: Record<ApprovalMode, string> = { manual: "手动", auto: "自动" };
const currentApproval = computed<ApprovalMode | "follow">(
  () => props.conversation?.conversation.approval ?? "follow",
);

watch(
  () => [props.open, props.conversation] as const,
  ([isOpen, conv]) => {
    if (!isOpen || !conv) return;
    title.value = conv.conversation.title;
    targetProject.value = conv.conversation.project ?? "none";
    approval.value = conv.conversation.approval ?? "follow";
  },
  { immediate: true },
);

const currentProjectKey = computed(() => props.conversation?.conversation.project ?? "none");
const projectChanged = computed(() => targetProject.value !== currentProjectKey.value);

const isBusy = computed(() => {
  const conv = props.conversation;
  if (!conv) return false;
  if (conv.conversation.busy) return true;
  if (conv.approvals.length > 0) return true;
  if (conv.turns.some((t) => t.phase !== "ended")) return true;
  if (conv.delegations.some((d) => d.status === "dispatched" || d.status === "running")) {
    return true;
  }
  return false;
});

function handleSave(): void {
  const conv = props.conversation;
  if (!conv) return;
  const patch: ConversationPatch = {};
  const trimmedTitle = title.value.trim();
  if (trimmedTitle && trimmedTitle !== conv.conversation.title) {
    patch.title = trimmedTitle;
  }
  if (projectChanged.value) {
    patch.project = targetProject.value;
  }
  if (approval.value !== currentApproval.value) {
    emit("setApproval", conv.conversation.id, approval.value === "follow" ? null : approval.value);
  }
  emit("save", conv.conversation.id, patch);
}

function handleHide(): void {
  const conv = props.conversation;
  if (!conv) return;
  emit("save", conv.conversation.id, { hidden: true });
}
</script>

<template>
  <div
    v-if="open && conversation"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    aria-label="对话设置与目录移动"
    @click.self="emit('close')"
  >
    <div class="modal-card" style="max-width: 500px">
      <div class="row">
        <h3 style="margin: 0; font-size: 16px">对话设置</h3>
        <span class="fill" />
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">
          <ConsoleIcon name="x" />
        </button>
      </div>

      <form style="margin-top: 12px" @submit.prevent="handleSave">
        <label class="field-label" for="edit-conv-title">对话标题</label>
        <input
          id="edit-conv-title"
          v-model="title"
          type="text"
          class="field-input"
          placeholder="输入对话标题"
        />

        <label class="field-label" for="edit-conv-project" style="margin-top: 12px">
          所属项目目录
        </label>
        <select
          id="edit-conv-project"
          v-model="targetProject"
          class="field-input"
          :disabled="isBusy"
        >
          <option value="none">独立对话（不绑定项目）</option>
          <option v-for="p in projects" :key="p.id" :value="p.id">
            {{ p.title }}（{{ p.path }}）
          </option>
        </select>

        <fieldset class="approval-choice" style="margin: 14px 0 0; border: 0; padding: 0">
          <legend class="field-label">成员审批</legend>
          <label class="row" style="gap: 6px; margin: 4px 0">
            <input v-model="approval" type="radio" name="conv-approval" value="manual" />
            <span>手动：逐项询问我</span>
          </label>
          <label class="row" style="gap: 6px; margin: 4px 0">
            <input v-model="approval" type="radio" name="conv-approval" value="auto" />
            <span>自动：按预授权直接执行</span>
          </label>
          <label class="row" style="gap: 6px; margin: 4px 0">
            <input v-model="approval" type="radio" name="conv-approval" value="follow" />
            <span>跟随全局（当前：{{ approvalLabel[approvalDefault ?? "auto"] }}）</span>
          </label>
          <p class="minor" style="margin: 6px 0 0">
            从下一轮生效，不打断正在进行的回合。自动模式下推送、发布、删除目录仍会拒绝；上传的文件始终免审批（只读）。
          </p>
        </fieldset>

        <div
          v-if="isBusy"
          class="error-banner"
          style="margin: 10px 0 0; border-radius: 8px"
        >
          <ConsoleIcon name="alert" />
          <span>
            当前对话有运行中、排队、待批或未结束的子任务，暂时不能移动目录，请等待空闲或停止后再试。
          </span>
        </div>

        <div
          v-else-if="projectChanged"
          class="steer-banner warn"
          style="margin: 10px 0 0; border-radius: 8px; flex-direction: column; align-items: flex-start; gap: 8px"
        >
          <span>
            目录变更提示（PCH-08）：首版无法在现有会话中复验新目录权限；建议在新目录新开对话，旧对话保留原样，不复制旧授权也不自动带入旧历史。
          </span>
          <button
            type="button"
            class="pill-btn allow"
            @click="emit('openInNewDirectory', targetProject === 'none' ? null : targetProject)"
          >
            在新目录新开对话
          </button>
        </div>

        <div class="row" style="margin-top: 18px">
          <button
            type="button"
            class="pill-btn deny"
            :disabled="isBusy"
            @click="handleHide"
          >
            隐藏此对话
          </button>
          <span class="fill" />
          <button type="button" class="pill-btn" @click="emit('close')">取消</button>
          <button
            type="submit"
            class="pill-btn allow"
            :disabled="isBusy && projectChanged"
          >
            保存更改
          </button>
        </div>
      </form>
    </div>
  </div>
</template>
