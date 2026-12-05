// Restarts the isolated server stack and checks that old session state cannot resume a held PTT.
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'
import { browserLaunchOptions } from '../../playwright.config'

test.use({ launchOptions: { ...browserLaunchOptions, args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] } })

test('server restart replaces the old session and cannot restart a held PTT', async ({ page }, testInfo) => {
  test.setTimeout(60000)
  const sockets: { member?: string; requests: number[]; grants: number[] }[] = []
  page.on('websocket', socket => {
    const observed: (typeof sockets)[number] = { requests: [], grants: [] }
    sockets.push(observed)
    socket.on('framereceived', ({ payload }) => {
      if (typeof payload !== 'string') return
      const message = JSON.parse(payload) as { type: string; member_id?: string; request_seq?: number }
      if (message.type === 'snapshot') observed.member = message.member_id
      if (message.type === 'ptt_granted' && message.request_seq !== undefined) observed.grants.push(message.request_seq)
    })
    socket.on('framesent', ({ payload }) => {
      if (typeof payload !== 'string') return
      const message = JSON.parse(payload) as { type: string; request_seq?: number }
      if (message.type === 'ptt_request' && message.request_seq !== undefined) observed.requests.push(message.request_seq)
    })
  })
  const admitted = () => sockets.filter(socket => socket.member !== undefined)
  const requests = () => sockets.flatMap(socket => socket.requests)
  await page.goto('/web/')
  const channel = `RESTART.${crypto.randomUUID().replaceAll('-', '').toUpperCase()}`
  await page.getByLabel('Channel', { exact: true }).fill(channel)
  await page.getByRole('button', { name: 'Connect', exact: true }).click()
  await expect(page.getByRole('status', { name: 'Connection status' })).toContainText('Connected')
  await expect(page.getByRole('button', { name: 'Push to talk' })).toBeEnabled()
  await page.getByRole('heading').focus()
  await page.keyboard.down('Space')
  await expect(page.getByRole('button', { name: 'Push to talk' })).toHaveText('Transmitting')
  expect(requests()).toHaveLength(1)
  const original = admitted()[0]
  const argv = [
    'compose', '-p', process.env.ZENPTT_WEB_TEST_PROJECT!, '--env-file', 'server.local.env',
    '-f', 'compose.yaml', '-f', 'web/compose.test.yaml', 'restart', '--timeout', '1', 'zenptt-server',
  ]
  const cwd = fileURLToPath(new URL('../../../', import.meta.url))
  const operation = { scope: 'source-owned-web-job', jobId: process.env.ZENPTT_TEST_JOB,
    project: process.env.ZENPTT_WEB_TEST_PROJECT, argv, cwd, timeout: 20000,
    exitCode: null as number | null, stdout: '', stderr: '', failure: null as string | null }
  try {
    const result = await promisify(execFile)('docker', argv, { cwd, timeout: operation.timeout })
    operation.exitCode = 0; operation.stdout = result.stdout; operation.stderr = result.stderr
  } catch (error) {
    operation.failure = String(error)
    throw error
  } finally {
    await testInfo.attach('restart-operation', { body: JSON.stringify(operation), contentType: 'application/json' })
  }
  await expect.poll(async () => await page.getByRole('button', { name: 'Connect', exact: true }).isVisible()
    || (admitted().length >= 2 && await page.getByRole('button', { name: 'Push to talk' }).isEnabled()),
  { timeout: 20000 }).toBe(true)
  if (await page.getByRole('button', { name: 'Connect', exact: true }).isVisible()) {
    await expect(page.getByRole('alert')).toHaveText('Transmission completion was not confirmed. Release PTT before trying again.')
    await page.keyboard.up('Space')
    await page.getByRole('button', { name: 'Connect', exact: true }).click()
  } else {
    await expect(page.getByRole('alert')).toContainText('Previous session is unavailable.')
  }
  await expect(page.getByRole('status', { name: 'Connection status' })).toContainText('Connected')
  await expect(page.getByRole('button', { name: 'Push to talk' })).toHaveText('Push to talk')
  expect(admitted().length).toBeGreaterThanOrEqual(2)
  const current = admitted().at(-1)!
  expect(current.member).not.toBe(original?.member)
  expect(requests()).toHaveLength(1)
  expect(current.requests).toEqual([])
  await page.keyboard.up('Space')
  await page.keyboard.down('Space')
  await expect(page.getByRole('button', { name: 'Push to talk' })).toHaveText('Transmitting')
  expect(requests()).toHaveLength(2)
  expect(current.requests).toHaveLength(1)
  expect(current.grants).toEqual(current.requests)
  await page.keyboard.up('Space')
  await expect(page.getByRole('button', { name: 'Push to talk' })).toHaveText('Push to talk')
  await page.getByRole('button', { name: 'Disconnect' }).click()
})
