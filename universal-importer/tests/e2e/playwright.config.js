const { defineConfig, devices } = require('@playwright/test');

// Run against an already-running Flask app. Point UI_URL at another host/port
// (or a container) when needed; examples are in tests/e2e/README.md.
module.exports = defineConfig({
  testDir: '.',
  testMatch: '**/*.spec.js',
  outputDir: 'test-results',

  // The app keeps shared SQLite state, so keep the UI flow serial.
  fullyParallel: false,
  workers: 1,
  retries: process.env.CI ? 1 : 0,
  timeout: 120 * 1000,
  expect: { timeout: 15 * 1000 },

  reporter: [
    ['list'],
    ['html', { open: 'never', outputFolder: 'playwright-report' }],
  ],

  use: {
    baseURL: process.env.UI_URL || 'http://127.0.0.1:5000',
    actionTimeout: 15 * 1000,
    screenshot: 'only-on-failure',
    trace: 'retain-on-failure',
    video: 'retain-on-failure',
  },

  projects: [
    { name: 'chromium', use: { ...devices['Desktop Chrome'] } },
  ],
});
