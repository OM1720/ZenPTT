// Local PCM continuity check. Render-frame labels are diagnostic ordinals.
import { createRequire } from 'node:module'
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs'
import { resolve } from 'node:path'
const [workspace, output] = process.argv.slice(2)
const require = createRequire(resolve(workspace, 'web/package.json'))
const { chromium } = require('@playwright/test')
const policy = JSON.parse(readFileSync(resolve(workspace, 'tests/protocol_v5/policy.json'), 'utf8'))
mkdirSync(output, { recursive: true })
const worklet = `
class ClockProbe extends AudioWorkletProcessor {
  constructor(options) {
    super(); this.rows = []; this.errors = []; this.sampleErrors = 0;
    this.graphChangeAfter = options?.processorOptions?.graphChangeAfter;
    this.samples = 0; this.nextSample = 1; this.offset = 0;
    this.port.onmessage = () => this.port.postMessage({ rows: this.rows,
      errors: this.errors, sampleErrors: this.sampleErrors, samples: this.samples });
  }
  process(inputs) {
    const pcm = inputs[0]?.[0];
    if (!pcm) return true;
    let firstIndex = -1, lastIndex = -1;
    for (let i = 0; i < pcm.length; i++) {
      const value = pcm[i] * 16777216;
      if (value === 0) continue;
      if (firstIndex === -1) firstIndex = value;
      lastIndex = value;
      if (value !== this.nextSample) {
        this.sampleErrors++;
        if (this.errors.length < 256) this.errors.push({ offset: this.offset+i,
          expected: this.nextSample, actual: value, rawFrame: currentFrame });
      }
      this.nextSample = value + 1; this.samples++;
      if (this.samples === this.graphChangeAfter) this.port.postMessage('change-graph');
    }
    if (firstIndex !== -1) this.rows.push([this.offset, currentFrame, pcm.length, firstIndex, lastIndex]);
    this.offset += pcm.length;
    return true;
  }
}
registerProcessor('clock-probe', ClockProbe);
`
let browser
try {
  browser = await chromium.launch({ channel: 'chrome', headless: true,
    executablePath: process.env.ZENPTT_CHROME_EXECUTABLE,
    args: ['--autoplay-policy=no-user-gesture-required'] })
  const page = await browser.newPage()
  // A real loopback origin supplies secure-context AudioWorklet support.
  const { createServer } = await import('node:http')
  const server = createServer((_req, res) => res.end('<!doctype html><title>Clock probe</title>'))
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  try {
    await page.goto(`http://127.0.0.1:${server.address().port}`)
    const result = await page.evaluate(async ({ worklet, maxBurstMs }) => {
      const context = new AudioContext({ sampleRate: 48000 })
      const url = URL.createObjectURL(new Blob([worklet], { type: 'text/javascript' }))
      await context.audioWorklet.addModule(url); URL.revokeObjectURL(url)
      // Change the graph between two default maximum-length bursts (V5-05).
      const burstSamples = context.sampleRate * maxBurstMs / 1000
      const length = 2 * burstSamples
      const buffer = context.createBuffer(1, length, context.sampleRate)
      const values = buffer.getChannelData(0)
      for (let i = 0; i < length; i++) values[i] = (i + 1) / 16777216
      const source = context.createBufferSource(); source.buffer = buffer
      let graphChanged = false
      const taps = [0, 1].map(index => {
        const node = new AudioWorkletNode(context, 'clock-probe', {
          processorOptions: { graphChangeAfter: index === 0 ? burstSamples : undefined },
        })
        node.port.onmessage = ({ data }) => {
          if (data === 'change-graph') {
            const gain = context.createGain()
            gain.connect(context.destination); gain.disconnect()
            graphChanged = true
          }
        }
        source.connect(node); node.connect(context.destination)
        return node
      })
      let processorError = false
      taps.forEach(node => { node.onprocessorerror = () => { processorError = true } })
      await context.resume()
      const ended = new Promise(resolve => { source.onended = resolve })
      source.start()
      try {
        await ended
        const traces = await Promise.all(taps.map(node => new Promise(resolve => {
          node.port.onmessage = ({ data }) => resolve(data); node.port.postMessage('report')
        })))
        return { sampleRate: context.sampleRate, expectedSamples: length, traces, graphChanged, processorError }
      } finally { await context.close() }
    }, { worklet, maxBurstMs: policy.max_burst_ms })
    writeFileSync(resolve(output, 'browser-clock-trace.json'), JSON.stringify(result))
    const summary = result.traces.map(trace => {
      const baseline = trace.rows.length ? trace.rows[0][1] - trace.rows[0][0] : 0
      const anomalies = trace.rows.flatMap((row, i) => row[1] - row[0] !== baseline
        ? [{ row: i, offset: row[0], rawFrame: row[1], delta: row[1] - row[0] - baseline,
          neighbors: trace.rows.slice(Math.max(0, i-2), i+4) }] : [])
      return { samples: trace.samples, sampleErrors: trace.sampleErrors,
        callbacks: trace.rows.length, anomalies }
    })
    const report = { purpose: 'local_pcm_continuity', graphChanged: result.graphChanged,
      status: !result.graphChanged || result.processorError || summary.some(x => x.sampleErrors || x.samples !== result.expectedSamples) ? 'failed' : 'passed',
      traces: summary, expectedSamples: result.expectedSamples, processorError: result.processorError }
    writeFileSync(resolve(output, 'browser-clock-summary.json'), JSON.stringify(report, null, 2))
    console.log(JSON.stringify({ status: report.status, traces: summary.map(({ anomalies, ...r }) => ({ ...r, anomalies: anomalies.length })) }))
    if (report.status !== 'passed') process.exitCode = 1
  } finally { await new Promise(resolve => server.close(resolve)) }
} finally { await browser?.close() }
