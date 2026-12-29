// Checks real-server browser recovery across transport breaks, replay, and expired completion.
// Covers duplicate-free rendering and release of held input on focus/lifecycle changes.
import { attachDiagnosticSnapshot, closeDetailedTrace, enableDetailedTrace } from '../diagnosticSnapshot'
import { attachAudioEvidence, observeAudio } from '../audioRenderProbe'
import { expect, test } from '@playwright/test'
import { browserLaunchOptions } from '../../playwright.config'
import type { Page } from '@playwright/test'

test.use({ launchOptions: { ...browserLaunchOptions, args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] } })
type Cut = 'grant' | 'ack' | 'end'

async function faults(page: Page, cut: Cut) {
  let cutDone = false, resumes = 0, duplicates = 0
  const packets = new Map<string, Buffer>()
  type Terminal = { type: string; burst_id: string; burst_index: number; state: string; result: string; final_next_sequence: number }
  const ends = new Map<string, number>(), grants = new Map<string, number>(), terminals = new Map<string, Terminal>()
  await page.routeWebSocket('**/ws', route => {
    const server = route.connectToServer()
    const interrupt = () => {
      cutDone = true
      void route.close({ code: 1001, reason: 'Local recovery test' })
      void server.close({ code: 4000, reason: 'Local recovery test' })
    }
    route.onMessage(message => {
      if (typeof message === 'string') {
        const control = JSON.parse(message) as { type: string; burst_id: string; final_next_sequence: number }
        if (control.type === 'resume') resumes++
        if (control.type === 'burst_end') ends.set(control.burst_id, control.final_next_sequence)
      } else {
        const id = message.subarray(2, 18).toString('hex')
        const first = message.readUInt32BE(18), count = message.readUInt16BE(22)
        let offset = 24
        for (let i = 0; i < count; i++) {
          const size = message.readUInt16BE(offset + 8)
          const packet = message.subarray(offset, offset + 10 + size)
          const key = `${id}:${first + i}`
          const previous = packets.get(key)
          if (previous) { expect(packet).toEqual(previous); duplicates++ }
          else packets.set(key, Buffer.from(packet))
          offset += size + 10
        }
      }
      server.send(message)
    })
    server.onMessage(message => {
      if (typeof message === 'string') {
        const control = JSON.parse(message) as Terminal & { next_sequence?: number }
        if (control.type === 'ptt_granted') grants.set(control.burst_id, control.burst_index)
        if (!cutDone && ((cut === 'grant' && control.type === 'ptt_granted')
          || (cut === 'ack' && control.type === 'uplink_ack' && control.next_sequence! > 0)
          || (cut === 'end' && control.type === 'ptt_ended'))) { interrupt(); return }
        if (control.type === 'ptt_ended' && control.state === 'sealed') terminals.set(control.burst_id, control)
      }
      route.send(message)
    })
  })
  return { cutDone: () => cutDone, resumes: () => resumes, duplicates: () => duplicates, packets: () => packets.size,
    finals: () => [...ends.values()],
    completed: () => [...terminals.values()].map(terminal => ({
      state: terminal.state, reason: terminal.result,
      identityMatches: grants.get(terminal.burst_id) === terminal.burst_index,
      finalMatches: ends.get(terminal.burst_id) === terminal.final_next_sequence,
      countMatches: [...packets.keys()].filter(key => key.startsWith(terminal.burst_id.replaceAll('-', '') + ':')).length === terminal.final_next_sequence,
    })) }
}

async function join(page: Page, room: string) {
  await page.goto('/web/')
  await page.getByLabel('Channel', { exact: true }).fill(room)
  await page.getByRole('button', { name: 'Connect', exact: true }).click()
  await expect(page.getByRole('status', { name: 'Connection status' })).toContainText('Connected')
  await expect(page.getByRole('button', { name: 'Push to talk' })).toBeEnabled()
  await page.getByRole('heading').focus()
}
async function press(page: Page) {
  await expect(page.getByRole('button', { name: 'Push to talk' })).toBeEnabled()
  await page.keyboard.down('Space')
  await expect(page.getByRole('button', { name: 'Push to talk' })).toHaveText('Transmitting')
}
async function release(page: Page) {
  await page.keyboard.up('Space')
  await expect(page.getByRole('button', { name: 'Push to talk' })).toHaveText('Push to talk')
}

for (const cut of ['grant', 'ack', 'end'] as const) {
  test(`real server resumes after a break at ${cut}`, async ({ page }, testInfo) => {
    await observeAudio(page, true)
    const fault = await faults(page, cut)
    await join(page, `RECOVERY.${crypto.randomUUID().replaceAll('-', '').toUpperCase()}`)
    const traceIdentity = await enableDetailedTrace(page, testInfo)
    await press(page)
    await expect.poll(fault.packets).toBeGreaterThan(0)
    if (cut !== 'end') await expect.poll(fault.cutDone).toBe(true)
    await release(page)
    const complete = { state: 'sealed', reason: 'complete', identityMatches: true, finalMatches: true, countMatches: true }
    await expect.poll(fault.completed).toEqual([complete])
    await expect.poll(fault.resumes).toBe(1)
    expect(fault.cutDone()).toBe(true)
    if (cut === 'ack') expect(fault.duplicates()).toBeGreaterThan(0)
    await expect(page.getByRole('status', { name: 'Connection status' })).toContainText('Connected')
    const firstPackets = fault.packets()
    await press(page)
    await expect.poll(fault.packets).toBeGreaterThan(firstPackets)
    await release(page)
    await expect.poll(fault.completed).toEqual([complete, complete])
    await expect(page.getByRole('alert')).toHaveCount(0)
    await expect(page.getByRole('button', { name: 'Push to talk' })).toBeEnabled()
    expect(await attachAudioEvidence(page, testInfo, 'recovery-audio-0')).toBeNull()
    await closeDetailedTrace(page, traceIdentity, fault.finals())
    await page.getByRole('button', { name: 'Disconnect' }).click()
  })
}

test('mouse and Space share a hold; blur and typing cannot leave PTT active', async ({ page }) => {
  await join(page, `INPUT.${crypto.randomUUID().replaceAll('-', '').toUpperCase()}`)
  await press(page)
  const button = page.getByRole('button', { name: 'Push to talk' })
  const box = (await button.boundingBox())!
  await page.mouse.move(box.x + box.width / 2, box.y + box.height / 2)
  await page.mouse.down()
  await page.keyboard.up('Space')
  await expect(button).toHaveText('Transmitting')
  await page.mouse.up()
  await expect(button).toHaveText('Push to talk')
  await page.getByLabel('Channel', { exact: true }).focus()
  await page.keyboard.press('Space')
  await expect(button).toHaveText('Push to talk')
  await page.getByRole('heading').focus()
  await press(page)
  await page.evaluate(() => window.dispatchEvent(new Event('blur')))
  await expect(button).toHaveText('Push to talk')
  await page.evaluate(() => window.dispatchEvent(new Event('focus')))
  await expect(button).toHaveText('Push to talk')
  await page.keyboard.up('Space')
  await page.getByRole('button', { name: 'Disconnect' }).click()
})

test.afterEach(async ({ context }, testInfo) => {
  for (const [index, page] of context.pages().entries()) {
    await attachDiagnosticSnapshot(page, testInfo)
    const name = `recovery-audio-${index}`
    if (testInfo.title.startsWith('real server resumes after a break at ')
      && !testInfo.attachments.some(attachment => attachment.name === name)
      && await page.evaluate(() => Boolean(window.audioProbe)).catch(() => false)) {
      await attachAudioEvidence(page, testInfo, name)
    }
  }
})
