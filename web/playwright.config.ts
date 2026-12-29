// Configures serial Chrome acceptance suites against the supplied web endpoint.
// Separates audio tests and retains traces on failure.
import { defineConfig } from '@playwright/test'

// The operator may select an already qualified Chrome outside its default install path.
export const browserLaunchOptions = { executablePath: process.env.ZENPTT_CHROME_EXECUTABLE }

export default defineConfig({
  testDir: './tests',
  outputDir: process.env.ZENPTT_PLAYWRIGHT_OUTPUT,
  fullyParallel: false,
  workers: 1,
  timeout: 30000,
  projects: [
    { name: 'browser', testMatch: '**/browser/*.spec.ts' },
    { name: 'timing', testMatch: '**/timing/*.spec.ts' },
  ],
  use: {
    channel: 'chrome',
    launchOptions: browserLaunchOptions,
    baseURL: process.env.ZENPTT_WEB_URL ?? 'http://127.0.0.1:5173',
    trace: 'retain-on-failure',
  },
})
