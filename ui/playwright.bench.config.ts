import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "bench",
  globalSetup: "./e2e/leftovers.ts",
  globalTeardown: "./e2e/leftovers.ts",
  workers: 1,
  reporter: [["list"]],
});
