import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

// The API runs on 127.0.0.1:8000 (python -m leadops.api) and serves the built files
// itself. During development, Vite proxies /api to it; the proxy presents the API's own
// host and origin, because the API refuses the dev server's origin as cross-origin.
export default defineConfig({
  plugins: [react()],
  server: {
    host: "127.0.0.1",
    port: 5173,
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8000",
        changeOrigin: true,
        headers: { Origin: "http://127.0.0.1:8000" },
      },
    },
  },
  build: {
    outDir: "dist",
    // Fonts and images stay files: the API's content security policy allows only
    // same-origin resources, not data: URLs.
    assetsInlineLimit: 0,
  },
  test: {
    environment: "jsdom",
    // The browser tests in e2e/ run with Playwright (npm run test:e2e).
    include: ["src/**/*.test.{ts,tsx}"],
    setupFiles: ["./src/test/setup.ts"],
  },
});
