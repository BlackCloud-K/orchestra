<script setup lang="ts">
import { ref, watch } from "vue";
import type { ApprovalMode } from "../types/console";
import ConsoleIcon from "./ConsoleIcon.vue";

const props = defineProps<{
  open: boolean;
  approvalDefault: ApprovalMode;
}>();

const emit = defineEmits<{
  close: [];
  save: [mode: ApprovalMode];
}>();

const mode = ref<ApprovalMode>("auto");

watch(
  () => [props.open, props.approvalDefault] as const,
  ([isOpen, current]) => {
    if (isOpen) mode.value = current;
  },
  { immediate: true },
);
</script>

<template>
  <div
    v-if="open"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    aria-label="全局设置"
    @click.self="emit('close')"
  >
    <div class="modal-card" style="max-width: 460px">
      <div class="row">
        <h3 style="margin: 0; font-size: 16px">全局设置</h3>
        <span class="fill" />
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">
          <ConsoleIcon name="x" />
        </button>
      </div>

      <form style="margin-top: 12px" @submit.prevent="emit('save', mode)">
        <fieldset style="border: 0; padding: 0; margin: 0">
          <legend class="field-label">成员审批的默认值</legend>
          <label class="row" style="gap: 6px; margin: 4px 0">
            <input v-model="mode" type="radio" name="global-approval" value="manual" />
            <span>手动：逐项询问我</span>
          </label>
          <label class="row" style="gap: 6px; margin: 4px 0">
            <input v-model="mode" type="radio" name="global-approval" value="auto" />
            <span>自动：按预授权直接执行（默认）</span>
          </label>
        </fieldset>
        <p class="minor" style="margin: 8px 0 0">
          对话里选“跟随全局”时使用这个值，从下一轮生效。自动模式下推送、发布、删除目录仍会拒绝；上传的文件始终免审批（只读）。
        </p>
        <div class="row" style="margin-top: 18px">
          <span class="fill" />
          <button type="button" class="pill-btn" @click="emit('close')">取消</button>
          <button type="submit" class="pill-btn allow">保存</button>
        </div>
      </form>
    </div>
  </div>
</template>
