import path from "node:path"
import react from "@vitejs/plugin-react"
import { defineConfig } from "vitest/config"

export default defineConfig({
  plugins: [react()],
  test: {
    globals: true,
    environment: "jsdom",
    setupFiles: ["./src/test/setup.ts"],
    include: ["src/**/*.{test,spec}.{ts,tsx}"],
    exclude: [
      "node_modules",
      "dist",
      "tests/**"
    ],
    pool: "threads",
    // Tests that assert on source text skip themselves: Stryker rewrites the
    // files it mutates, so their text no longer matches the checked-in source.
    env: { POLYWEB_SOURCE_INSTRUMENTED: "1" },
  },
  resolve: {
    alias: {
      "@": path.resolve(import.meta.dirname, "./src"),
    },
  },
})
