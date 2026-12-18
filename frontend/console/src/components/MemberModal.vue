<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type {
  MemberBody,
  MemberPatchPayload,
  MemberView,
  ModelDirectoryView,
  Vendor,
} from "../types/console";
import { removalBlockedReason, vendorLabel } from "../utils/timeline";
import ConsoleIcon from "./ConsoleIcon.vue";
import ModelEffortSelect from "./ModelEffortSelect.vue";
import { findModel, vendorDirectory } from "../utils/modelOptions";

const props = defineProps<{
  open: boolean;
  editingMember?: MemberView | null;
  directory?: ModelDirectoryView | null;
}>();

const emit = defineEmits<{
  close: [];
  add: [body: MemberBody];
  update: [payload: MemberPatchPayload];
  remove: [memberId: string];
}>();

const vendor = ref<Vendor>("claude");
const model = ref("");
const effort = ref("");
const name = ref("");
const confirmingRemoval = ref(false);

const removalBlocked = computed(() =>
  props.editingMember ? removalBlockedReason(props.editingMember) : null,
);

watch(
  [() => props.open, () => props.editingMember?.id],
  ([isOpen]) => {
    confirmingRemoval.value = false;
    if (!isOpen) return;
    const member = props.editingMember;
    if (member) {
      vendor.value = member.vendor;
      model.value = member.model ?? "";
      effort.value = member.effort ?? "";
      name.value = member.name ?? "";
    } else {
      vendor.value = "claude";
      model.value = "";
      effort.value = "";
      name.value = "";
    }
  },
);

const vendorInfo = computed(() => vendorDirectory(props.directory, vendor.value));

function handleVendorChange(): void {
  // Models and efforts are per vendor; a choice made for another vendor no longer applies.
  model.value = "";
  effort.value = "";
}

function handleSelection(patch: { model?: string | null; effort?: string | null }): void {
  if (patch.model !== undefined) model.value = patch.model ?? "";
  if (patch.effort !== undefined) effort.value = patch.effort ?? "";
}

function handleRemove(): void {
  if (!props.editingMember || removalBlocked.value) return;
  emit("remove", props.editingMember.id);
}

function handleSubmit(): void {
  const cleanModel = findModel(vendorInfo.value, model.value)?.id ?? (model.value.trim() || null);
  const cleanEffort = effort.value.trim() || null;
  const cleanName = name.value.trim() || null;

  if (props.editingMember) {
    emit("update", {
      memberId: props.editingMember.id,
      model: cleanModel,
      effort: cleanEffort,
      name: cleanName,
    });
  } else {
    emit("add", {
      vendor: vendor.value,
      model: cleanModel,
      effort: cleanEffort,
      name: cleanName,
    });
  }
}
</script>

<template>
  <div
    v-if="open"
    class="modal-scrim"
    role="dialog"
    aria-modal="true"
    :aria-label="editingMember ? '修改成员设置' : '添加群聊成员'"
    @click.self="emit('close')"
  >
    <div class="modal-card" style="max-width: 480px">
      <div class="row">
        <h3 style="margin: 0; font-size: 16px">
          {{ editingMember ? `设置 ${vendorLabel(editingMember.vendor)} 成员` : "添加群聊成员" }}
        </h3>
        <span class="fill" />
        <button type="button" class="icon-btn" aria-label="关闭" @click="emit('close')">
          <ConsoleIcon name="x" />
        </button>
      </div>

      <p v-if="editingMember" class="minor" style="margin: 8px 0 12px">
        修改型号、思考强度或显示名将在下一轮生效，不会中断当前历史上下文。
      </p>

      <form style="margin-top: 12px" @submit.prevent="handleSubmit">
        <template v-if="!editingMember">
          <label class="field-label" for="member-vendor-select">厂商</label>
          <select
            id="member-vendor-select"
            v-model="vendor"
            class="field-input"
            @change="handleVendorChange"
          >
            <option value="claude">Claude</option>
            <option value="codex">Codex</option>
            <option value="agy">Gemini (agy)</option>
          </select>
        </template>

        <ModelEffortSelect
          style="margin-top: 12px"
          :vendor="vendor"
          :directory="directory"
          :model="model || null"
          :effort="effort || null"
          id-prefix="member"
          @change="handleSelection"
        />

        <label class="field-label" for="member-name-input" style="margin-top: 12px">
          显示名称（可选）
        </label>
        <input
          id="member-name-input"
          v-model="name"
          type="text"
          class="field-input"
          placeholder="例如 架构师、审阅者…"
        />

        <div class="row" style="margin-top: 18px; justify-content: flex-end">
          <button type="button" class="pill-btn" @click="emit('close')">取消</button>
          <button type="submit" class="pill-btn allow">
            {{ editingMember ? "保存设置" : "添加成员" }}
          </button>
        </div>
      </form>

      <section v-if="editingMember" class="member-remove" aria-label="移除成员">
        <div v-if="!confirmingRemoval" class="row" style="margin-top: 18px">
          <button
            type="button"
            class="pill-btn deny"
            :disabled="removalBlocked !== null"
            :title="removalBlocked ?? undefined"
            @click="confirmingRemoval = true"
          >
            移除成员
          </button>
          <small v-if="removalBlocked" class="minor" role="note">{{ removalBlocked }}</small>
        </div>
        <div v-else class="member-remove-confirm" role="alertdialog" style="margin-top: 18px">
          <p class="minor" style="margin: 0 0 8px">
            它以前的回答会保留；移除后不能恢复，需要时可重新添加。
          </p>
          <div class="row" style="justify-content: flex-end">
            <button type="button" class="pill-btn" @click="confirmingRemoval = false">
              取消
            </button>
            <button
              type="button"
              class="pill-btn deny"
              :disabled="removalBlocked !== null"
              @click="handleRemove"
            >
              确认移除
            </button>
          </div>
        </div>
      </section>
    </div>
  </div>
</template>
