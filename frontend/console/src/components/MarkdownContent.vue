<script setup lang="ts">
import { computed, onMounted, ref, watch } from "vue";
import {
  getCachedRenderModule,
  loadRenderModule,
  renderSafeText,
  type RenderModule,
} from "../utils/markdown";

const props = defineProps<{
  text: string;
  fetchImageBlob?: (path: string) => Promise<Blob>;
}>();

const rootRef = ref<HTMLElement | null>(null);
const renderer = ref<RenderModule | null>(getCachedRenderModule());

const rendered = computed(() => renderSafeText(props.text, renderer.value));

onMounted(async () => {
  renderer.value = await loadRenderModule();
});

watch(
  () => [rootRef.value, rendered.value, props.fetchImageBlob] as const,
  ([root, content, fetchImageBlob], _, onCleanup) => {
    if (!root || content.mode !== "html" || !fetchImageBlob) return;

    const urls: string[] = [];
    let current = true;
    onCleanup(() => {
      current = false;
      urls.forEach((url) => URL.revokeObjectURL(url));
    });
    for (const image of root.querySelectorAll<HTMLImageElement>("img[data-orchestra-src]")) {
      const path = image.dataset.orchestraSrc;
      if (!path) continue;
      void fetchImageBlob(path).then((blob) => {
        if (!current) return;
        const url = URL.createObjectURL(blob);
        urls.push(url);
        image.src = url;
      }).catch(() => {
        if (!current) return;
        image.removeAttribute("src");
        image.alt = image.alt ? `${image.alt}（图片无法预览）` : "图片无法预览";
      });
    }
  },
  { flush: "post" },
);
</script>

<template>
  <!-- eslint-disable-next-line vue/no-v-html -- Sanitized strictly via static/render.js (DOMPurify); falls back to textContent -->
  <div
    v-if="rendered.mode === 'html'"
    ref="rootRef"
    class="orchestra-markdown"
    v-html="rendered.html"
  />
  <pre v-else class="plain-fallback">{{ rendered.plainText }}</pre>
</template>
