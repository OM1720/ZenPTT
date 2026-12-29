// Checks settings navigation, microphone/history persistence, accessibility, and responsive layout.
// Verifies that changing screens preserves membership/playback and releases local PTT input.
import { attachDiagnosticSnapshot } from '../diagnosticSnapshot'
import { expect, test } from '@playwright/test'
import { browserLaunchOptions } from '../../playwright.config'
import { execFileSync } from 'node:child_process'
import { fileURLToPath } from 'node:url'

test.use({ launchOptions: { ...browserLaunchOptions, args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] } })

test('server policy controls detailed trace uploads in an open tab', async ({ page }) => {
  test.setTimeout(85_000)
  let enabled = false
  const project = process.env.ZENPTT_WEB_TEST_PROJECT
  if (project) expect(project).toMatch(/^check-[a-z0-9-]+-web$/)
  const setPolicy = (value: boolean) => {
    if (value) enabled = true
    if (project) {
      execFileSync('docker', ['compose', '-p', project, '--env-file', 'server.local.env',
        '-f', 'compose.yaml', '-f', 'web/compose.test.yaml', 'exec', '-T', 'zenptt-server',
        'python', '-m', 'app.diagnostic_policy', value ? 'on' : 'off'],
      { cwd: fileURLToPath(new URL('../../../', import.meta.url)), timeout: 10_000 })
    }
    enabled = value
  }
  if (!project) await page.route('**/diagnostics/policy', route => route.fulfill({ json: { enabled } }))
  try {
    await page.goto('/web/')
    await page.getByRole('button', { name: 'Settings', exact: true }).click()
    const diagnostics = page.getByRole('region', { name: 'Diagnostics', exact: true })
    const status = diagnostics.getByRole('status')
    await expect(diagnostics.getByRole('switch')).toHaveCount(0)
    await expect(diagnostics.getByRole('button')).toHaveCount(0)
    await expect(status).toHaveText('Log collection off')
    let pongs = 0, uploads = 0
    page.on('websocket', socket => socket.on('framereceived', ({ payload }) => {
      if (typeof payload === 'string' && JSON.parse(payload).type === 'pong') pongs++
    }))
    page.on('request', request => { if (new URL(request.url()).pathname === '/diagnostics') uploads++ })
    await page.getByRole('button', { name: 'Home', exact: true }).click()
    const room = 'DIAGNOSTICS.' + crypto.randomUUID().replaceAll('-', '').toUpperCase()
    await page.getByLabel('Channel', { exact: true }).fill(room)
    await page.getByRole('button', { name: 'Connect', exact: true }).click()
    await expect(page.getByRole('button', { name: 'Push to talk' })).toBeEnabled()
    setPolicy(true)
    await page.getByRole('button', { name: 'Settings', exact: true }).click()
    await expect(status).toHaveText('Log collection on', { timeout: 30_000 })
    await expect.poll(() => uploads).toBeGreaterThan(0)
    await expect.poll(() => diagnosticSnapshot(page)).toMatchObject({ pending: false })
    const idleUploads = uploads, idlePongs = pongs
    await expect.poll(() => pongs - idlePongs, { timeout: 15_000 }).toBeGreaterThanOrEqual(4)
    expect(await diagnosticSnapshot(page)).toMatchObject({ pending: false })
    expect(uploads).toBe(idleUploads)
    const posted = page.waitForResponse(response => new URL(response.url()).pathname === '/diagnostics'
      && response.request().postDataJSON()?.events?.some((entry: { trace?: { values: { reason?: string } } }) =>
        entry.trace?.values.reason === 'lifecycle'))
    await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')))
    const response = await posted
    const packet = response.request().postDataJSON()
    expect(response.status()).toBe(201)
    expect(await response.json()).toEqual({ report_id: packet.batchId })
    expect(packet.events).toContainEqual(expect.objectContaining({
      event: 'web_trace', trace: expect.objectContaining({
        event: 'transport', values: expect.objectContaining({ action: 'retry', reason: 'lifecycle',
          timestamp: expect.any(Number), rtt: expect.any(Number) }),
      }),
    }))
    expect(JSON.stringify(packet)).not.toContain(room)
    setPolicy(false)
    await expect(status).toHaveText('Log collection off', { timeout: 30_000 })
    expect(await diagnosticSnapshot(page)).toMatchObject({ pending: false, events: [], inFlight: null })
    await page.reload()
    await page.getByRole('button', { name: 'Settings', exact: true }).click()
    await expect(status).toHaveText('Log collection off')
  } finally { if (enabled) setPolicy(false) }
})

function diagnosticSnapshot(page: import('@playwright/test').Page) {
  return page.evaluate(() => (window as Window & typeof globalThis & {
    zenpttDiagnostics: { snapshot(): unknown }
  }).zenpttDiagnostics.snapshot())
}

test('diagnostic batches survive reload only in the same collection', async ({ page }) => {
  const firstCollection = crypto.randomUUID()
  const nextCollection = crypto.randomUUID()
  let collectionId = firstCollection
  let acknowledge = false
  const packets: Array<{ batchId: string; collectionId: string; events: unknown[] }> = []
  await page.route('**/diagnostics/policy', route => route.fulfill({ json: { enabled: true, collectionId } }))
  await page.route('**/diagnostics', async route => {
    const packet = route.request().postDataJSON()
    packets.push(packet)
    await route.fulfill(acknowledge
      ? { status: 201, json: { report_id: packet.batchId } }
      : { status: 503 })
  })
  await page.goto('/web/')
  await expect.poll(() => packets.length).toBeGreaterThan(0)
  const original = packets[0]
  if (!original) throw new Error('No diagnostic batch was captured before reload')
  expect(original.collectionId).toBe(firstCollection)
  acknowledge = true
  await page.reload()
  await expect.poll(() => packets.slice(1)).toContainEqual(original)
  await expect.poll(() => diagnosticSnapshot(page)).toMatchObject({ pending: false })
  collectionId = nextCollection
  acknowledge = false
  await page.evaluate(() => window.dispatchEvent(new Event('online')))
  await expect.poll(() => packets.some(packet => packet.collectionId === nextCollection)).toBe(true)
  expect(packets.find(packet => packet.collectionId === nextCollection)?.batchId).not.toBe(original.batchId)
})

test('Settings preserves membership; microphone and history survive reload', async ({ page }, testInfo) => {
  await page.addInitScript(() => {
    const probe = { joins: 0, contexts: 0 }
    Object.assign(window, { uiProbe: probe })
    const Worklet = window.AudioWorkletNode
    window.AudioWorkletNode = class extends Worklet {
      constructor(...args: ConstructorParameters<typeof AudioWorkletNode>) {
        super(...args)
        probe.contexts++
      }
    }
    const Socket = window.WebSocket
    window.WebSocket = class extends Socket {
      send(data: Parameters<WebSocket['send']>[0]) {
        if (typeof data === 'string' && JSON.parse(data).type === 'join') probe.joins++
        super.send(data)
      }
    }
  })
  const room = `SETTINGS.${crypto.randomUUID().replaceAll('-', '').toUpperCase()}`
  await page.goto('/web/')
  await page.getByLabel('Channel', { exact: true }).fill(room)
  await page.getByRole('button', { name: 'Connect', exact: true }).click()
  await expect(page.getByRole('status', { name: 'Connection status' })).toContainText('Connected')
  await expect(page.getByRole('button', { name: 'Push to talk' })).toBeEnabled()
  await page.getByRole('button', { name: 'Settings', exact: true }).click()
  const readProbe = () => page.evaluate(() => (window as unknown as { uiProbe: { joins: number; contexts: number } }).uiProbe)
  await expect(page.getByRole('textbox', { name: 'Server', exact: true })).toHaveAttribute('readonly', '')
  await page.getByRole('button', { name: 'Ping', exact: true }).click()
  await expect(page.getByRole('status', { name: 'Ping result' })).toContainText(/Ping: \d+ ms/)
  const select = page.getByLabel('Microphone', { exact: true })
  const device = await select.locator('option').nth(1).getAttribute('value')
  expect(device).toBeTruthy()
  await select.selectOption(device!)
  await expect(select).toBeEnabled()
  await expect(select).toHaveValue(device!)
  expect(await readProbe()).toMatchObject({ joins: 1, contexts: 1 })
  await page.screenshot({ path: testInfo.outputPath('settings.png'), fullPage: true })
  await page.getByRole('button', { name: 'Home', exact: true }).click()
  await expect(page.getByRole('status', { name: 'Participants' })).toHaveText('1')
  await page.screenshot({ path: testInfo.outputPath('main.png'), fullPage: true })
  await page.getByRole('button', { name: 'Disconnect' }).click()
  await page.reload()
  await expect(page.getByLabel('Channel', { exact: true })).toHaveValue(room)
  await page.getByRole('button', { name: 'Channel history', exact: true }).click()
  await expect(page.getByRole('region', { name: 'Recent channels' }).getByRole('button')).toHaveText([room, 'ECHO'])
  await page.getByRole('button', { name: 'Settings', exact: true }).click()
  await expect(page.getByLabel('Microphone', { exact: true })).toHaveValue(device!)
  await expect(page.getByRole('region', { name: 'Diagnostics' }).getByRole('status')).toHaveText('Log collection off')
})

test('large text and narrow layouts retain controls; invalid history can be dismissed', async ({ page }, testInfo) => {
  await page.setViewportSize({ width: 400, height: 800 })
  await page.goto('/web/')
  // CSS zoom exercises reflow at a desktop browser's 200% page scale.
  await page.evaluate(() => { document.documentElement.style.zoom = '2' })
  await page.getByLabel('Channel', { exact: true }).fill('INVALID..CHANNEL')
  await page.getByLabel('Channel', { exact: true }).press('Enter')
  await expect(page.getByRole('alert')).toContainText('Use letters')
  await page.getByLabel('Channel', { exact: true }).press('Escape')
  await expect(page.getByRole('region', { name: 'Recent channels' })).toHaveCount(0)
  await page.getByRole('button', { name: 'Settings', exact: true }).click()
  await page.getByRole('button', { name: 'Ping', exact: true }).click()
  await expect(page.getByRole('status', { name: 'Ping result' })).toContainText(/Ping: \d+ ms/)
  await expect(page.getByRole('button', { name: 'Home', exact: true })).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  await page.screenshot({ path: testInfo.outputPath('settings-zoom.png'), fullPage: true })
})

test('screen reader activation toggles PTT and Settings always releases the latch', async ({ page }) => {
  await page.goto('/web/')
  await page.getByLabel('Channel', { exact: true }).fill(`LATCH.${crypto.randomUUID().replaceAll('-', '').toUpperCase()}`)
  await page.getByRole('button', { name: 'Connect', exact: true }).click()
  await expect(page.getByRole('status', { name: 'Connection status' })).toContainText('Connected')
  const ptt = page.getByRole('button', { name: 'Push to talk' })
  await expect(ptt).toBeEnabled()
  await ptt.focus()
  await page.keyboard.press('Enter')
  await expect(ptt).toHaveAttribute('aria-pressed', 'true')
  await page.getByRole('button', { name: 'Settings', exact: true }).click()
  await page.getByRole('textbox', { name: 'Server', exact: true }).focus()
  await page.keyboard.press('Space')
  await page.getByRole('button', { name: 'Home', exact: true }).click()
  await expect(ptt).toHaveAttribute('aria-pressed', 'false')
  await page.getByRole('button', { name: 'Disconnect' }).click()
})

test('Space cannot activate navigation after returning from Settings', async ({ page }) => {
  await page.goto('/web/')
  await page.getByLabel('Channel', { exact: true }).fill(`FOCUS.${crypto.randomUUID().replaceAll('-', '').toUpperCase()}`)
  await page.getByRole('button', { name: 'Connect', exact: true }).click()
  await expect(page.getByRole('status', { name: 'Connection status' })).toContainText('Connected')
  const ptt = page.getByRole('button', { name: 'Push to talk' })
  await expect(ptt).toBeEnabled()
  for (let i = 0; i < 2; i++) {
    await page.getByRole('button', { name: 'Settings', exact: true }).click()
    const home = page.getByRole('button', { name: 'Home', exact: true })
    await expect(home).toBeFocused()
    await page.keyboard.press('Space')
    await expect(home).toBeVisible()
    await page.keyboard.press('Enter')
    await expect(page.getByRole('button', { name: 'Settings', exact: true })).toBeFocused()
    await page.keyboard.down('Space')
    await page.keyboard.down('Space')
    await expect(ptt).toHaveAttribute('aria-pressed', 'true')
    await page.keyboard.up('Space')
    await expect(ptt).toHaveAttribute('aria-pressed', 'false')
    await expect(page.getByRole('button', { name: 'Settings', exact: true })).toBeVisible()
  }
  await page.getByLabel('Channel', { exact: true }).focus()
  await page.keyboard.press('Space')
  await expect(ptt).toHaveAttribute('aria-pressed', 'false')
  await page.getByRole('button', { name: 'Disconnect' }).click()
})

test('both screens stay vertical with grouped audio, tooltips, and a build footer', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 1000 })
  await page.goto('/web/')
  const channel = (await page.getByLabel('Channel', { exact: true }).boundingBox())!
  const halo = page.getByRole('button', { name: 'Push to talk' })
  const haloBox = (await halo.boundingBox())!
  expect(haloBox.y).toBeGreaterThan(channel.y + channel.height)
  await expect(halo).toHaveAttribute('title', 'Hold the Halo or Space. Speak after the talk tone. Release to listen.')
  const settings = page.getByRole('button', { name: 'Settings', exact: true })
  for (const element of [settings, page.getByRole('button', { name: 'Connect', exact: true }), page.getByLabel('Channel', { exact: true })]) {
    await expect(element).toHaveAttribute('title', /.+/)
  }
  await settings.click()
  const boxes = await Promise.all(['Server', 'Audio', 'Diagnostics'].map(name =>
    page.getByRole('region', { name, exact: true }).evaluate(element => {
      const { x, y, width, bottom } = element.getBoundingClientRect(); return { x, y, width, bottom }
    })))
  for (let i = 1; i < boxes.length; i++) {
    expect(boxes[i]!.x).toBe(boxes[0]!.x)
    expect(boxes[i]!.width).toBe(boxes[0]!.width)
    expect(boxes[i]!.y).toBeGreaterThanOrEqual(boxes[i - 1]!.bottom)
  }
  const audioSection = page.getByRole('region', { name: 'Audio', exact: true })
  await expect(audioSection.getByLabel('Microphone', { exact: true })).toBeVisible()
  await expect(audioSection.getByRole('heading', { name: 'Audio output', exact: true })).toBeVisible()
  await expect(page.getByRole('heading', { name: 'Controls' })).toHaveCount(0)
  await expect(page.getByRole('heading', { name: 'Web build' })).toHaveCount(0)
  await expect(page.locator('footer')).toContainText('Web build')
  const footerFont = await page.locator('footer').evaluate(element => parseFloat(getComputedStyle(element).fontSize))
  const bodyFont = await page.locator('body').evaluate(element => parseFloat(getComputedStyle(element).fontSize))
  expect(footerFont).toBeLessThan(bodyFont)
  expect((await page.locator('footer').boundingBox())!.y).toBeGreaterThanOrEqual(boxes.at(-1)!.bottom)
})

test.afterEach(async ({ context }, testInfo) => {
  for (const page of context.pages()) await attachDiagnosticSnapshot(page, testInfo)
})
