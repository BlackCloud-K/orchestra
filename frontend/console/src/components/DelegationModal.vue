<script setup lang="ts">
import { computed } from "vue";
import type { AskDetail } from "../types/console";
import { formatShortTime, vendorLabel } from "../utils/timeline";
import ConsoleIcon from "./ConsoleIcon.vue";

const props = defineProps<{
  open: boolean;
  detail: AskDetail | null;
  loading: boolean;
  errorMessage?: string | null;
}>();

const emit = defineEmits<{
  close: [];
  cancel: [askId: string];
}>();

const isCancellable = computed(() => {
  const status = props.detail?.item.status;
  return status === "queued" || status === "running";
});

function statusLabel(status: string): string {
  switch (status) {
    case "queued":
      return "排队中";
    case "running":
      return "运行中";
    case "succeeded":
      return "已完成";
    case "partial":
      return "部分完成";
    case "failed":
      return "失败";
    case "cancelled":
      return "已取消";
    case "interrupted":
      return "服务重启中断";
    default:
      return status;
  }
}
</script>

<template>
  <div
    v-if="open"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    aria-label="子任务详情"
    @click.self="emit('close')"
  >
    <div class="modal-card" style="max-width: 600px">
      <div class="row">
        <h3 style="margin: 0; font-size: 16px">
          子任务详情
          <template v-if="detail"> · {{ detail.item.id }}</template>
        </h3>
        <span class="fill" />
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">
          <ConsoleIcon name="x" />
        </button>
      </div>

      <div v-if="loading" class="minor" style="padding: 20px 0">正在读取子任务详情…</div>

      <div v-if="errorMessage" class="error-banner" style="margin: 12px 0; border-radius: 8px">
        <ConsoleIcon name="alert" />
        <span>{{ errorMessage }}</span>
      </div>

      <template v-if="detail && !loading">
        <div class="detail-grid">
          <div>
            <span class="minor">目标厂商：</span>
            <strong>{{ vendorLabel(detail.item.target) }}</strong>
          </div>
          <div>
            <span class="minor">状态：</span>
            <strong>{{ statusLabel(detail.item.status) }}</strong>
            <span v-if="detail.cancel_requested" class="minor">（已请求停止）</span>
          </div>
          <div>
            <span class="minor">工作目录：</span>
            <span>{{ detail.cwd ?? "未知" }}</span>
          </div>
          <div>
            <span class="minor">型号：</span>
            <span>
              请求 {{ detail.item.model.requested ?? "默认" }} /
              解析 {{ detail.item.model.resolved ?? "未知" }} /
              实测 {{ detail.item.model.observed ?? "未知" }}
            </span>
          </div>
          <div v-if="detail.started_at">
            <span class="minor">开始时间：</span>
            <span>{{ formatShortTime(detail.started_at) }}</span>
          </div>
        </div>

        <div v-if="detail.item.reason" class="steer-banner warn" style="margin-top: 10px; border-radius: 8px">
          <span>{{ detail.item.reason }}<template v-if="detail.item.hint"> · {{ detail.item.hint }}</template></span>
        </div>

        <div v-if="detail.item.denied_actions.length > 0" style="margin-top: 12px">
          <div class="cap">被拒动作（{{ detail.item.denied_actions.length }}）</div>
          <ul style="margin: 4px 0; padding-left: 18px; font-size: 13px">
            <li v-for="(d, idx) in detail.item.denied_actions" :key="idx">
              <code>{{ d.action }}</code>
              <span v-if="d.reason" class="minor"> — {{ d.reason }}</span>
            </li>
          </ul>
        </div>

        <div v-if="detail.prompt" style="margin-top: 12px">
          <div class="cap">派发内容</div>
          <pre class="detail-pre">{{ detail.prompt }}</pre>
        </div>

        <div v-if="detail.item.answer" style="margin-top: 12px">
          <div class="cap">子任务回答（只读查看，不代领回执）</div>
          <pre class="detail-pre">{{ detail.item.answer }}</pre>
        </div>

        <div class="row" style="margin-top: 16px; justify-content: flex-end">
          <button
            v-if="isCancellable && !detail.cancel_requested"
            type="button"
            class="pill-btn deny"
            @click="emit('cancel', detail.item.id)"
          >
            <ConsoleIcon name="stop" />
            <span>取消子任务</span>
          </button>
          <button type="button" class="pill-btn" @click="emit('close')">关闭</button>
        </div>
      </template>
    </div>
  </div>
</template>
