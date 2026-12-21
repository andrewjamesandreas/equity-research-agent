import { defineConfig, devices } from "@playwright/test";
import { randomBytes } from "node:crypto";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { apiPort, apiURL, baseURL, frontendPort } from "./tests/server-config";

const frontend = dirname(fileURLToPath(import.meta.url));
const repository = resolve(frontend, "..");

export default defineConfig({
  testDir: "./tests",
  testMatch: "**/*.spec.ts",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  timeout: 30_000,
  use: {
    ...devices["Desktop Chrome"],
    baseURL,
    ignoreHTTPSErrors: true,
    timezoneId: "Europe/London",
    trace: "retain-on-failure",
    screenshot: "only-on-failure",
  },
  webServer: [
    {
      command: `${resolve(repository, ".venv/bin/python")} tests/fixtures/api.py --port ${apiPort}`,
      cwd: frontend,
      url: `${apiURL}/__test/health`,
      reuseExistingServer: false,
      gracefulShutdown: { signal: "SIGTERM", timeout: 10_000 },
      timeout: 120_000,
      env: {
        PYTHONPATH: resolve(repository, "src"),
        LITELLM_MASTER_KEY: "sk-browser-tests",
        SECRET_KEY: randomBytes(32).toString("hex"),
        BROWSER_ORIGIN: baseURL,
        PUBLIC_REGISTRATION_ENABLED: "false",
        GOOGLE_APPLICATION_CREDENTIALS: "/dev/null",
        GEMINI_API_KEY: "browser-tests",
      },
    },
    {
      command: `npm run dev -- --port ${frontendPort}`,
      cwd: frontend,
      url: baseURL,
      ignoreHTTPSErrors: true,
      reuseExistingServer: false,
      timeout: 120_000,
      env: { RESEARCH_API_TARGET: apiURL },
    },
  ],
});
