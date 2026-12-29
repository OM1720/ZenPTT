// Checks membership, channel switching, reconnect actions, and narrow-window controls.
import { attachDiagnosticSnapshot } from '../diagnosticSnapshot'
import { expect, test } from '@playwright/test'
import { browserLaunchOptions } from '../../playwright.config'

test.use({ launchOptions: { ...browserLaunchOptions, args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] } })

test('one browser connects, leaves, rejoins, and switches channels', async ({ page }) => {
  const room = `BROWSER.${crypto.randomUUID().replaceAll('-', '').toUpperCase()}`
  const pageErrors: string[] = []
  page.on('pageerror', error => pageErrors.push(error.message))
  await page.goto('/web/')
  const status = page.getByRole('status', { name: 'Connection status' })
  const input = page.getByLabel('Channel', { exact: true })
  const connect = page.getByRole('button', { name: 'Connect', exact: true })
  const disconnect = page.getByRole('button', { name: 'Disconnect', exact: true })
  await expect(page.getByRole('button', { name: 'Push to talk' })).toBeDisabled()
  await input.fill(room.toLowerCase())
  await connect.click()
  await expect(status).toContainText('Connected')
  await expect(page.getByRole('status', { name: 'Participants' })).toHaveText('1')
  await disconnect.click()
  await expect(status).toContainText('Offline')
  await connect.click()
  await expect(status).toContainText('Connected')
  await input.fill('INVALID..CHANNEL')
  await input.press('Enter')
  await expect(page.getByRole('alert')).toContainText('Use letters')
  await expect(status).toContainText('Connected')
  const nextRoom = `${room}.OTHER`
  const snapshots: string[] = []
  await input.fill(nextRoom)
  page.once('websocket', socket => {
    socket.on('framereceived', ({ payload }) => {
      if (typeof payload !== 'string') return
      const message = JSON.parse(payload) as { type: string; channel: string }
      if (message.type === 'snapshot') snapshots.push(message.channel)
    })
  })
  await input.press('Enter')
  await expect.poll(() => snapshots[0]).toBe(nextRoom)
  await expect(status).toContainText('Connected')
  await expect(page.getByRole('status', { name: 'Participants' })).toHaveText('1')
  await disconnect.click()
  expect(pageErrors).toEqual([])
})

test('channel controls remain usable in a narrow desktop window', async ({ page }) => {
  await page.setViewportSize({ width: 480, height: 800 })
  await page.goto('/web/')
  await page.getByRole('button', { name: 'Connect', exact: true }).click()
  await expect(page.getByRole('alert')).toContainText('Use letters')
  await expect(page.getByRole('status', { name: 'Connection status' })).toContainText('Offline')
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
})

test.afterEach(async ({ context }, testInfo) => {
  for (const page of context.pages()) await attachDiagnosticSnapshot(page, testInfo)
})
