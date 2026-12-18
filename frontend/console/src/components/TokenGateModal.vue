<script setup lang="ts">
import { ref } from "vue";
import ConsoleIcon from "./ConsoleIcon.vue";

defineProps<{
  open: boolean;
  errorMessage?: string | null;
}>();

const emit = defineEmits<{
  submit: [token: string];
}>();

const tokenInput = ref("");

function handleSubmit(): void {
  const val = tokenInput.value.trim();
  if (!val) return;
  emit("submit", val);
  tokenInput.value = "";
}
</script>

<template>
  <div
    v-if="open"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    aria-label="连接个人服务"
  >
    <div class="modal-card" style="max-width: 460px">
      <div class="row">
        <ConsoleIcon name="alert" />
        <h3 style="margin: 0; font-size: 16px">需要访问令牌</h3>
      </div>

      <p class="minor" style="margin: 10px 0 12px">
        请粘贴个人服务启动时显示的访问令牌（仅保存在当前会话内存与 sessionStorage 中，不会持久化到磁盘或生成假令牌）。
      </p>

      <p class="minor" style="margin: 0 0 12px">
        不想手动粘贴？在终端运行 <code>orchestra chat</code>，会用默认浏览器直接打开本页并自动登录（30 天内无需再输入令牌）。
      </p>

      <div v-if="errorMessage" class="error-banner" style="margin: 0 0 12px; border-radius: 8px">
        <span>{{ errorMessage }}</span>
      </div>

      <form @submit.prevent="handleSubmit">
        <label class="field-label" for="console-token-input">访问令牌</label>
        <input
          id="console-token-input"
          v-model="tokenInput"
          type="password"
          class="field-input"
          placeholder="粘贴 Bearer 令牌…"
          autocomplete="off"
          required
        />

        <div class="row" style="margin-top: 16px; justify-content: flex-end">
          <button
            type="submit"
            class="pill-btn allow"
            :disabled="tokenInput.trim().length === 0"
          >
            连接服务
          </button>
        </div>
      </form>
    </div>
  </div>
</template>
