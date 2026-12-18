<script setup lang="ts">
import { computed } from "vue";
import type { ModelDirectoryView, Vendor } from "../types/console";
import {
  effortChoices,
  effortOptions,
  modelOptions,
  modelValue,
  vendorDirectory,
} from "../utils/modelOptions";
import SelectMenu from "./SelectMenu.vue";

const props = defineProps<{
  vendor: Vendor;
  directory?: ModelDirectoryView | null;
  model: string | null;
  effort: string | null;
  idPrefix: string;
  disabled?: boolean;
}>();

const emit = defineEmits<{
  change: [patch: { model?: string | null; effort?: string | null }];
}>();

const info = computed(() => vendorDirectory(props.directory, props.vendor));
const modelItems = computed(() => modelOptions(info.value, props.model));
const currentModel = computed(() => modelValue(info.value, props.model));
const effortItems = computed(() =>
  effortOptions(info.value, currentModel.value || null, props.effort),
);

function onModel(value: string): void {
  if (value === currentModel.value) return;
  const nextModel = value || null;
  const patch: { model?: string | null; effort?: string | null } = { model: nextModel };
  // An effort the new model does not offer would be rejected, so fall back to the default.
  if (props.effort && !effortChoices(info.value, nextModel).includes(props.effort)) {
    patch.effort = null;
  }
  emit("change", patch);
}

function onEffort(value: string): void {
  if (value === (props.effort ?? "")) return;
  emit("change", { effort: value || null });
}
</script>

<template>
  <div class="model-effort">
    <label class="field-label" :for="`${idPrefix}-model`">型号</label>
    <SelectMenu
      :id="`${idPrefix}-model`"
      :model-value="currentModel"
      :options="modelItems"
      label="型号"
      :disabled="disabled"
      @update:model-value="onModel"
    />
    <p v-if="info && info.models.length === 0" class="minor select-note">
      暂无可选型号，将使用厂商默认型号。{{ info.list_error }}
    </p>
    <label class="field-label" :for="`${idPrefix}-effort`">思考强度</label>
    <SelectMenu
      :id="`${idPrefix}-effort`"
      :model-value="effort ?? ''"
      :options="effortItems"
      label="思考强度"
      :disabled="disabled"
      @update:model-value="onEffort"
    />
  </div>
</template>
