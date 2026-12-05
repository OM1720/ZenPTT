import type { Page, TestInfo } from '@playwright/test'
import { createHash, randomUUID } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { verifyDebugTrace } from './debugTraceEvidence'

export async function enableDetailedTrace(page: Page, testInfo: TestInfo) {
  const identity = { run: randomUUID(), source: process.env.ZENPTT_BUILD_ID ?? 'unknown',
    method: createHash('sha256').update(readFileSync(testInfo.file)).digest('hex'),
    build: process.env.ZENPTT_BUILD_ID ?? 'unknown' }
  await testInfo.attach('detailed-trace-identity', { body: JSON.stringify({
    jobId: process.env.ZENPTT_TEST_JOB ?? 'unknown', testId: testInfo.testId, identity,
  }), contentType: 'application/json' })
  await page.evaluate(async identity => {
    const api = (window as Window & { zenpttDebugTrace?: { enable(identity: unknown): Promise<void> } }).zenpttDebugTrace
    if (!api) throw new Error('Detailed trace API unavailable')
    await api.enable(identity)
  }, identity)
  return identity
}

export async function closeDetailedTrace(page: Page, identity: { run: string; source: string; method: string; build: string }, finals: number[]) {
  const snapshot = await page.evaluate(async () => {
    const api = (window as Window & { zenpttDebugTrace?: { close(): Promise<void>; snapshot(): {
      records: { event: string; values: Record<string, unknown> }[]
    } } }).zenpttDebugTrace
    if (!api) throw new Error('Detailed trace API unavailable')
    await api.close()
    return api.snapshot()
  })
  verifyDebugTrace(snapshot, identity, [
    { event: 'producer', values: { action: 'enqueue' } },
    { event: 'producer', values: { action: 'stop' } },
    { event: 'terminal', values: { action: 'complete', success: true } },
  ])
  const stopped = snapshot.records.filter(record => record.event === 'producer' && record.values.action === 'stop')
    .map(record => record.values.final)
  if (JSON.stringify(stopped) !== JSON.stringify(finals)) throw new Error('Trace final counts differ from original wire')
}

// Call before page/context teardown. Failure is evidence too; never enable collection here.
export async function attachDiagnosticSnapshot(page: Page, testInfo: TestInfo) {
  try {
    const trace = await page.evaluate(async () => {
      const api = (window as Window & { zenpttDebugTrace?: {
        close(): Promise<void>; status(): { enabled: boolean; segment: string | null }; snapshot(): unknown
      } }).zenpttDebugTrace
      if (!api || !api.status().segment) return null
      if (api.status().enabled) await api.close()
      return api.snapshot()
    })
    if (trace) await testInfo.attach('detailed-local-trace', {
      body: JSON.stringify({ jobId: testInfo.testId, buildId: process.env.ZENPTT_BUILD_ID ?? 'unknown', trace }),
      contentType: 'application/json',
    })
  } catch {
    await testInfo.attach('detailed-trace-unavailable', { body: 'Trace collection failed', contentType: 'text/plain' })
  }
  try {
    const snapshot = await page.evaluate(() => {
      const api = (window as Window & { zenpttDiagnostics?: { snapshot(): unknown } }).zenpttDiagnostics
      return api ? { available: true, snapshot: api.snapshot() } : { available: false }
    })
    await testInfo.attach(`diagnostics-${testInfo.attachments.length}`, {
      body: JSON.stringify({ jobId: testInfo.testId, buildId: process.env.ZENPTT_BUILD_ID ?? 'unknown', ...snapshot }),
      contentType: 'application/json',
    })
  } catch {
    await testInfo.attach('diagnostics-unavailable', { body: JSON.stringify({
      jobId: testInfo.testId, buildId: process.env.ZENPTT_BUILD_ID ?? 'unknown', available: false,
    }), contentType: 'application/json' })
  }
}
