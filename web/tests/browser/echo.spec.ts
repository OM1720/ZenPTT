// Observes a complete private ECHO round trip with one Chrome client.
import { execFile } from 'node:child_process'
import { promisify } from 'node:util'
import { fileURLToPath } from 'node:url'
import { expect, test } from '@playwright/test'
import { actualRenderSignal, attachAudioEvidence, observeAudio } from '../audioRenderProbe'
import { assertSignalContent, signal } from '../signal'

test('private ECHO renders one complete response in Chrome', async ({ page }, testInfo) => {
  test.skip(!process.env.ZENPTT_WEB_HOSTING, 'Requires the isolated production Web gate')
  test.setTimeout(40000)
  expect(process.env.ZENPTT_TEST_JOB).toMatch(/^check-[a-z0-9-]+-web$/)
  expect(process.env.ZENPTT_WEB_TEST_PROJECT).toBe(process.env.ZENPTT_TEST_JOB)
  expect(process.env.ZENPTT_WEB_URL).toBe('http://127.0.0.1:18081')
  const rate = 48000
  await observeAudio(page, true, false, false, signal(rate))
  const abort = new AbortController()
  const peer = promisify(execFile)('docker', [
    'compose', '-p', process.env.ZENPTT_WEB_TEST_PROJECT!, '--env-file', 'server.local.env',
    '-f', 'compose.yaml', '-f', 'web/compose.test.yaml', 'exec', '-T',
    'zenptt-server', 'python', '/echo-peer/echo-peer.py',
  ], {
    cwd: fileURLToPath(new URL('../../../', import.meta.url)), timeout: 37000, signal: abort.signal,
  }).then(({ stdout }) => ({ stdout }), (error: unknown) => ({ error }))
  try {
    await page.goto('/web/')
    await page.getByLabel('Channel', { exact: true }).fill('ECHO')
    await page.getByRole('button', { name: 'Connect', exact: true }).click()
    await expect(page.getByRole('status', { name: 'Participants' })).toHaveText('2', { timeout: 12000 })
    const ptt = page.getByRole('button', { name: 'Push to talk' })
    await expect(ptt).toBeEnabled()
    await page.getByRole('heading').focus()
    await page.keyboard.down('Space')
    await expect(ptt).toHaveText('Transmitting')
    await page.waitForFunction(() => window.audioProbe.stimulusFinished)
    await page.keyboard.up('Space')

    const result = await peer
    if ('error' in result) throw result.error
    const reply = JSON.parse(result.stdout) as { source: string; response: string; frames: number }
    await page.waitForFunction(() => window.audioProbe.ended >= 1)
    const evidence = await page.evaluate(() => window.audioProbe.evidence())
    expect(await attachAudioEvidence(page, testInfo, 'echo-render', evidence)).toBeNull()
    const events = evidence.events as { source: string; direction?: string; type: string;
      burstId?: string; finalNextSequence?: number; result?: string }[]
    const wire = events.filter(event => event.source === 'websocket')
    expect(wire.filter(event => event.type === 'burst_end' && event.direction === 'send')).toEqual([
      expect.objectContaining({ burstId: reply.source, finalNextSequence: reply.frames }),
    ])
    expect(wire.filter(event => event.type === 'burst_started' && event.direction === 'receive')).toEqual([
      expect.objectContaining({ burstId: reply.response }),
    ])
    expect(wire.filter(event => event.type === 'burst_sealed' && event.direction === 'receive')).toEqual([
      expect.objectContaining({ burstId: reply.response, finalNextSequence: reply.frames, result: 'complete' }),
    ])
    const { source, received } = actualRenderSignal(evidence, evidence)
    const verify = (pcm: Float32Array) => {
      if (pcm.length !== reply.frames * rate / 50) throw new Error('Incomplete ECHO PCM')
      assertSignalContent(source, pcm, rate)
    }
    verify(received)
    expect(() => verify(received.slice(0, -rate / 50))).toThrow('Incomplete ECHO PCM')
    await page.getByRole('button', { name: 'Disconnect' }).click()
  } finally {
    abort.abort()
    const result = await peer
    if ('error' in result) {
      const failure = result.error as { stderr?: string }
      if (failure.stderr) await testInfo.attach('echo-peer-stderr', { body: failure.stderr, contentType: 'text/plain' })
    }
  }
})
