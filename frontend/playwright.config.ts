import { defineConfig, devices } from "@playwright/test";

// The browser tests run against the real API serving the built frontend, with
// Salesforce in memory (tests/e2e/serve.py). No Gmail, Claude or Salesforce call is made.
const PORT = 8765;
const BASE_URL = `http://127.0.0.1:${PORT}`;

export default defineConfig({
  testDir: "e2e",
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: "list",
  use: {
    baseURL: BASE_URL,
    viewport: { width: 1440, height: 900 },
    trace: "retain-on-failure",
  },
  projects: [{ name: "chromium", use: { ...devices["Desktop Chrome"], viewport: { width: 1440, height: 900 } } }],
  webServer: {
    command: "uv run --offline python ../tests/e2e/serve.py",
    url: `${BASE_URL}/api/overview`,
    env: { LEADOPS_E2E_PORT: String(PORT) },
    reuseExistingServer: false,
    timeout: 60_000,
  },
});
