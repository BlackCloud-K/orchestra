<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, ref } from "vue";
import type {
  MemberPatchPayload,
  MemberView,
  ModelDirectoryView,
} from "../types/console";
import {
  moveNextTo,
  recipientsFromOrder,
  shiftInOrder,
} from "../utils/recipients";
import { memberDisplayName, vendorClass, vendorLabel } from "../utils/timeline";
import ConsoleIcon from "./ConsoleIcon.vue";
import ModelEffortSelect from "./ModelEffortSelect.vue";
import VendorAvatar from "./VendorAvatar.vue";

/** Pointer travel (px) before a press on a chip becomes a drag instead of a click. */
const DRAG_THRESHOLD = 5;

const props = defineProps<{
  members: readonly MemberView[];
  /** Display order of all members, left to right. */
  order: readonly string[];
  /** Selected recipients in speaking order. */
  selected: readonly string[];
  directory?: ModelDirectoryView | null;
  disabled?: boolean;
}>();

const emit = defineEmits<{
  change: [value: { order: string[]; selected: string[] }];
  updateMember: [payload: MemberPatchPayload];
  addMember: [];
}>();

const barRef = ref<HTMLElement | null>(null);
const openId = ref<string | null>(null);
const draggingId = ref<string | null>(null);
const dropTarget = ref<{ id: string; side: "before" | "after" } | null>(null);
const nameDraft = ref("");
let lastNamePushed: string | null = null;

interface PressState {
  id: string;
  pointerId: number;
  startX: number;
  startY: number;
  active: boolean;
}
let press: PressState | null = null;
let suppressClick = false;

const memberById = computed(() => new Map(props.members.map((m) => [m.id, m])));
const selectedSet = computed(() => new Set(props.selected));
const orderedMembers = computed(() =>
  props.order.map((id) => memberById.value.get(id)).filter((m): m is MemberView => Boolean(m)),
);
const openMember = computed(() => (openId.value ? memberById.value.get(openId.value) : undefined));

function commit(order: readonly string[], selected: ReadonlySet<string>): void {
  emit("change", {
    order: [...order],
    selected: recipientsFromOrder(order, selected),
  });
}

function toggleSelected(memberId: string): void {
  const next = new Set(selectedSet.value);
  if (next.has(memberId)) next.delete(memberId);
  else next.add(memberId);
  commit(props.order, next);
}

function onDocumentPointerDown(event: Event): void {
  const target = event.target;
  if (!(target instanceof Element)) return;
  if (!target.closest(".chip-slot.open")) closePopover();
}

function openPopover(memberId: string): void {
  const member = memberById.value.get(memberId);
  openId.value = memberId;
  nameDraft.value = member?.name ?? "";
  lastNamePushed = null;
  document.addEventListener("pointerdown", onDocumentPointerDown, true);
}

function closePopover(): void {
  if (openId.value === null) return;
  commitName();
  openId.value = null;
  document.removeEventListener("pointerdown", onDocumentPointerDown, true);
}

function commitName(): void {
  const member = openMember.value;
  if (!member) return;
  const next = nameDraft.value.trim();
  if (next === (lastNamePushed ?? member.name ?? "")) return;
  lastNamePushed = next;
  emit("updateMember", { memberId: member.id, name: next || null });
}

function onChipClick(memberId: string): void {
  if (suppressClick) {
    suppressClick = false;
    return;
  }
  if (props.disabled) return;
  if (openId.value === memberId) closePopover();
  else {
    closePopover();
    openPopover(memberId);
  }
}

function chipElements(): HTMLElement[] {
  return Array.from(barRef.value?.querySelectorAll<HTMLElement>(".chip[data-member-id]") ?? []);
}

/** Nearest other chip to the pointer; the side comes from which half of it the pointer is on. */
function computeDropTarget(
  draggedId: string,
  x: number,
  y: number,
): { id: string; side: "before" | "after" } | null {
  let best: { id: string; side: "before" | "after"; dist: number } | null = null;
  for (const el of chipElements()) {
    const id = el.dataset.memberId;
    if (!id || id === draggedId) continue;
    const rect = el.getBoundingClientRect();
    const cx = rect.left + rect.width / 2;
    const cy = rect.top + rect.height / 2;
    const dist = Math.hypot(x - cx, (y - cy) * 2);
    if (!best || dist < best.dist) {
      best = { id, side: x < cx ? "before" : "after", dist };
    }
  }
  return best ? { id: best.id, side: best.side } : null;
}

function onPointerDown(event: PointerEvent, memberId: string): void {
  if (props.disabled) return;
  if (event.pointerType === "mouse" && event.button !== 0) return;
  suppressClick = false;
  press = {
    id: memberId,
    pointerId: event.pointerId,
    startX: event.clientX,
    startY: event.clientY,
    active: false,
  };
}

function onPointerMove(event: PointerEvent): void {
  if (!press || event.pointerId !== press.pointerId) return;
  if (!press.active) {
    const travelled = Math.hypot(event.clientX - press.startX, event.clientY - press.startY);
    if (travelled < DRAG_THRESHOLD) return;
    press.active = true;
    draggingId.value = press.id;
    closePopover();
    const el = event.currentTarget;
    if (el instanceof HTMLElement && typeof el.setPointerCapture === "function") {
      try {
        el.setPointerCapture(event.pointerId);
      } catch {
        // Capture is best effort; the drag still works while the pointer stays over the bar.
      }
    }
  }
  dropTarget.value = computeDropTarget(press.id, event.clientX, event.clientY);
}

function endPress(commitDrop: boolean): void {
  const state = press;
  const target = dropTarget.value;
  press = null;
  draggingId.value = null;
  dropTarget.value = null;
  if (!state || !state.active) return;
  // The click that follows a drag release must not open the popover.
  suppressClick = true;
  setTimeout(() => {
    suppressClick = false;
  }, 0);
  if (commitDrop && target) {
    const next = moveNextTo(props.order, state.id, target.id, target.side);
    if (next.some((id, idx) => id !== props.order[idx])) {
      commit(next, selectedSet.value);
    }
  }
}

function onPointerUp(event: PointerEvent): void {
  if (!press || event.pointerId !== press.pointerId) return;
  endPress(true);
}

function onPointerCancel(): void {
  endPress(false);
}

function onChipKeydown(event: KeyboardEvent, memberId: string): void {
  if (props.disabled) return;
  const modified = event.altKey || event.ctrlKey || event.metaKey;
  if (modified && (event.key === "ArrowLeft" || event.key === "ArrowRight")) {
    event.preventDefault();
    const next = shiftInOrder(props.order, memberId, event.key === "ArrowLeft" ? -1 : 1);
    if (next.some((id, idx) => id !== props.order[idx])) commit(next, selectedSet.value);
    return;
  }
  if (event.key === "Escape" && openId.value !== null) {
    event.preventDefault();
    event.stopPropagation();
    closePopover();
  }
}

/** Enter or Space on the name opens the settings; the checkbox keeps Space for itself. */
function onNameKeydown(event: KeyboardEvent, memberId: string): void {
  if (props.disabled) return;
  if (event.altKey || event.ctrlKey || event.metaKey) return;
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    onChipClick(memberId);
  }
}

function onCheckClick(event: MouseEvent): void {
  event.stopPropagation();
  // A drag that ends on the checkbox must not also toggle it.
  if (suppressClick) {
    suppressClick = false;
    event.preventDefault();
  }
}

function onCheckChange(memberId: string): void {
  if (props.disabled) return;
  toggleSelected(memberId);
}

function onPopoverKeydown(event: KeyboardEvent): void {
  if (event.key !== "Escape") return;
  event.preventDefault();
  event.stopPropagation();
  const id = openId.value;
  closePopover();
  if (id) {
    void nextTick(() =>
      barRef.value
        ?.querySelector<HTMLElement>(`.chip[data-member-id="${id}"] .chip-name`)
        ?.focus(),
    );
  }
}

function onMemberChange(patch: { model?: string | null; effort?: string | null }): void {
  const member = openMember.value;
  if (!member) return;
  emit("updateMember", { memberId: member.id, ...patch });
}

function chipTitle(m: MemberView): string {
  if (m.status === "unavailable") return m.reason ?? "不可用";
  return `${memberDisplayName(m, m.id)}（点击名称设置，拖动或 Alt+方向键调整位置）`;
}

onBeforeUnmount(() => {
  document.removeEventListener("pointerdown", onDocumentPointerDown, true);
});
</script>

<template>
  <div ref="barRef" class="chip-bar" role="group" aria-label="收件人">
    <div
      v-for="m in orderedMembers"
      :key="m.id"
      class="chip-slot"
      :class="{
        open: openId === m.id,
        'drop-before': dropTarget?.id === m.id && dropTarget.side === 'before',
        'drop-after': dropTarget?.id === m.id && dropTarget.side === 'after',
      }"
    >
      <div
        class="chip row"
        :class="[
          vendorClass(m.vendor),
          { selected: selectedSet.has(m.id), dragging: draggingId === m.id },
        ]"
        :data-member-id="m.id"
        role="group"
        :aria-label="memberDisplayName(m, m.id)"
        :title="chipTitle(m)"
        @click="onChipClick(m.id)"
        @keydown="onChipKeydown($event, m.id)"
        @pointerdown="onPointerDown($event, m.id)"
        @pointermove="onPointerMove"
        @pointerup="onPointerUp"
        @pointercancel="onPointerCancel"
      >
        <input
          type="checkbox"
          class="chip-check"
          :checked="selectedSet.has(m.id)"
          :disabled="disabled"
          :aria-label="`本条消息发给 ${memberDisplayName(m, m.id)}`"
          @click="onCheckClick"
          @change="onCheckChange(m.id)"
        />
        <VendorAvatar :vendor="m.vendor" :with-face="false" />
        <span
          class="chip-name truncate"
          tabindex="0"
          role="button"
          aria-haspopup="dialog"
          :aria-expanded="openId === m.id"
          @keydown="onNameKeydown($event, m.id)"
        >{{ memberDisplayName(m, m.id) }}</span>
      </div>

      <div
        v-if="openId === m.id"
        class="member-popover"
        role="dialog"
        :aria-label="`${memberDisplayName(m, m.id)} 设置`"
        @keydown="onPopoverKeydown"
      >
        <label class="popover-check">
          <input
            type="checkbox"
            :checked="selectedSet.has(m.id)"
            @change="toggleSelected(m.id)"
          />
          <span>本条消息发给 {{ memberDisplayName(m, m.id) }}</span>
        </label>
        <p v-if="m.status === 'unavailable'" class="minor popover-warn">
          {{ m.reason ?? "当前不可用" }}
        </p>
        <ModelEffortSelect
          :vendor="m.vendor"
          :directory="directory"
          :model="m.model"
          :effort="m.effort"
          :id-prefix="`chip-${m.id}`"
          @change="onMemberChange"
        />
        <label class="field-label" :for="`chip-${m.id}-name`">显示名称</label>
        <input
          :id="`chip-${m.id}-name`"
          v-model="nameDraft"
          type="text"
          class="field-input"
          :placeholder="vendorLabel(m.vendor)"
          @keydown.enter.prevent="commitName"
          @blur="commitName"
        />
        <p class="minor popover-note">型号、思考强度和名称从下一轮生效。</p>
      </div>
    </div>

    <button
      type="button"
      class="chip-add"
      aria-label="添加成员"
      title="添加成员"
      :disabled="disabled"
      @click="emit('addMember')"
    >
      <ConsoleIcon name="plus" />
    </button>
  </div>
</template>
