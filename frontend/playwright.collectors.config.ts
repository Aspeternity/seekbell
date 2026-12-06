import { defineConfig, devices } from '@playwright/test'
export default defineConfig({
  testDir: './tests/collectors',
  outputDir: 'test-results-collectors',
  workers: 1,
  fullyParallel: false,
  forbidOnly: true,
  retries: 0,
  use: {
    baseURL: 'http://127.0.0.1:8029',
    trace: 'retain-on-failure',
    timezoneId: 'Asia/Shanghai',
  },
  projects: [
    { name: 'desktop', use: { viewport: { width: 1440, height: 1000 } } },
    { name: 'mobile', use: { ...devices['iPhone 13'], defaultBrowserType: 'chromium' } },
  ],
  webServer: {
    command: 'cd .. && uv run --frozen python scripts/run_web_smoke.py --runtime --port 8029',
    url: 'http://127.0.0.1:8029/health/ready',
    reuseExistingServer: false,
  },
})
