<script setup lang="ts">
import type {
  ApprovalKind,
  ApprovalView,
  MemberView,
  ResolveApprovalPayload,
} from "../types/console";
import { memberDisplayName } from "../utils/timeline";
import ConsoleIcon from "./ConsoleIcon.vue";

const props = defineProps<{
  approvals: readonly ApprovalView[];
  members: readonly MemberView[];
}>();

const emit = defineEmits<{
  resolve: [payload: ResolveApprovalPayload];
}>();

function kindLabel(kind: ApprovalKind): string {
  switch (kind) {
    case "command":
      return "命令";
    case "file":
      return "文件";
    case "mcp":
      return "MCP";
    case "other":
      return "其他";
  }
}

function memberName(memberId: string): string {
  const m = props.members.find((item) => item.id === memberId);
  return memberDisplayName(m, memberId);
}
</script>

<template>
  <section
    v-if="approvals.length > 0"
    class="approval-tray"
    aria-label="待你审批"
  >
    <div class="approval-tray-head">
      <ConsoleIcon name="alert" />
      <span>待你审批（{{ approvals.length }}）</span>
    </div>
    <div class="approval-list">
      <div
        v-for="item in approvals"
        :key="item.approval"
        class="approval-item"
      >
        <div class="approval-item-info">
          <div class="approval-item-title">
            [{{ kindLabel(item.prompt.kind) }}] {{ item.prompt.title }}
            <span class="minor"> · {{ memberName(item.binding.member) }}</span>
          </div>
          <div class="approval-item-detail" :title="item.prompt.detail">
            {{ item.prompt.detail }}
          </div>
        </div>
        <div class="approval-actions">
          <button
            v-for="opt in item.prompt.options"
            :key="opt.id"
            type="button"
            class="pill-btn"
            :class="opt.allow ? 'allow' : 'deny'"
            @click="emit('resolve', { approval: item.approval, optionId: opt.id })"
          >
            {{ opt.label }}
          </button>
        </div>
      </div>
    </div>
  </section>
</template>
