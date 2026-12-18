<script setup lang="ts">
import { computed, ref } from "vue";
import type {
  DelegationView,
  MemberView,
  ModelDirectoryView,
  ProjectView,
} from "../types/console";
import { resolveMemberSettings, vendorDirectory } from "../utils/modelOptions";
import {
  formatShortTime,
  memberDisplayName,
  memberStatusText,
  vendorLabel,
} from "../utils/timeline";
import ConsoleIcon from "./ConsoleIcon.vue";
import DelegationGraph from "./DelegationGraph.vue";
import DelegationGraphModal from "./DelegationGraphModal.vue";
import VendorAvatar from "./VendorAvatar.vue";

const props = defineProps<{
  show: boolean;
  members: readonly MemberView[];
  delegations: readonly DelegationView[];
  project: ProjectView | null;
  directory?: ModelDirectoryView | null;
}>();

const emit = defineEmits<{
  close: [];
  addMember: [];
  selectDelegation: [askId: string];
  editMember: [memberId: string];
}>();

/** A removed member stays in ``members`` for names (delegation graph); the list hides it. */
const present = computed(() => props.members.filter((m) => !m.removed));

/** "vendor · model · effort", with what the defaults resolve to when the member sets none. */
const graphOpen = ref(false);

function memberLine(m: MemberView): string {
  const resolved = resolveMemberSettings(vendorDirectory(props.directory, m.vendor), m);
  return `${vendorLabel(m.vendor)} · ${resolved.model} · ${resolved.effort}`;
}

</script>

<template>
  <aside v-if="show" class="context-panel" aria-label="本次协作详情">
    <div class="row">
      <h3>本次协作</h3>
      <span class="fill" />
      <button
        type="button"
        class="icon-btn"
        aria-label="关闭协作"
        title="关闭协作"
        @click="emit('close')"
      >
        <ConsoleIcon name="x" />
      </button>
    </div>

    <div class="context-section ctx-members" data-section="members">
      <div class="row ctx-head">
        <div class="cap" style="margin: 0">群聊成员</div>
        <span class="fill" />
        <button
          type="button"
          class="btn"
          style="height: 24px; padding: 0 8px; font-size: 12px"
          @click="emit('addMember')"
        >
          <ConsoleIcon name="plus" />
          <span>添加</span>
        </button>
      </div>
      <div class="ctx-scroll ctx-members-list">
      <div v-if="present.length === 0" class="minor">暂无成员</div>
      <div v-for="m in present" :key="m.id" class="person">
        <VendorAvatar :vendor="m.vendor" />
        <div class="fill">
          <b>{{ memberDisplayName(m, m.id) }}</b>
          <small class="truncate">
            {{ memberLine(m) }}
          </small>
          <small v-if="m.reason" style="color: var(--st-warn)">
            {{ m.reason }}
            <template v-if="m.resets_at"> ({{ formatShortTime(m.resets_at) }})</template>
          </small>
        </div>
        <button
          type="button"
          class="icon-btn member-settings-btn"
          :aria-label="`${memberDisplayName(m, m.id)} 设置`"
          :title="`${memberDisplayName(m, m.id)} 设置`"
          @click="emit('editMember', m.id)"
        >
          <ConsoleIcon name="gear" />
        </button>
        <div style="text-align: right; flex: none">
          <small
            :style="{
              color:
                m.status === 'running'
                  ? 'var(--live-ink)'
                  : m.status === 'paused' || m.status === 'awaiting_approval'
                    ? 'var(--st-warn)'
                    : m.status === 'unavailable'
                      ? 'var(--st-danger)'
                      : 'var(--sub)',
            }"
          >
            {{ memberStatusText(m.status) }}
          </small>
        </div>
      </div>
      </div>
    </div>

    <div class="context-section ctx-delegations" data-section="delegations">
      <div class="row ctx-head">
        <div class="cap" style="margin: 0">子代理委托（{{ delegations.length }}）</div>
        <span class="fill" />
        <button
          v-if="delegations.length > 0"
          type="button"
          class="btn"
          style="height: 24px; padding: 0 8px; font-size: 12px"
          @click="graphOpen = true"
        >
          展开
        </button>
      </div>
      <div class="ctx-scroll ctx-delegations-list">
        <div v-if="delegations.length === 0" class="minor">暂无子代理记录</div>
        <DelegationGraph
          v-else
          :delegations="delegations"
          :members="members"
          @select="emit('selectDelegation', $event)"
        />
      </div>
    </div>

    <div class="context-section ctx-footer" data-section="workdir">
      <div class="cap">工作目录</div>
      <div class="row" style="gap: 8px; font-size: 13px">
        <ConsoleIcon name="folder" />
        <span class="truncate" :title="project?.path ?? '独立工作区（无绑定项目）'">
          {{ project ? project.path : "独立工作区（无绑定项目）" }}
        </span>
      </div>
    </div>
    <DelegationGraphModal
      :open="graphOpen"
      :delegations="delegations"
      :members="members"
      @close="graphOpen = false"
      @select="emit('selectDelegation', $event)"
    />
  </aside>
</template>
