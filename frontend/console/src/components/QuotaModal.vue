<script setup lang="ts">
import { ref, watch } from "vue";
import type {
  Capability,
  ModelDirectoryView,
  Vendor,
  VendorQuotaInfo,
} from "../types/console";
import { findModel, vendorDirectory, type SelectOption } from "../utils/modelOptions";
import { formatShortTime } from "../utils/timeline";
import ConsoleIcon from "./ConsoleIcon.vue";
import SelectMenu from "./SelectMenu.vue";
import VendorAvatar from "./VendorAvatar.vue";

const props = defineProps<{
  open: boolean;
  quotas: readonly VendorQuotaInfo[];
  directory?: ModelDirectoryView | null;
  /** Vendor whose default is being saved right now. */
  busyVendor?: Vendor | null;
  /** Why the last default change failed. */
  defaultError?: string | null;
}>();

const emit = defineEmits<{
  close: [];
  refresh: [];
  setDefault: [
    vendor: Vendor,
    model: string | null,
    confirmCautious: boolean,
    effort: string | null,
  ];
}>();

/** A cautious model waiting for the user's yes before it becomes the default. */
const pendingConfirm = ref<{
  vendor: Vendor;
  model: string;
  name: string;
  effort: string | null;
} | null>(null);

watch(
  () => props.open,
  (isOpen) => {
    if (!isOpen) pendingConfirm.value = null;
  },
);

const NO_DEFAULT_LABEL = "不设置（用 CLI 自带默认）";
const NO_EFFORT_LABEL = "CLI 自带默认";

/** "Unverified" is a placeholder, not a fact worth showing. */
function capabilityLabel(cap: Capability): string | null {
  switch (cap) {
    case "available":
      return "可用";
    case "unavailable":
      return "不可用";
    case "unverified":
      return null;
  }
}

function defaultOptions(vendor: Vendor): SelectOption[] {
  const info = vendorDirectory(props.directory, vendor);
  const options: SelectOption[] = [{ value: "", label: NO_DEFAULT_LABEL }];
  for (const m of info?.models ?? []) {
    options.push({
      value: m.id,
      label: `${m.name || m.id}${m.cautious ? "（昂贵）" : ""}`,
      hint: m.traits ?? undefined,
    });
  }
  const current = info?.default_model ?? null;
  if (current && !findModel(info, current)) options.push({ value: current, label: current });
  return options;
}

function defaultValue(vendor: Vendor): string {
  const info = vendorDirectory(props.directory, vendor);
  const current = info?.default_model ?? null;
  if (!current) return "";
  return findModel(info, current)?.id ?? current;
}

/** The efforts the vendor's current default model lists (lowest first, as the backend sorts). */
function effortChoicesOf(vendor: Vendor): string[] {
  const info = vendorDirectory(props.directory, vendor);
  return findModel(info, info?.default_model ?? null)?.efforts ?? [];
}

function effortOptionsOf(vendor: Vendor): SelectOption[] {
  const options: SelectOption[] = [{ value: "", label: NO_EFFORT_LABEL }];
  for (const eff of effortChoicesOf(vendor)) options.push({ value: eff, label: eff });
  return options;
}

function effortValue(vendor: Vendor): string {
  const current = vendorDirectory(props.directory, vendor)?.default_effort ?? "";
  return effortChoicesOf(vendor).includes(current) ? current : "";
}

/** The saved effort stays only when the newly picked model lists it. */
function keptEffort(vendor: Vendor, efforts: readonly string[]): string | null {
  const saved = vendorDirectory(props.directory, vendor)?.default_effort ?? null;
  return saved && efforts.includes(saved) ? saved : null;
}

function onPickDefault(vendor: Vendor, value: string): void {
  if (value === defaultValue(vendor)) return;
  pendingConfirm.value = null;
  if (!value) {
    emit("setDefault", vendor, null, false, null);
    return;
  }
  const picked = findModel(vendorDirectory(props.directory, vendor), value);
  const effort = keptEffort(vendor, picked?.efforts ?? []);
  if (picked?.cautious) {
    pendingConfirm.value = { vendor, model: picked.id, name: picked.name || picked.id, effort };
    return;
  }
  emit("setDefault", vendor, value, false, effort);
}

function onPickEffort(vendor: Vendor, value: string): void {
  if (value === effortValue(vendor)) return;
  const info = vendorDirectory(props.directory, vendor);
  const model = findModel(info, info?.default_model ?? null);
  if (!model) return;
  // A cautious default was confirmed when it was set; this call keeps that confirmation.
  emit("setDefault", vendor, model.id, model.cautious, value || null);
}

function confirmPending(): void {
  const pending = pendingConfirm.value;
  if (!pending) return;
  pendingConfirm.value = null;
  emit("setDefault", pending.vendor, pending.model, true, pending.effort);
}

function barClass(pct: number | null): string {
  if (pct === null) return "";
  if (pct >= 90) return "danger";
  if (pct >= 70) return "warn";
  return "";
}
</script>

<template>
  <div
    v-if="open"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    aria-label="模型与额度"
    @click.self="emit('close')"
  >
    <div class="modal-card">
      <div class="row">
        <h3 style="margin: 0; font-size: 16px">模型与额度</h3>
        <span class="fill" />
        <button type="button" class="btn" @click="emit('refresh')">
          <ConsoleIcon name="refresh" />
          <span>刷新</span>
        </button>
        <button
          type="button"
          class="icon-btn"
          aria-label="关闭"
          @click="emit('close')"
        >
          <ConsoleIcon name="x" />
        </button>
      </div>

      <div v-if="quotas.length === 0" class="minor" style="padding: 20px 0">
        尚未读取到厂商型号与额度信息。连接个人服务后自动加载。
      </div>

      <p v-if="defaultError" class="minor" role="alert" style="color: var(--st-danger)">
        {{ defaultError }}
      </p>

      <div v-for="q in quotas" :key="q.vendor" class="quota-vendor">
        <div class="row">
          <VendorAvatar :vendor="q.vendor" />
          <div class="fill">
            <strong>{{ q.displayName }}</strong>
            <div class="minor" style="font-size: 12px">
              默认型号：{{ q.defaultModel ?? "未设置" }}
              <template v-if="effortValue(q.vendor)"> · {{ effortValue(q.vendor) }}</template>
              <template v-if="capabilityLabel(q.capability)">
                · 能力：{{ capabilityLabel(q.capability) }}
              </template>
            </div>
          </div>
        </div>

        <div class="default-model-row">
          <label class="field-label" :for="`default-model-${q.vendor}`">默认型号</label>
          <SelectMenu
            :id="`default-model-${q.vendor}`"
            :model-value="defaultValue(q.vendor)"
            :options="defaultOptions(q.vendor)"
            :label="`${q.displayName} 默认型号`"
            :disabled="busyVendor === q.vendor || !directory"
            @update:model-value="onPickDefault(q.vendor, $event)"
          />
          <div
            v-if="pendingConfirm && pendingConfirm.vendor === q.vendor"
            class="cautious-confirm"
            role="alertdialog"
            :aria-label="`确认设置 ${pendingConfirm.name}`"
            @keydown.esc.stop.prevent="pendingConfirm = null"
          >
            <span>{{ pendingConfirm.name }} 标为昂贵型号，设为默认后每次调用都可能消耗较多额度。确认设为默认吗？</span>
            <span class="row" style="justify-content: flex-end; gap: 8px">
              <button type="button" class="pill-btn" @click="pendingConfirm = null">取消</button>
              <button type="button" class="pill-btn allow" @click="confirmPending">
                确认设为默认
              </button>
            </span>
          </div>
        </div>

        <div class="default-model-row">
          <label class="field-label" :for="`default-effort-${q.vendor}`">默认思考强度</label>
          <SelectMenu
            :id="`default-effort-${q.vendor}`"
            :model-value="effortValue(q.vendor)"
            :options="effortOptionsOf(q.vendor)"
            :label="`${q.displayName} 默认思考强度`"
            :disabled="busyVendor === q.vendor || !directory || !q.defaultModel"
            @update:model-value="onPickEffort(q.vendor, $event)"
          />
        </div>

        <div v-if="q.reason" class="minor" style="margin-top: 6px; color: var(--st-warn)">
          {{ q.reason }}
        </div>

        <div class="meter">
          <div class="row">
            <span>
              5 小时额度
              <em v-if="q.estimated">（估算）</em>
            </span>
            <span class="fill" />
            <span>
              {{ q.fiveHourUsedPct !== null ? `${q.fiveHourUsedPct}%` : "未知" }}
              <template v-if="q.fiveHourResetsAt">
                · 重置 {{ formatShortTime(q.fiveHourResetsAt) }}
              </template>
            </span>
          </div>
          <div class="bar">
            <span
              :class="barClass(q.fiveHourUsedPct)"
              :style="{ width: `${Math.min(100, Math.max(0, q.fiveHourUsedPct ?? 0))}%` }"
            />
          </div>
        </div>

        <div class="meter">
          <div class="row">
            <span>
              本周额度
              <em v-if="q.estimated">（估算）</em>
            </span>
            <span class="fill" />
            <span>
              {{ q.weeklyUsedPct !== null ? `${q.weeklyUsedPct}%` : "未知" }}
              <template v-if="q.weeklyResetsAt">
                · 重置 {{ formatShortTime(q.weeklyResetsAt) }}
              </template>
            </span>
          </div>
          <div class="bar">
            <span
              :class="barClass(q.weeklyUsedPct)"
              :style="{ width: `${Math.min(100, Math.max(0, q.weeklyUsedPct ?? 0))}%` }"
            />
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
