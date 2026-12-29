// Software access proxy on the real browser and Caddy/WS route. The observer
// uses trusted keydown and Worklet replies on one page clock.
import { expect, test } from '@playwright/test'
import type { Page } from '@playwright/test'
import { writeFile } from 'node:fs/promises'
import { setTimeout as wait } from 'node:timers/promises'
import { browserLaunchOptions } from '../../playwright.config'

const CALIBRATION_HOLD_MS = 80
const CALIBRATION_RESOLUTION_MS = 20
const CALIBRATION_PAIRS = 5
const ACCESS_PAUSE_MS = 500
const ACCESS_ATTEMPT_FRACTION = 0.95
const MEASUREMENT_ATTEMPTS = 20

test.use({ launchOptions: { ...browserLaunchOptions,
  args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] } })

type AccessSample = { milliseconds: number; appliedHoldMs: number }
type AccessProbe = { pressedAt: number | null; capturedAt: number | null }
declare global { interface Window { accessProbe: AccessProbe } }

async function observer(page: Page) {
  let grantHoldMs = 0
  let appliedHoldMs = 0
  await page.addInitScript(() => {
    const sample: AccessProbe = { pressedAt: null, capturedAt: null }
    window.accessProbe = sample
    window.addEventListener('keydown', event => {
      if (event.isTrusted && event.code === 'Space' && !event.repeat) sample.pressedAt = performance.now()
    }, { capture: true })
    const Worklet = window.AudioWorkletNode
    window.AudioWorkletNode = class extends Worklet {
      constructor(...args: ConstructorParameters<typeof AudioWorkletNode>) {
        super(...args)
        this.port.addEventListener('message', event => {
          if (event.data?.type === 'capture_started') sample.capturedAt = performance.now()
        })
      }
    }
  })
  await page.routeWebSocket('**/ws', route => {
    const server = route.connectToServer()
    server.onMessage(async message => {
      if (typeof message === 'string' && JSON.parse(message).type === 'ptt_granted') {
        const start = performance.now()
        if (grantHoldMs) await wait(grantHoldMs)
        appliedHoldMs = grantHoldMs ? performance.now() - start : 0
      }
      route.send(message)
    })
  })
  await page.goto('/web/')
  await page.getByLabel('Channel', { exact: true }).fill(`TIMING.${crypto.randomUUID().replaceAll('-', '').toUpperCase()}`)
  await page.getByRole('button', { name: 'Connect', exact: true }).click()
  const ptt = page.getByRole('button', { name: 'Push to talk' })
  await expect(ptt).toBeEnabled()
  await page.getByRole('heading').focus()

  return async (holdMs: number): Promise<AccessSample> => {
    grantHoldMs = holdMs
    appliedHoldMs = 0
    await page.evaluate(() => { Object.assign(window.accessProbe, { pressedAt: null, capturedAt: null }) })
    await page.keyboard.down('Space')
    try {
      await page.waitForFunction(() => window.accessProbe.capturedAt !== null, null, { timeout: 3000 })
      const { pressedAt, capturedAt } = await page.evaluate(() => window.accessProbe)
      if (pressedAt === null || capturedAt === null || capturedAt < pressedAt) throw new Error('Invalid PTT access observation')
      return { milliseconds: capturedAt - pressedAt, appliedHoldMs }
    } finally {
      await page.keyboard.up('Space')
      await expect(ptt).toHaveText('Push to talk')
    }
  }
}

test('calibrate the PTT-to-Worklet access proxy', async ({ page }, testInfo) => {
  const measure = await observer(page)
  // The first press initializes the audio path. Compare controls in the same state.
  const warmup = await measure(0)
  await writeFile(testInfo.outputPath('ptt-calibration-warmup.json'), JSON.stringify(warmup))
  const pairs = []
  for (let i = 0; i < CALIBRATION_PAIRS; i++) {
    const a = await measure(0), repeat = await measure(0), delayed = await measure(CALIBRATION_HOLD_MS)
    pairs.push({ a, repeat, delayed, differenceMs: repeat.milliseconds - a.milliseconds,
      recoveredHoldMs: delayed.milliseconds - (a.milliseconds + repeat.milliseconds) / 2 })
  }
  await writeFile(testInfo.outputPath('ptt-calibration.json'), JSON.stringify(pairs))
  for (const pair of pairs) {
    expect(Math.abs(pair.differenceMs)).toBeLessThanOrEqual(CALIBRATION_RESOLUTION_MS)
    expect(Math.abs(pair.delayed.appliedHoldMs - CALIBRATION_HOLD_MS)).toBeLessThanOrEqual(CALIBRATION_RESOLUTION_MS)
    expect(Math.abs(pair.recoveredHoldMs - pair.delayed.appliedHoldMs)).toBeLessThanOrEqual(CALIBRATION_RESOLUTION_MS)
  }
})

test('measure loopback PTT access at the Worklet', async ({ page }, testInfo) => {
  const measure = await observer(page)
  const observations: AccessSample[] = []
  for (let i = 0; i < MEASUREMENT_ATTEMPTS; i++) observations.push(await measure(0))
  const sorted = observations.map(sample => sample.milliseconds).sort((a, b) => a - b)
  await writeFile(testInfo.outputPath('ptt-access.json'), JSON.stringify({
    observation: 'Keyboard press to main-thread receipt of capture_started',
    network: 'Local Caddy WebSocket without a hold', observations,
    p95Ms: sorted[Math.ceil(sorted.length * ACCESS_ATTEMPT_FRACTION) - 1],
    fractionWithinProductPause: sorted.filter(value => value <= ACCESS_PAUSE_MS).length / sorted.length,
  }))
})
