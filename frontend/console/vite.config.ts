import { resolve } from "node:path";
import { defineConfig } from "vite";
import vue from "@vitejs/plugin-vue";

export default defineConfig({
  plugins: [vue()],
  base: "./",
  build: {
    outDir: resolve(__dirname, "../../src/orchestra/console/static/v2"),
    emptyOutDir: true,
    rollupOptions: {
      input: resolve(__dirname, "app.html"),
      external: ["../js/api.js"],
    },
  },
  test: {
    environment: "jsdom",
    globals: false,
    include: ["tests/**/*.test.ts"],
  },
});
