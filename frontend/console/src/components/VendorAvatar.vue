<script setup lang="ts">
import { computed } from "vue";
import type { Vendor } from "../types/console";
import { vendorClass, vendorLabel } from "../utils/timeline";

const props = withDefaults(
  defineProps<{
    vendor: Vendor;
    withFace?: boolean;
  }>(),
  {
    withFace: true,
  },
);

const cls = computed(() => vendorClass(props.vendor));
const label = computed(() => vendorLabel(props.vendor));
const rayAngles = Array.from({ length: 11 }, (_, i) => ({
  angle: (i * 360) / 11,
  y2: i % 3 ? 2 : 3,
}));
</script>

<template>
  <span :class="withFace ? ['face', cls] : cls" :aria-label="label">
    <svg viewBox="0 0 24 24" :class="cls" aria-hidden="true">
      <g
        v-if="vendor === 'claude'"
        stroke="currentColor"
        stroke-linecap="round"
        stroke-width="2.25"
      >
        <path
          v-for="ray in rayAngles"
          :key="ray.angle"
          :transform="`rotate(${ray.angle} 12 12)`"
          :d="`M12 10L12 ${ray.y2}`"
        />
      </g>
      <g
        v-else-if="vendor === 'codex'"
        fill="none"
        stroke="currentColor"
        stroke-width="2.1"
        stroke-linejoin="round"
        stroke-linecap="round"
      >
        <path d="M8 5L2 12L8 19M16 5L22 12L16 19M14 4L10 20" />
      </g>
      <path
        v-else
        fill="currentColor"
        d="M12 0Q13.5 10.5 24 12Q13.5 13.5 12 24Q10.5 13.5 0 12Q10.5 10.5 12 0"
      />
    </svg>
  </span>
</template>
