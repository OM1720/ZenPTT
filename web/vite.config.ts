// Configures the React build under /web/, its version stamp, and same-origin development proxies.
import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import { readFileSync } from 'node:fs'

const { version } = JSON.parse(readFileSync(new URL('./package.json', import.meta.url), 'utf8')) as { version: string }
const buildIdentity = new Date().toISOString()

export default defineConfig({
  base: '/web/',
  plugins: [react()],
  define: { 'import.meta.env.VITE_WEB_BUILD': JSON.stringify(`${version}-${buildIdentity}`) },
  server: {
    host: '127.0.0.1',
    port: 5173,
    strictPort: true,
    proxy: {
      '/app/': { target: process.env.ZENPTT_DEV_PROXY ?? 'http://127.0.0.1:8080' },
      '/ws': { target: process.env.ZENPTT_DEV_PROXY ?? 'http://127.0.0.1:8080', ws: true },
      '/health': { target: process.env.ZENPTT_DEV_PROXY ?? 'http://127.0.0.1:8080' },
      '/diagnostics': { target: process.env.ZENPTT_DEV_PROXY ?? 'http://127.0.0.1:8080' },
    },
  },
})
