// Selects the native/WASM codec interoperability suite and its bounded execution timeout.
import { defineConfig } from 'vitest/config'

export default defineConfig({ test: { include: ['tests/codec.test.ts'], testTimeout: 15000 } })
