import { defineConfig } from "vitest/config";

export default defineConfig({
  test: {
    environment: "jsdom",
    include: ["src/budget/bridge.test.ts"],
    coverage: {
      enabled: true,
      provider: "v8",
      allowExternal: true,
      include: ["../hestia/budget/static/complete.js"],
      reportsDirectory: "../.coverage.bridge",
      reporter: ["text-summary", ["lcovonly", { projectRoot: ".." }]],
      thresholds: { lines: 100, branches: 100 },
    },
  },
});
