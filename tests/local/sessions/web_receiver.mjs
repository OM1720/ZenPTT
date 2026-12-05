// Observe the real product over Caddy with a distinct Chrome profile for each assignment.
import { execFileSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import os from 'node:os'
import { pathToFileURL } from 'node:url'
import { setTimeout as sleep } from 'node:timers/promises'
import { capturedRenderInput, observeAudio, renderPcm } from './audioRenderProbe.mts'
import { Resampler } from './resampler.mts'

const windows = process.platform === 'win32'
const root = windows ? process.argv[2] : '/run-data'
const executable = windows ? process.argv[3] : '/opt/google/chrome/chrome'
const library = windows ? path.join(root, 'playwright-core/index.mjs') : '/app/node_modules/playwright-core/index.mjs'
const { chromium } = await import(pathToFileURL(library))
const sha = bytes => createHash('sha256').update(bytes).digest('hex')
const read = (folder, name) => JSON.parse(fs.readFileSync(path.join(folder, name)))
function write(folder, name, value) {
  const dest = path.join(folder, name)
  fs.writeFileSync(dest + '.tmp', JSON.stringify(value), { flag: 'wx' })
  fs.renameSync(dest + '.tmp', dest)
}
async function wait(file) {
  const deadline = Date.now() + 40000
  for (;;) {
    try { return JSON.parse(fs.readFileSync(file, 'utf8')) }
    catch (error) {
      if (error.code !== 'ENOENT' || Date.now() >= deadline) throw error
      await sleep(15)
    }
  }
}

async function session(folder, config) {
  const assignment = await wait(path.join(folder, 'assignment.json'))
  const origin = config.browser_origin ?? 'https://browser.test'
  const browser = await chromium.launch({ executablePath: executable, chromiumSandbox: true,
    args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] })
  try {
    const page = await browser.newPage({ serviceWorkers: 'block' })
    const cdp = await page.context().newCDPSession(page)
    await cdp.send('Network.enable')
    const wire = [], sockets = new Map(), loaded = {}, pending = []
    const transportEvents = []
    let snapshot, sealed, terminal, backlogPong
    const transportEvent = (event, requestId, details = {}) => {
      if (transportEvents.length >= 128) throw Error('WebSocket lifecycle observation overflow')
      transportEvents.push({ event, transport: sockets.get(requestId) ?? null, wirePosition: wire.length, ...details })
    }
    cdp.on('Network.webSocketClosed', ({ requestId }) => transportEvent('closed', requestId))
    cdp.on('Network.webSocketFrameError', ({ requestId }) => transportEvent('frame_error', requestId))
    const recordLoaded = response => {
      const url = new URL(response.url())
      if (url.origin === origin && url.pathname.startsWith('/web/')) {
        pending.push(response.body().then(bytes => { loaded[url.pathname] = sha(bytes) }))
      }
    }
    page.on('response', recordLoaded)
    for (const [name, event] of [['webSocketFrameReceived', 'receive'], ['webSocketFrameSent', 'send_enter']]) {
      cdp.on('Network.' + name, ({ requestId, timestamp, response }) => {
        if (response.opcode === 8) transportEvent('close_frame', requestId, { direction: event })
        if (![1, 2].includes(response.opcode)) return
        if (!sockets.has(requestId)) sockets.set(requestId, sockets.size + 1)
        const binary = response.opcode === 2, data = response.payloadData
        wire.push({ position: wire.length, event, binary, data, transport: sockets.get(requestId),
          monotonic_ns: Math.round(timestamp * 1e9) })
        if (wire.length > 4096) throw Error('WebSocket observation overflow')
        if (event === 'receive' && !binary) {
          const message = JSON.parse(data)
          if (message.type === 'snapshot') snapshot = message
          if (message.type === 'burst_sealed') sealed = message.burst_id
          if (message.type === 'ptt_ended' && message.state === 'sealed') terminal = message.burst_id
          if (message.type === 'pong' && sealed) backlogPong ??= { burst: sealed, id: message.id, clientSend: message.client_send_ms }
        }
      })
    }
    await page.addInitScript(() => {
      window.observedWorklets = []
      const addModule = Worklet.prototype.addModule
      Worklet.prototype.addModule = async function (url, options) {
        await addModule.call(this, url, options)
        window.observedWorklets.push(new URL(url, location.href).pathname)
      }
    })
    await observeAudio(page, true, assignment.case === 'backlog', true, undefined, true)
    if (assignment.role === 'send') {
      await page.addInitScript(() => {
        window.finishedStimuli = 0
        const OriginalContext = window.AudioContext
        let audioContext
        window.AudioContext = class extends OriginalContext {
          constructor(...args) {
            super(...args)
            audioContext = this
          }
        }
        navigator.mediaDevices.getUserMedia = async () => {
          const context = audioContext
          const destination = context.createMediaStreamDestination()
          const track = destination.stream.getAudioTracks()[0]
          const descriptor = Object.getOwnPropertyDescriptor(MediaStreamTrack.prototype, 'enabled')
          let source
          Object.defineProperty(track, 'enabled', {
            get() { return descriptor.get.call(this) },
            set(enabled) {
              descriptor.set.call(this, enabled)
              if (source) {
                source.stop()
                source = null
              }
              if (enabled) {
                source = context.createBufferSource()
                // Keep complete boundary quanta on both sides of the known waveform.
                const buffer = context.createBuffer(1, 13952, 48000)
                const data = buffer.getChannelData(0)
                for (let i = 0; i < 5760; i++) {
                  const hz = 900 + 600 * Math.floor(i / 960)
                  const sample = Math.round(32768 * .3 * Math.sin(2 * Math.PI * hz * i / 48000))
                  data[4096 + i] = sample / 32768
                }
                source.buffer = buffer
                source.connect(destination)
                const playing = source
                playing.onended = () => { if (source === playing) window.finishedStimuli++ }
                playing.start()
              }
            },
          })
          return destination.stream
        }
      })
    }
    await page.goto(origin + '/web/')
    // Keep asset verification outside the live heartbeat and capture window.
    page.off('response', recordLoaded)
    const served = await page.evaluate(async names => {
      const map = {}
      for (const name of names) {
        const leaf = name.slice('web/dist/'.length)
        const response = await fetch('/web/' + (leaf === 'index.html' ? '' : leaf), { cache: 'no-store' })
        if (!response.ok) throw Error('Missing web artifact ' + leaf)
        const bytes = await response.arrayBuffer()
        map[name] = Array.from(new Uint8Array(await crypto.subtle.digest('SHA-256', bytes)),
          n => n.toString(16).padStart(2, '0')).join('')
      }
      return map
    }, Object.keys(config.web_artifacts).sort())
    const binaryHash = sha(fs.readFileSync(executable))
    const dllHash = windows ? sha(fs.readFileSync(path.join(path.dirname(executable), browser.version(), 'chrome.dll'))) : null
    const device = windows ? 'web-windows-chrome:' + sha(JSON.stringify([os.release(), dllHash])) + ':' + binaryHash
                           : 'web-linux-chrome:' + config.browser_image.slice(7) + ':' + binaryHash
    const build = 'web:' + sha(JSON.stringify(served))
    page.on('response', recordLoaded)
    await page.evaluate(sending => {
      if (sending) window.zenpttDebugTrace.enable()
      window.clientAlerts = []
      new MutationObserver(() => {
        const error = document.querySelector('.error[role="alert"]')?.textContent
        if (error && window.clientAlerts.length < 32 && window.clientAlerts.at(-1)?.error !== error) {
          window.clientAlerts.push({ at: performance.now(), error })
        }
      }).observe(document.body, { childList: true, subtree: true, characterData: true })
    }, assignment.role === 'send')
    await page.getByLabel('Channel', { exact: true }).fill(assignment.channel)
    await page.getByRole('button', { name: 'Connect', exact: true }).click()
    await page.waitForFunction(() => document.querySelector('.ptt')?.disabled === false, null, {timeout: 12000})
    if (!snapshot || snapshot.channel !== assignment.channel) throw Error('Browser subscription not ready')
    page.off('response', recordLoaded)
    await Promise.all(pending)
    const worklets = await page.evaluate(() => window.observedWorklets)
    // Await the resolved snapshot before deciding whether to retry readiness.
    const readyDeadline = performance.now() + 8000
    let renderFrame = null
    while (performance.now() < readyDeadline) {
      renderFrame = await page.evaluate(async () => {
        const audio = await window.audioProbe.evidence()
        if (audio.collectionError) return null
        const blocks = audio.render.blocks.slice(-8)
        if (blocks.length !== 8 || blocks.some((b, i) => b.outputSamples !== 128 ||
            b.renderFrame !== blocks[0].renderFrame + i * 128 || !Number.isSafeInteger(b.witness) ||
            b.witness !== blocks[0].witness + i * 128)) return null
        return blocks.at(-1).renderFrame
      })
      if (Number.isSafeInteger(renderFrame) && renderFrame >= 0) break
      await sleep(40)
    }
    if (!Number.isSafeInteger(renderFrame) || renderFrame < 0) throw Error('No complete browser render readiness window')
    write(folder, 'browser-before.json', { loaded, served, worklets, renderFrame,
      binary_sha256: binaryHash, dll_sha256: dllHash, os_release: os.release(),
      platform: process.platform, version: browser.version(), url: page.url() })
    write(folder, 'peer-ready.json', { role: assignment.role, channel: snapshot.channel,
      incarnation: snapshot.channel_incarnation_id, device, build, url: origin.replace(/^http/, 'ws') + '/ws' })
    if (assignment.case === 'backlog') {
      await page.waitForFunction(() => window.audioProbe.playbackHeld(), null, { timeout: 5000 })
      const deadline = Date.now() + 3000
      while (!backlogPong && Date.now() < deadline) await sleep(5)
      if (!backlogPong) throw Error('Missing heartbeat after the burst sealed')
      await page.getByRole('button', { name: 'Settings', exact: true }).click()
      const microphone = page.getByLabel('Microphone', { exact: true })
      await microphone.waitFor()
      await page.evaluate(observed => {
        window.audioProbe.note('backlog_pong', observed)
        window.audioProbe.note('backlog_settings_open')
        window.audioProbe.releasePlayback()
      }, backlogPong)
      await page.waitForFunction(() => window.audioProbe.ended > 0)
      if (!await microphone.isVisible()) throw Error('Settings closed during playback')
      await page.evaluate(() => window.audioProbe.note('backlog_settings_rendered'))
      await page.getByRole('button', { name: 'Home', exact: true }).click()
    }
    if (assignment.role === 'send') {
      await wait(path.join(folder, 'go.json'))
      const member = snapshot.member_id
      for (let i = 0; i < assignment.bursts; i++) {
        if (i) {
          const deadline = Date.now() + 8000
          while (snapshot.member_id === member && Date.now() < deadline) await sleep(10)
          if (snapshot.member_id === member) throw Error('Missing fresh membership')
          await page.waitForFunction(() => document.querySelector('.ptt')?.disabled === false)
        }
        const previous = await page.evaluate(() => window.finishedStimuli)
        await page.getByRole('heading').focus()
        await page.keyboard.down('Space')
        try { await page.waitForFunction(base => window.finishedStimuli > base, previous, {timeout: 3000, polling: 3}) }
        finally { await page.keyboard.up('Space') }
      }
      await page.waitForFunction(count => window.zenpttDebugTrace.snapshot().records.filter(
        r => r.event === 'terminal' && r.values.action === 'complete').length === count, assignment.bursts)
    } else {
      const source = await wait(path.join(folder, 'meter-source-done.json'))
      await page.waitForFunction(count => window.audioProbe.ended >= count, assignment.bursts)
      if (sealed !== source.burst_id) throw Error('Playback ended for a different burst')
    }
    write(folder, 'client-done.json', { burst_id: assignment.role === 'send' ? terminal : sealed })
    await wait(path.join(folder, 'stop.json'))
    if (assignment.role === 'send') {
      await page.evaluate(() => window.zenpttDebugTrace.close())
      write(folder, 'source-trace.json', await page.evaluate(() => window.zenpttDebugTrace.snapshot()))
    }
    const audio = await page.evaluate(() => window.audioProbe.evidence())
    write(folder, 'browser-audio.json', audio)
    write(folder, 'browser-transport.json', { events: transportEvents, alerts: await page.evaluate(() => window.clientAlerts) })
    if (assignment.role === 'send') {
      // Replay the recorded input independently of the live coordinator and transport.
      const starts = audio.events.filter(e => e.source === 'worklet' && e.type === 'capture_started')
      if (starts.length !== assignment.bursts) throw Error('Missing microphone capture')
      const input = Buffer.from(audio.render.input, 'base64')
      const pcm = renderPcm(audio)
      const wasm = Object.keys(config.web_artifacts).find(n => n.endsWith('.wasm'))
      const module = await WebAssembly.compile(fs.readFileSync(path.join(root, 'www', wasm.slice('web/dist/'.length))))
      const unavailable = () => { throw Error('Unexpected codec host call') }
      const codec = new WebAssembly.Instance(module, { wasi_snapshot_preview1: {
        fd_close: unavailable, fd_write: unavailable, fd_seek: unavailable,
      } }).exports
      codec._initialize()
      if (codec.zen_init() !== 0) throw Error('Reference encoder initialization failed')
      const frame = new Float32Array(codec.memory.buffer, codec.zen_input(), 320)
      const packets = []
      for (const start of starts) {
        const stop = audio.events.find(e => e.source === 'worklet' && e.type === 'stopped' &&
          e.ordinal > start.ordinal && e.requestId === start.requestId)
        if (!stop || codec.zen_encoder_reset() !== 0) throw Error('Incomplete microphone capture')
        const resampler = new Resampler(48000, 16000)
        const samples = capturedRenderInput(pcm, start.renderOffset, stop.renderOffset)
        const captured = []
        for (let offset = 0; offset < samples.length; offset += 128) {
          captured.push(...resampler.push(samples.subarray(offset, offset + 128)))
        }
        for (let i = 0; i < captured.length; i += 320) {
          frame.fill(0)
          frame.set(captured.slice(i, i + 320))
          const size = codec.zen_encode()
          if (size < 1 || size > 1275) throw Error('Reference encoding failed')
          packets.push(Buffer.from(codec.memory.buffer, codec.zen_packet(), size).toString('hex'))
        }
      }
      write(folder, 'source-reference.json', { input_sha256: sha(input), packets })
    }
    const raw = Buffer.from(audio.render.output, 'base64'), pcm = Buffer.alloc(raw.length / 2)
    for (let i = 0; i < pcm.length / 2; i++) {
      pcm.writeInt16LE(Math.max(-32768, Math.min(32767, Math.round(raw.readFloatLE(4 * i) * 32768))), i * 2)
    }
    fs.writeFileSync(path.join(folder, 'client-output.s16le'), pcm, {flag:'wx'})
    write(folder, 'client-output.json', { format:'s16le/48000/mono', tap:'software-consumption',
      samples:pcm.length / 2, sha256:sha(pcm), closed:true, lost:audio.collectionError ? 1 : 0 })
    const journal = Buffer.from(wire.map(r => JSON.stringify(r) + '\n').join(''))
    fs.writeFileSync(path.join(folder, 'reference.jsonl'), journal, { flag: 'wx' })
    write(folder, 'reference.jsonl.receipt.json', { records:wire.length, closed:true, lost:0, sha256:sha(journal) })
  } catch (error) {
    write(folder, 'browser-failure.json', { error: String(error) })
    throw error
  } finally {
    await browser.close()
  }
  write(folder, 'browser-finished.json', { ok:true })
}

if (windows) {
  const scratch = path.join(root, 'observer-work', 'browser')
  fs.mkdirSync(scratch, { recursive:true })
  process.chdir(scratch)
} else {
  fs.mkdirSync('/tmp/browser', { recursive:true })
  process.chdir('/tmp/browser')
  const nss = path.join(process.env.HOME, '.pki/nssdb')
  fs.mkdirSync(nss, { recursive:true })
  execFileSync('certutil', ['-N', '--empty-password', '-d', 'sql:' + nss])
  execFileSync('certutil', ['-A', '-n', 'Job CA', '-d', 'sql:' + nss, '-t', 'C,,', '-i', root + '/root.crt'])
}
const config = read(root, 'local-job.json')
for (const key of config.sessions) await session(path.join(root, 'originals', key.replace(':', '-')), config)
