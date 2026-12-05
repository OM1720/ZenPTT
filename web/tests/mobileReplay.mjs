// Replay one recorded mobile downlink against the built client and its real AudioWorklet.
import { chromium } from 'playwright'
import { execFileSync, spawnSync } from 'node:child_process'
import { createHash } from 'node:crypto'
import { mkdir, readFile, readdir, writeFile } from 'node:fs/promises'
import { dirname, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { setTimeout as sleep } from 'node:timers/promises'
import { audioRenderProbeSource, audioRenderProbeUrl, observeAudio, playbackInterval, renderInterval, renderPcm } from './audioRenderProbe.ts'

const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..')
const python = resolve(root, process.platform === 'win32' ? '.venv/Scripts/python.exe' : '.venv/bin/python')
const args = process.argv.slice(2)
if (args[0] !== '--worker') {
  const child = spawnSync(python, ['-B', resolve(root, 'scripts/test-mobile-replay.py'), '--node', process.execPath, ...args],
    { stdio: 'inherit' })
  if (child.error) throw child.error
  process.exit(child.status ?? 1)
}
const [, traceFile, phraseFile, directory, mode, probeFlag] = args
const mountedProbe = probeFlag === '--mounted-probe'
const trace = JSON.parse(execFileSync(python, ['-B', resolve(root, 'tests/local/sessions/mobile_web_trace.py'),
  mode === 'variation' ? 'replay-variation' : 'replay-data', resolve(traceFile)], { encoding: 'utf8' }))
const phrase = await readFile(phraseFile)
const packets = []
for (let i = 0; i < phrase.length;) {
  const n = phrase.readUInt16LE(i)
  if (!n || n > 1275 || i + 2 + n > phrase.length) throw Error('Corrupt Opus phrase')
  packets.push(phrase.subarray(i + 2, i + 2 + n).toString('base64'))
  i += 2 + n
}
if (packets.length !== 250) throw Error('Expected exactly five seconds')
const clean = await readFile(phraseFile.replace(/-(car|wind)\.opk$/, '-clean.f32'))
if (clean.length !== 250 * 320 * 4) throw Error('Missing clean speech reference')
const energy = packets.map((_, i) => {
  let sum = 0
  for (let n = 0; n < 320; n++) sum += clean.readFloatLE((320 * i + n) * 4) ** 2
  return sum
})
const speech = energy.map(v => v > Math.max(...energy) * .01)
const digest = bytes => createHash('sha256').update(bytes).digest('hex')
const p95 = samples => [...samples].sort((a, b) => a - b)[Math.ceil(.95 * samples.length) - 1]
const median = samples => {
  const sorted = [...samples].sort((a, b) => a - b), mid = Math.floor(sorted.length / 2)
  return sorted.length % 2 ? sorted[mid] : (sorted[mid - 1] + sorted[mid]) / 2
}
const base = new URL(process.env.ZENPTT_WEB_URL || 'http://127.0.0.1:18081/web/')
if (!['localhost', '127.0.0.1'].includes(base.hostname)) throw Error('Replay requires a local stack')
if (mountedProbe) {
  const observer = await fetch(new URL(audioRenderProbeUrl, base), { redirect: 'error' })
  if (!observer.ok || await observer.text() !== audioRenderProbeSource) {
    throw Error('The prepared stack must serve the matching replay audio probe')
  }
}
const webDist = resolve(process.env.ZENPTT_WEB_DIST || resolve(root, 'web/dist'))
const assets = {}
for (const name of ['index.html', ...(await readdir(resolve(webDist, 'assets'))).sort().map(s => 'assets/' + s)]) {
  const response = await fetch(new URL(name, base))
  const hash = digest(await readFile(resolve(webDist, name)))
  if (!response.ok || digest(Buffer.from(await response.arrayBuffer())) !== hash) throw Error('Served asset mismatch ' + name)
  assets[name] = hash
}
await mkdir(directory)
const launch = () => chromium.launch({ channel: 'chrome', executablePath: process.env.ZENPTT_CHROME_EXECUTABLE,
  args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream'] })

// The independent peer uses the same page clock for stimulus and render observations.
async function speak({ room, packets }) {
  const ws = new WebSocket(location.origin.replace('http', 'ws') + '/ws?meter=1', 'zenptt.v5')
  const messages = [], source = [], lateness = []
  const send = obj => ws.send(JSON.stringify(obj))
  ws.onmessage = e => { if (typeof e.data === 'string') messages.push(JSON.parse(e.data)) }
  async function until(check) {
    const end = performance.now() + 8000
    for (;;) {
      const value = check()
      if (value) return value
      if (performance.now() > end || ws.readyState >= 2) throw Error('Reference peer timeout')
      await new Promise(r => setTimeout(r, 4))
    }
  }
  let heartbeat
  try {
    await until(() => ws.readyState === 1)
    send({ type: 'join', channel: room })
    const snapshot = await until(() => messages.find(m => m.type === 'snapshot'))
    if (snapshot.channel !== room || snapshot.participant_count !== 2) throw Error('Unexpected test membership')
    let id = 1
    const ping = () => send({ type: 'ping', id: id++, client_send_ms: Math.floor(performance.now()) })
    ping()
    await until(() => messages.find(m => m.type === 'pong' && m.id === 1))
    send({ type: 'ptt_request', request_seq: 1, clock_sample: { id: 1, client_receive_ms: Math.floor(performance.now()) } })
    const grant = await until(() => messages.find(m => m.type === 'ptt_granted'))
    heartbeat = setInterval(ping, Math.ceil(snapshot.audio_policy.resume_window_ms / 6))
    const uuid = Uint8Array.from(grant.burst_id.replaceAll('-', '').match(/../g), n => parseInt(n, 16))
    const start = performance.now()
    for (let i = 0; i < packets.length; i++) {
      const due = start + 20 * (i + 1)
      while (performance.now() < due) await new Promise(r => setTimeout(r, Math.max(1, due - performance.now())))
      const data = Uint8Array.from(atob(packets[i]), c => c.charCodeAt(0))
      const msg = new Uint8Array(34 + data.length), view = new DataView(msg.buffer)
      msg.set([5, 1]); msg.set(uuid, 2); view.setUint32(18, i); view.setUint16(22, 1)
      view.setBigUint64(24, BigInt(Math.floor(performance.now()) + grant.clock_offset_ms))
      view.setUint16(32, data.length); msg.set(data, 34)
      const sent = performance.now()
      source.push(sent)
      lateness.push(sent - due)
      ws.send(msg)
    }
    send({ type: 'burst_end', burst_id: grant.burst_id, final_next_sequence: packets.length })
    const end = await until(() => messages.find(m => m.type === 'ptt_ended' && m.burst_id === grant.burst_id))
    if (end.result !== 'complete' || end.state !== 'sealed' || end.final_next_sequence !== packets.length) throw Error('Incomplete source')
    return { source, lateness, burst: grant.burst_id }
  } finally { clearInterval(heartbeat); ws.close(1000) }
}

async function trial(browser, kind, offset) {
  const page = await browser.newPage({ serviceWorkers: 'block' })
  page.setDefaultTimeout(12000)
  try {
    const scheduling = [], wire = []
    let start, relayError, index = 0
    await page.routeWebSocket(/\/ws$/, route => {
      const server = route.connectToServer()
      let tail = Promise.resolve(), release = 0
      route.onMessage(msg => server.send(msg))
      server.onMessage(msg => {
        const at = performance.now()
        let hold = 0
        if (typeof msg !== 'string') {
          start ??= at
          const t = offset + at - start
          while (index + 1 < trace.length && trace[index + 1][0] <= t) index++
          if (kind === 'trace' && t > trace.at(-1)[0]) relayError = Error('Trace ended before media')
          hold = kind === 'trace' ? trace[index][1] : kind === 'hold' ? 80 : 0
          const first = msg.readUInt32BE(18), count = msg.readUInt16BE(22)
          for (let i = 0; i < count; i++) wire.push(first + i)
        }
        release = Math.max(release, at + hold)
        const deadline = release
        tail = tail.then(async () => {
          const left = deadline - performance.now()
          if (left > 0) await sleep(left)
          if (typeof msg !== 'string') scheduling.push(Math.abs(performance.now() - deadline))
          route.send(msg)
        }).catch(error => { relayError = error })
      })
    })
    await observeAudio(page, true, false, true, undefined, mountedProbe)
    await page.goto(base.href)
    const room = 'FIELD.' + crypto.randomUUID().replaceAll('-', '').toUpperCase()
    await page.getByLabel('Channel', { exact: true }).fill(room)
    await page.getByRole('button', { name: 'Connect', exact: true }).click()
    await page.waitForFunction(() => document.querySelector('.ptt')?.disabled === false)
    const { source, lateness, burst } = await page.evaluate(speak, { room, packets })
    await page.waitForFunction(() => window.audioProbe.ended >= 1)
    const evidence = await page.evaluate(() => window.audioProbe.evidence())
    if (relayError) throw relayError
    if (evidence.collectionError || evidence.sampleRate !== 48000) throw Error('Incomplete Chrome render capture')
    const frames = evidence.events.filter(e => e.source === 'worklet' && e.type === 'played' && e.frame)
    if (wire.length !== 250 || frames.length !== 250 || frames.some((f, i) =>
      f.cursor.burstId !== burst || f.cursor.nextSequence !== i + 1 || wire[i] !== i)) throw Error('Missing or reordered phrase')
    const pcm = renderPcm(evidence)
    const [first, last] = playbackInterval(evidence.events)
    const samples = renderInterval(pcm, first, last, 'output')
    const arrival = []
    for (const event of evidence.events.filter(e => e.source === 'websocket' && e.direction === 'receive' && e.type === 'media')) {
      const bytes = Buffer.from(event.bytes)
      let pos = 24
      for (let i = 0; i < event.frames; i++) {
        const size = bytes.readUInt16BE(pos + 8)
        const seq = event.firstSequence + i
        if (seq !== arrival.length || bytes.subarray(pos + 10, pos + 10 + size).toString('base64') !== packets[seq]) {
          throw Error('Browser received different Opus bytes or sequence')
        }
        arrival.push(event.observedAt)
        pos += 10 + size
      }
      if (pos !== bytes.length) throw Error('Unaccounted wire bytes')
    }
    if (arrival.length !== packets.length) throw Error('Incomplete browser wire evidence')
    const hash = createHash('sha256')
    let gaps = 0
    for (const [i, frame] of frames.entries()) {
      const end = frame.renderFrame - first
      const chunk = samples.subarray(end - 960, end)
      hash.update(Buffer.from(chunk.buffer, chunk.byteOffset, chunk.byteLength))
      if (i && (speech[i] || speech[i - 1])) gaps += Math.max(0, frame.renderFrame - frames[i - 1].renderFrame - 960) / 48
    }
    if (!samples.some(x => Math.abs(x) > .001)) throw Error('Silent renderer')
    if (p95(scheduling) > 20) throw Error('Replay scheduling uncertainty exceeds one frame')
    return { kind, offset, pcm_sha256: hash.digest('hex'), gaps_ms: gaps, scheduling_p95_ms: p95(scheduling),
      send_late_ms: lateness, arrival_ms: arrival.map((t, i) => t - source[i]),
      render_frames: frames.map(f => f.renderFrame - first),
      delays_ms: frames.map((f, i) => f.observedAt - source[i]) }
  } finally { await page.close() }
}

{
  const results = []
  const controls = []
  // Each treatment occurs in each position twice across six independent launches.
  const orders = [
    ['plain', 'repeat', 'hold'], ['hold', 'repeat', 'plain'], ['repeat', 'hold', 'plain'],
    ['plain', 'hold', 'repeat'], ['hold', 'plain', 'repeat'], ['repeat', 'plain', 'hold'],
  ]
  let version
  const pairs = mode === 'qualify' ? orders.length : Math.floor(trace.at(-1)[0] / 5500)
  if (!pairs) throw Error('Trace has no complete replay interval')
  for (let i = 0; i < pairs; i++) {
    const offset = mode === 'qualify' ? 0 : i * 5500
    const browser = await launch()
    try {
      version = browser.version()
      const group = []
      for (const kind of mode === 'qualify' ? orders[i] : ['plain', 'trace']) {
        const row = await trial(browser, kind, offset)
        await writeFile(resolve(directory, i + '-' + kind + '.json'), JSON.stringify(row), { flag: 'wx' })
        if (group.length && row.pcm_sha256 !== group[0].pcm_sha256) throw Error('Rendered phrase differs from unshaped control')
        results.push(row)
        group.push(row)
      }
      if (mode === 'qualify') {
        const ordered = ['plain', 'repeat', 'hold'].map(kind => group.find(row => row.kind === kind))
        const [a, b, held] = ordered.map(row => median(row.delays_ms))
        controls.push({ aa_ms: b - a, hold_error_ms: held - (a + b) / 2 - 80,
          within_phrase_p95_ms: ordered.map((row, j) => p95(row.delays_ms.map(v => Math.abs(v - [a, b, held][j])))) })
      }
    } finally { await browser.close() }
  }
  const byKind = {}
  for (const kind of new Set(results.map(r => r.kind))) {
    const rows = results.filter(r => r.kind === kind)
    const delayMetric = mode === 'variation' && kind === 'trace' ? 'fastest_path_normalized_delay_p95_ms' : 'delay_p95_ms'
    byKind[kind] = { phrases: rows.length, [delayMetric]: p95(rows.flatMap(r => r.delays_ms.filter((_, i) => speech[i]))),
      added_render_break_p95_ms: p95(rows.map(r => r.gaps_ms)), gap_free: rows.filter(r => r.gaps_ms === 0).length }
  }
  const calibration = {}
  for (const key of controls.length ? ['aa_ms', 'hold_error_ms'] : []) {
    const data = controls.map(row => row[key])
    const mean = data.reduce((a, b) => a + b) / data.length
    const sd = Math.sqrt(data.reduce((sum, value) => sum + (value - mean) ** 2, 0) / (data.length - 1))
    // Two-sided Student interval for the mean, five degrees of freedom.
    const radius = 2.571 * sd / Math.sqrt(data.length)
    calibration[key] = { mean, sd, ci95: [mean - radius, mean + radius] }
  }
  const qualified = controls.length ? controls.every(row => Math.abs(row.aa_ms) <= 20 && Math.abs(row.hold_error_ms) <= 20
    && row.within_phrase_p95_ms.every(v => v <= 20))
    && Object.values(calibration).every(stat => stat.ci95.every(v => Math.abs(v) <= 20)) : undefined
  const summary = { mode, chrome: version, phrase_sha256: digest(phrase), clean_sha256: digest(clean),
    trace_sha256: digest(await readFile(traceFile)), assets, metrics: byKind, controls, calibration, qualified }
  await writeFile(resolve(directory, 'result.json'), JSON.stringify(summary, null, 2), { flag: 'wx' })
  if (qualified === false) throw Error('Unshaped repeat or 80 ms control exceeds one frame; see result.json')
  console.log(JSON.stringify(summary.metrics))
}
