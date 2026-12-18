<script setup lang="ts">
import type { DelegationView, MemberView } from "../types/console";
import ConsoleIcon from "./ConsoleIcon.vue";
import DelegationGraph from "./DelegationGraph.vue";

defineProps<{
  open: boolean;
  delegations: readonly DelegationView[];
  members: readonly MemberView[];
}>();

const emit = defineEmits<{
  close: [];
  select: [askId: string];
}>();
</script>

<template>
  <div
    v-if="open"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    aria-label="子代理委托流程图"
    @click.self="emit('close')"
  >
    <div class="modal-card dg-modal-card">
      <div class="row">
        <h3 style="margin: 0; font-size: 16px">子代理委托流程图（{{ delegations.length }}）</h3>
        <span class="fill" />
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">
          <ConsoleIcon name="x" />
        </button>
      </div>
      <div class="minor" style="margin: 6px 0 12px; font-size: 12px">
        一行一个事件；同一次调用发起、同一次送达的合用一行。点击节点或说明查看详情。
      </div>
      <DelegationGraph
        :delegations="delegations"
        :members="members"
        mode="full"
        @select="emit('select', $event)"
      />
    </div>
  </div>
</template>
