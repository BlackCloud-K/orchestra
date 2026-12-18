<script setup lang="ts">
import { ref, watch } from "vue";

const props = defineProps<{
  upload: string;
  name: string;
  fetchImageBlob?: (path: string) => Promise<Blob>;
}>();

const imageUrl = ref("");

watch(
  () => [props.upload, props.fetchImageBlob] as const,
  ([upload, fetchImageBlob], _, onCleanup) => {
    imageUrl.value = "";
    if (!fetchImageBlob) return;
    let current = true;
    onCleanup(() => {
      current = false;
      if (imageUrl.value) URL.revokeObjectURL(imageUrl.value);
    });
    void fetchImageBlob(upload).then((blob) => {
      if (current) imageUrl.value = URL.createObjectURL(blob);
    }).catch(() => {
      // Non-image uploads keep their existing attachment label.
    });
  },
  { immediate: true },
);
</script>

<template>
  <img v-if="imageUrl" class="console-upload-image" :src="imageUrl" :alt="name">
</template>
