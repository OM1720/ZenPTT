// Restricts destructive restart acceptance to the named isolated web test stack.
// Reuses the browser configuration with the dedicated restart suite and timeout.
import { defineConfig } from '@playwright/test'
import config from './playwright.config'

const project = process.env.ZENPTT_WEB_TEST_PROJECT, job = process.env.ZENPTT_TEST_JOB
const owned = job && /^check-[a-z0-9-]+-web$/.test(job) && project === job
if (!owned || process.env.ZENPTT_WEB_URL !== 'http://127.0.0.1:18081') {
  throw new Error('Run restart checks through scripts/test-web.ps1 on the isolated production test stack.')
}

export default defineConfig({
  ...config,
  testDir: './tests/restart',
  projects: [{ name: 'restart' }],
  timeout: 50000,
  use: config.use,
})
