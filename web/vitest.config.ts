// Selects browser source-level unit suites, including protocol, recovery, and audio-worklet checks.
import { defineConfig } from 'vitest/config'

export default defineConfig({
  test: { include: ['src/**/*.test.ts', 'tests/audioRenderProbe.test.ts'], testTimeout: 5000 },
})
