/// <reference types="vitest/config" />
import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

/* 开发：npm run dev（/api 代理到本机 8000 端口的后端）；构建：npm run build → dist/，由 FastAPI 静态托管 */
export default defineConfig({
  plugins: [react()],
  base: "/",
  server: {
    proxy: { "/api": "http://127.0.0.1:8000" },
  },
  build: {
    outDir: "dist",
    emptyOutDir: true,
    sourcemap: false,
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.test.{ts,tsx}"],
    restoreMocks: false,
  },
});
