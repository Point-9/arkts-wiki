import { defineConfig } from "vitest/config";
import react from "@vitejs/plugin-react";

export default defineConfig({
  plugins: [react()],
  test: {
    environment: "jsdom",
    setupFiles: ["./web/test/setup.ts"],
    include: ["web/**/*.test.{ts,tsx}"],
    exclude: ["web/e2e/**", "node_modules/**", "work/**", "data/**", "sync/**"],
    css: true,
    clearMocks: true,
  },
});
