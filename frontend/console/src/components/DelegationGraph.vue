<script setup lang="ts">
import { computed } from "vue";
import type { DelegationView, MemberView } from "../types/console";
import {
  layoutDelegationGraph,
  segmentPath,
  type GraphNode,
  type GraphRow,
  type GraphSegment,
} from "../utils/delegationGraph";
import { memberDisplayName, vendorClass, vendorLabel } from "../utils/timeline";

const props = withDefaults(
  defineProps<{
    delegations: readonly DelegationView[];
    members: readonly MemberView[];
    /** `compact` is the side panel; `full` has the longer captions and room for them. */
    mode?: "compact" | "full";
  }>(),
  { mode: "compact" },
);

const emit = defineEmits<{ select: [askId: string] }>();

const full = computed(() => props.mode === "full");
const layout = computed(() =>
  layoutDelegationGraph(
    props.delegations,
    full.value
      ? { rowHeight: 30, laneWidth: 20, radius: 5, padX: 14 }
      : { rowHeight: 26, laneWidth: 13, radius: 5, padX: 9 },
  ),
);
const nodeRadius = computed(() => (full.value ? 5 : 4));

const byId = computed(() => new Map(props.delegations.map((d) => [d.ask_id, d])));

function laneClass(vendor: string): string {
  return `dg-${vendorClass(vendor as DelegationView["target"])}`;
}

function segmentClass(seg: GraphSegment): string[] {
  if (seg.type === "main") return ["dg-path", "dg-main"];
  const classes = ["dg-path", laneClass(seg.vendor)];
  if (seg.type === "lane" || seg.type === "fork") {
    if (seg.style === "faint") classes.push("dg-faint");
    if (seg.style === "dashed") classes.push("dg-dashed");
  }
  return classes;
}

function nodeClass(n: GraphNode): string[] {
  if (n.kind === "turn") return ["dg-node", "dg-turn"];
  if (n.kind === "merge") return ["dg-node", "dg-merge"];
  return ["dg-node", "dg-dot", n.red ? "dg-red" : laneClass(n.vendor ?? "claude")];
}

function memberName(id: string | null): string {
  if (id === null) return "";
  return memberDisplayName(
    props.members.find((m) => m.id === id),
    id,
  );
}

function target(d: DelegationView): string {
  const bits = [vendorLabel(d.target)];
  if (full.value) {
    if (d.model) bits.push(d.model);
    if (d.effort) bits.push(d.effort);
  }
  return bits.join(" · ");
}

/** One caption per line of a row: what the delegation did at that event. */
function captions(row: GraphRow): { ask: string; text: string }[] {
  return row.asks.map((id, i) => {
    const d = byId.value.get(id);
    if (!d) return { ask: id, text: id };
    const head = i === 0 && full.value ? `${memberName(row.member)} ` : "";
    if (row.kind === "fork") {
      const via = d.continue_from ? `（续 ${d.continue_from}）` : "";
      return { ask: id, text: `${head}${i === 0 ? "发起 " : ""}${id} → ${target(d)}${via}` };
    }
    if (row.kind === "merge") {
      return {
        ask: id,
        text: `${id} 已交回 · ${vendorLabel(d.target)}${
          i === 0 && full.value ? ` → ${memberName(row.member)}` : ""
        }`,
      };
    }
    if (d.status === "failed") {
      return { ask: id, text: `${id} 失败${d.reason ? `：${d.reason}` : ""}` };
    }
    const denied = d.denied_count ?? 0;
    const refused =
      denied > 0 ? `，被拒 ${denied} 条${d.denied?.length ? `：${d.denied.join("、")}` : ""}` : "";
    const word = d.status === "cancelled" ? "已取消" : "完成";
    const wait = d.status === "done_unclaimed" ? "待取" : "";
    return { ask: id, text: `${id} ${word}${wait}${refused}` };
  });
}

const rowsWithText = computed(() =>
  layout.value.rows.map((row) => ({ row, lines: captions(row) })),
);
</script>

<template>
  <div class="dg" :class="{ 'dg-full': full }" data-testid="delegation-graph">
    <svg
      class="dg-svg"
      :width="layout.width"
      :height="layout.height"
      :style="{ width: `${layout.width}px`, height: `${layout.height}px` }"
      :viewBox="`0 0 ${layout.width} ${layout.height}`"
      aria-hidden="true"
    >
      <path
        v-for="(seg, i) in layout.segments"
        :key="`s${i}`"
        :class="segmentClass(seg)"
        :d="segmentPath(seg, layout)"
      />
      <g
        v-for="(n, i) in layout.nodes"
        :key="`n${i}`"
        class="dg-hit"
        @click="emit('select', n.asks[0] ?? '')"
      >
        <circle
          :class="nodeClass(n)"
          :cx="n.x"
          :cy="n.y"
          :r="n.kind === 'merge' ? nodeRadius + 0.5 : nodeRadius"
        />
      </g>
    </svg>
    <div class="dg-labels">
      <div v-for="entry in rowsWithText" :key="entry.row.index" class="dg-row">
        <button
          v-for="line in entry.lines"
          :key="line.ask + entry.row.kind"
          type="button"
          class="dg-line"
          :style="{ height: `${layout.rowHeight}px` }"
          :title="line.text"
          @click="emit('select', line.ask)"
        >
          {{ line.text }}
        </button>
      </div>
    </div>
  </div>
</template>
