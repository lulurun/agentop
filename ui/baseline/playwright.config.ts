// Tooling for the Default-appearance baseline; not part of the app build or the e2e suite.
import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: ".",
  testMatch: "capture.spec.ts",
  globalSetup: "../e2e/leftovers.ts",
  globalTeardown: "../e2e/leftovers.ts",
  timeout: 600_000,
  workers: 3,
  reporter: [["list"]],
  use: { actionTimeout: 20_000 },
});
