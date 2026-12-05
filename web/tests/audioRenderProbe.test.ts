// Controlled render quanta: no browser, microphone, network, or elapsed-time assertions.
import { runInNewContext } from 'node:vm'
import { expect, it, vi } from 'vitest'
import { existsSync, readFileSync } from 'node:fs'
import type { Page, TestInfo } from '@playwright/test'
import { actualRenderSignal, attachAudioEvidence, audioRenderProbeSource, audioRenderProbeUrl,
  capturedRenderInput, observeAudio, renderPcm } from './audioRenderProbe'
import type { AudioEvidence } from './audioRenderProbe'
import { assertSignal, signal, trimSilence } from './signal'

vi.mock('@playwright/test', () => ({ defineConfig: (value: unknown) => value }))

function fixture(rate = 48000) {
  const replies: Record<string, unknown>[] = []
  const listeners: ((event: { data: unknown }) => void)[] = []
  const commands: unknown[] = []
  class Original {
    port = {
      addEventListener: (_: string, listener: typeof listeners[number]) => listeners.push(listener),
      postMessage: (message: Record<string, unknown>) => replies.push(structuredClone(message)),
    }
    calls = 0
    offset = 7
    constructor() { this.port.addEventListener('message', event => commands.push(event.data)) }
    process(inputs: Float32Array[][], outputs: Float32Array[][]) {
      this.calls++
      this.offset += 128
      const input = inputs[0]?.[0], output = outputs[0]?.[0]
      if (input && output) output.set(input.map(value => value / 2))
      return this.calls < 3
    }
  }
  const registered: Record<string, typeof Original> = {}
  const realm = { sampleRate: rate, currentFrame: 0,
    registerProcessor: (name: string, processor: typeof Original) => { registered[name] = processor } }
  runInNewContext(audioRenderProbeSource, realm)
  realm.registerProcessor('unrelated', Original)
  realm.registerProcessor('zenptt-audio', Original)
  const processor = new registered['zenptt-audio']!()
  const command = (data: unknown) => listeners.forEach(listener => listener({ data }))
  const snapshot = () => { command({ type: 'test_audio_snapshot', id: replies.length }); return replies.at(-1)! }
  return { realm, registered, Original, processor, command, commands, replies, snapshot }
}

it('records actual PCM and render gaps while preserving the processor output, return value and commands', () => {
  const f = fixture(), input = Float32Array.from({ length: 128 }, (_, i) => (i + 1) / 128)
  expect(f.registered.unrelated).toBe(f.Original)
  f.command({ type: 'capture', requestId: 'request' })
  for (const [index, frame] of [0, 128, 384].entries()) {
    f.realm.currentFrame = frame
    const output = new Float32Array(128)
    expect(f.processor.process([[input]], [[output]])).toBe(index < 2)
    expect(output).toEqual(input.map(value => value / 2))
  }
  const snapshot = f.snapshot()
  expect(f.commands[0]).toEqual({ type: 'capture', requestId: 'request' })
  expect(f.processor.calls).toBe(3)
  expect(f.processor.offset).toBe(7 + 384)
  expect(snapshot).toMatchObject({ sampleRate: 48000, renderFrame: 384, truncated: false,
    blocks: [0, 128, 384].map((renderFrame, i) => ({ renderFrame, offset: i * 128, samples: 128, inputSamples: 128, outputSamples: 128 })) })
  expect(Array.from(snapshot.input as Float32Array)).toEqual([...input, ...input, ...input])
  expect(Array.from(snapshot.output as Float32Array)).toEqual([...input, ...input, ...input].map(value => value / 2))
})

it('keeps missing input explicit and snapshots independent of later rendering', () => {
  const f = fixture()
  f.processor.process([], [[new Float32Array(128)]])
  const first = f.snapshot()
  f.realm.currentFrame = 128
  f.processor.process([[new Float32Array(128).fill(1)]], [[new Float32Array(128)]])
  expect(first).toMatchObject({ blocks: [{ inputSamples: 0, outputSamples: 128 }] })
  expect(Array.from(first.input as Float32Array)).toEqual(Array(128).fill(0))
  expect((first.output as Float32Array).length).toBe(128)
  expect((f.snapshot().output as Float32Array).length).toBe(256)
})

it('marks bounded evidence as truncated without stopping or altering the original processor', () => {
  const f = fixture(128)
  for (let i = 0; i < 31; i++) {
    f.realm.currentFrame = i * 128
    const output = new Float32Array(128)
    f.processor.process([[new Float32Array(128).fill(1)]], [[output]])
    expect(Array.from(output)).toEqual(Array(128).fill(0.5))
  }
  const snapshot = f.snapshot()
  expect(snapshot.truncated).toBe(true)
  expect(snapshot.blocks).toHaveLength(30)
  expect(snapshot.input).toHaveLength(128 * 30)
  expect(f.processor.calls).toBe(31)
})

it('checks every sample of aligned PCM', () => {
  const source = signal(48000)
  expect(() => assertSignal(source, source, 48000)).not.toThrow()
  expect(() => assertSignal(source, source.slice(0, -1), 48000)).toThrow('PCM duration mismatch')
})

it('rejects a missing frame and extra output in aligned PCM', () => {
  const source = signal(48000)
  expect(() => assertSignal(source, source.slice(0, -960), 48000)).toThrow('PCM duration mismatch')
  expect(() => assertSignal(source, new Float32Array(source.length + 1), 48000)).toThrow('PCM duration mismatch')
})

function recorded(input: Float32Array, output: Float32Array, events: Record<string, unknown>[]): AudioEvidence {
  const pack = (pcm: Float32Array) => Buffer.from(pcm.buffer).toString('base64')
  return { available: true, collectionError: null, sampleRate: 48000, events,
    render: { available: true, truncated: false, input: pack(input), output: pack(output),
      blocks: Array.from({ length: input.length / 128 }, (_, i) => ({
        renderFrame: i * 128, offset: i * 128, samples: 128, inputSamples: 128, outputSamples: 128,
      })) },
  }
}

function completedPlayback(start: number, end: number) {
  const burstId = `burst-${start}`, count = (end - start) / 960
  return [
    { source: 'main', direction: 'post', type: 'start', burstId: `epoch:${burstId}` },
    ...Array.from({ length: count }, (_, i) => ({ source: 'worklet', type: 'played', frame: true,
      renderFrame: start + (i + 1) * 960, cursor: { incarnation: 'epoch', burstId, nextSequence: i + 1 } })),
    { source: 'worklet', type: 'played', frame: false, renderFrame: end,
      cursor: { incarnation: 'epoch', burstId, finalNextSequence: count } },
  ]
}

it('retains every PCM sample across repeated activity spans of one completed burst', () => {
  const source = signal(48000, 1), received = new Float32Array(48000 + 4096)
  received.set(source.subarray(0, 24000)); received.set(source.subarray(24000), 28096)
  const events: Record<string, unknown>[] = [
    { source: 'worklet', type: 'capture_started', requestId: 'one', renderFrame: 0 },
    { source: 'worklet', type: 'stopped', requestId: 'one', renderFrame: 48000 },
    { source: 'main', direction: 'post', type: 'start', burstId: 'epoch:burst' },
    { source: 'worklet', type: 'playback', active: true, renderFrame: 0 },
    { source: 'worklet', type: 'playback', active: false, renderFrame: 24064 },
    { source: 'worklet', type: 'playback', active: true, renderFrame: 28032 },
    ...Array.from({ length: 50 }, (_, i) => ({ source: 'worklet', type: 'played', frame: true,
      renderFrame: (i + 1) * 960 + (i >= 25 ? 4096 : 0),
      cursor: { incarnation: 'epoch', burstId: 'burst', nextSequence: i + 1 } })),
    { source: 'worklet', type: 'playback', active: false, renderFrame: received.length },
    { source: 'worklet', type: 'played', frame: false, renderFrame: received.length,
      cursor: { incarnation: 'epoch', burstId: 'burst', finalNextSequence: 50 } },
  ]
  const evidence = recorded(new Float32Array(received.length), received, events)
  const sourceEvidence = recorded(new Float32Array(48128), new Float32Array(48128), events)
  const result = actualRenderSignal(sourceEvidence, evidence)
  expect(result.received).toEqual(received)
  expect(() => assertSignal(source, result.received, 48000)).toThrow('PCM duration mismatch')
  expect(evidence.render).toEqual(recorded(new Float32Array(received.length), received, events).render)
  const missing = structuredClone(evidence)
  const replies = missing.events as Record<string, unknown>[]
  replies.splice(replies.findIndex(event => event.type === 'played' &&
    (event.cursor as { nextSequence?: number })?.nextSequence === 25), 1)
  expect(() => actualRenderSignal(sourceEvidence, missing)).toThrow('complete consumption')
  const wrong = structuredClone(evidence)
  const start = (wrong.events as Record<string, unknown>[]).find(event => event.source === 'main')!
  start.burstId = 'another:burst'
  expect(() => actualRenderSignal(sourceEvidence, wrong)).toThrow('complete consumption')

})

it('compares two sequential ECHO rounds on one processor using each capture and completed playback', () => {
  const quantum = 128
  const phraseSamples = 2 * 960
  const stride = 2 * phraseSamples + 2 * quantum
  const input = new Float32Array(2 * stride + quantum).fill(0.5)
  const output = new Float32Array(input.length)
  const evidence = recorded(input, output, [])
  for (const round of [0, 1]) {
    const phrase = new Float32Array(phraseSamples).fill(round === 0 ? 0.25 : -0.25)
    const captureStart = quantum + round * stride, captureStop = captureStart + phrase.length
    const playbackStart = captureStop + quantum, playbackStop = playbackStart + phrase.length
    input.set(phrase, captureStart)
    output.set(phrase, playbackStart)
    const events = evidence.events as Record<string, unknown>[]
    events.push(
      { source: 'worklet', type: 'capture_started', requestId: `echo-${round}`, renderFrame: captureStart },
      { source: 'worklet', type: 'stopped', requestId: `echo-${round}`, renderFrame: captureStop },
      ...completedPlayback(playbackStart, playbackStop),
    )
    Object.assign(evidence, recorded(input, output, events))
    const { source, received } = actualRenderSignal(evidence, evidence)
    expect(source).toEqual(phrase)
    expect(received).toEqual(phrase)
  }
})

it('compares the last actual capture and playback, excluding microphone samples outside capture', () => {
  const phrase = signal(48000, 1)
  const senderInput = new Float32Array(48000 * 2 + 256)
  senderInput.fill(0.5, 0, 48000 + 128)
  senderInput.set(phrase, 48000 + 128)
  senderInput.fill(0.5, 96000 + 128)
  const sender = recorded(senderInput, new Float32Array(senderInput.length), [
    { source: 'worklet', type: 'capture_started', requestId: 'old', renderFrame: 0 },
    { source: 'worklet', type: 'stopped', requestId: 'old', renderFrame: 48000 },
    { source: 'worklet', type: 'capture_started', requestId: 'current', renderFrame: 48128 },
    { source: 'worklet', type: 'stopped', requestId: 'current', renderFrame: 96128 },
  ])
  const receiverOutput = new Float32Array(96000)
  receiverOutput.fill(0.5, 0, 48000)
  receiverOutput.set(phrase, 48000)
  const receiver = recorded(new Float32Array(96000), receiverOutput, [
    ...completedPlayback(0, 48000),
    ...completedPlayback(48000, 96000),
  ])
  const senderRender = sender.render as { blocks: { inputSamples: number }[] }
  senderRender.blocks[0]!.inputSamples = 0 // Worklet input is absent before the microphone is wired.
  const receiverRender = receiver.render as { blocks: { renderFrame: number }[] }
  for (const block of receiverRender.blocks.slice(1)) block.renderFrame += 2048
  receiverRender.blocks[2]!.renderFrame = receiverRender.blocks[1]!.renderFrame
  for (const event of receiver.events as { renderFrame: number }[]) {
    if (event.renderFrame >= 48000) event.renderFrame += 2048
  }
  const { source, received } = actualRenderSignal(sender, receiver)
  expect(source).toEqual(phrase)
  expect(received).toEqual(phrase)
  expect(() => assertSignal(trimSilence(Array.from(source)), trimSilence(Array.from(received)), 48000)).not.toThrow()
})

it('rejects missing events and discontinuous or truncated render quanta', () => {
  const pcm = signal(48000, 1)
  const sender = recorded(pcm, new Float32Array(pcm.length), [
    { source: 'worklet', type: 'capture_started', requestId: 'current', renderFrame: 0 },
    { source: 'worklet', type: 'stopped', requestId: 'current', renderFrame: 48000 },
  ])
  const receiver = recorded(new Float32Array(pcm.length), pcm, [
    ...completedPlayback(0, 48000),
  ])
  expect(() => actualRenderSignal(sender, { ...receiver, events: [] })).toThrow('boundaries')
  const render = receiver.render as { blocks: { renderFrame: number }[]; truncated: boolean }
  for (const block of render.blocks.slice(10)) block.renderFrame += 128
  const stop = (receiver.events as { renderFrame: number }[]).at(-1)!
  stop.renderFrame += 128
  expect(() => actualRenderSignal(sender, receiver)).toThrow('quantum')
  for (const block of render.blocks.slice(10)) block.renderFrame -= 128
  stop.renderFrame -= 128
  render.truncated = true
  expect(() => actualRenderSignal(sender, receiver)).toThrow('Incomplete')
})

it('admits fully reconciled stale browser clocks without changing any recorded PCM', () => {
  const f = fixture()
  const silent = new Float32Array(128)
  const voiced = new Float32Array(128).fill(0.5)
  f.processor.process([[silent]], [[new Float32Array(128)]])
  f.processor.port.postMessage({ type: 'capture_started', renderFrame: 0 })
  f.processor.process([[voiced]], [[new Float32Array(128)]])
  f.realm.currentFrame = 256
  f.processor.port.postMessage({ type: 'stopped', renderFrame: 256 })
  expect(f.replies.slice(0, 2).map(event => event.renderOffset)).toEqual([128, 256])
  const snapshot = f.snapshot()
  const captured = renderPcm({ available: true, collectionError: null, sampleRate: 48000, render: {
    ...snapshot, available: true,
    input: Buffer.from((snapshot.input as Float32Array).buffer).toString('base64'),
    output: Buffer.from((snapshot.output as Float32Array).buffer).toString('base64'),
  } })
  expect(capturedRenderInput(captured, 128, 256)).toEqual(voiced)
  expect(() => capturedRenderInput(captured, 129, 256)).toThrow('complete recorded input quanta')

  const phrase = signal(48000, 1)
  const evidence = recorded(phrase, phrase, [
    { source: 'worklet', type: 'capture_started', requestId: 'echo', renderFrame: 0 },
    { source: 'worklet', type: 'stopped', requestId: 'echo', renderFrame: phrase.length },
    ...completedPlayback(0, phrase.length),
  ])
  const render = evidence.render as { blocks: { renderFrame: number }[] }
  // Saved ECHO failure: 17024, 17024, 17280; no callback or samples absent.
  render.blocks[134]!.renderFrame = 17024
  // Several missed global-scope updates must also catch up to the exact count.
  render.blocks[200]!.renderFrame = render.blocks[199]!.renderFrame
  render.blocks[201]!.renderFrame = render.blocks[199]!.renderFrame
  const before = structuredClone(evidence)
  const result = actualRenderSignal(evidence, evidence)
  expect(result.source).toEqual(phrase)
  expect(result.received).toEqual(phrase)
  expect(evidence).toEqual(before)
})

it('rejects clock rollback, partial catch-up, unresolved lag and ambiguous boundary counts', () => {
  const phrase = signal(48000, 1)
  const evidence = recorded(phrase, phrase, [
    { source: 'worklet', type: 'capture_started', requestId: 'echo', renderFrame: 0 },
    { source: 'worklet', type: 'stopped', requestId: 'echo', renderFrame: phrase.length },
    ...completedPlayback(0, phrase.length),
  ])
  const render = evidence.render as { blocks: { renderFrame: number; inputSamples: number }[] }
  render.blocks[134]!.renderFrame = 16896 // Backwards, not a stale repeated clock.
  expect(() => actualRenderSignal(evidence, evidence)).toThrow('quantum')
  render.blocks[134]!.renderFrame = 17024
  render.blocks[135]!.renderFrame = 17152 // Catch-up must match 17280 exactly.
  expect(() => actualRenderSignal(evidence, evidence)).toThrow('quantum')
  render.blocks[135]!.renderFrame = 17280
  render.blocks[134]!.inputSamples = 0
  expect(() => actualRenderSignal(evidence, evidence)).toThrow('quantum')
  render.blocks[134]!.inputSamples = 128
  const last = render.blocks.at(-1)!
  last.renderFrame -= 128
  expect(() => actualRenderSignal(evidence, evidence)).toThrow('complete render quanta')
  last.renderFrame += 128
  // A stale block at the exclusive end must not silently extend the interval.
  for (const event of evidence.events as { renderFrame: number }[]) {
    if (event.renderFrame === phrase.length) event.renderFrame -= 128
  }
  last.renderFrame -= 128
  expect(() => actualRenderSignal(evidence, evidence)).toThrow(/boundaries|complete render quanta/)
})

it('rejects a lost PCM block even if the remaining raw clock contains a stale update', () => {
  const phrase = signal(48000, 1)
  const evidence = recorded(phrase, phrase, [
    { source: 'worklet', type: 'capture_started', requestId: 'echo', renderFrame: 0 },
    { source: 'worklet', type: 'stopped', requestId: 'echo', renderFrame: phrase.length },
    ...completedPlayback(0, phrase.length),
  ])
  const render = evidence.render as { blocks: { renderFrame: number }[] }
  render.blocks[134]!.renderFrame = 17024
  render.blocks.splice(135, 1)
  expect(() => actualRenderSignal(evidence, evidence)).toThrow('quantum')
})

it('rejects loss of complete rendered frames', () => {
  const pcm = signal(48000, 1)
  const sender = recorded(pcm, new Float32Array(pcm.length), [
    { source: 'worklet', type: 'capture_started', requestId: 'current', renderFrame: 0 },
    { source: 'worklet', type: 'stopped', requestId: 'current', renderFrame: 48000 },
  ])
  const shorter = pcm.slice(0, -5760) // Six complete 20ms frames.
  const receiver = recorded(new Float32Array(shorter.length), shorter, [
    ...completedPlayback(0, shorter.length),
  ])
  const { source, received } = actualRenderSignal(sender, receiver)
  expect(() => assertSignal(trimSilence(Array.from(source)), trimSilence(Array.from(received)), 48000))
    .toThrow('PCM duration mismatch')
})

it('retains partial evidence and collection errors without replacing the original PCM failure', async () => {
  const partial = { available: true, collectionError: 'Render snapshot unavailable', tap: { input: 'recorded' } }
  const page = { evaluate: vi.fn().mockResolvedValue(partial) } as unknown as Page
  const attach = vi.fn(), annotations: TestInfo['annotations'] = []
  const info = { attach, annotations } as unknown as TestInfo
  expect(await attachAudioEvidence(page, info, 'audio-reverse')).toBe(partial.collectionError)
  expect(JSON.parse(attach.mock.calls[0]![1].body)).toEqual(partial)
  attach.mockRejectedValue(new Error('Attachment unavailable'))
  const primary = new Error('PCM duration mismatch')
  await expect((async () => {
    try { throw primary }
    finally { await attachAudioEvidence(page, info, 'audio-reverse') }
  })()).rejects.toBe(primary)
  expect(annotations.at(-1)?.description).toContain('Render snapshot unavailable; Attachment failed: Error: Attachment unavailable')
})

it('serves the observer from a same-origin test mount outside the delivery artifacts', () => {
  const compose = readFileSync(new URL('../compose.test.yaml', import.meta.url), 'utf8')
  const dockerignore = readFileSync(new URL('../.dockerignore', import.meta.url), 'utf8')
  expect(audioRenderProbeUrl).toBe('/web/test-audio/audio-render-probe.js')
  expect(compose).toContain('${ZENPTT_WEB_AUDIO_DIRECTORY:-./.cache/web-audio}:/srv/web/test-audio:ro')
  expect(dockerignore.split(/\r?\n/)).toContain('.cache')
  expect(existsSync(new URL('../public/test-audio/audio-render-probe.js', import.meta.url))).toBe(false)
})


async function observedPage() {
  const posts: unknown[] = [], listeners: ((event: { data: Record<string, unknown> }) => void)[] = []
  const wireSends: unknown[] = []
  class Socket {
    url: string
    protocol = 'zenptt.v5'
    listeners = new Map<string, ((event?: unknown) => void)[]>()
    constructor(url: string) { this.url = url }
    addEventListener(name: string, callback: (event?: unknown) => void) {
      this.listeners.set(name, [...(this.listeners.get(name) ?? []), callback])
    }
    emit(name: string, data?: unknown) { for (const listener of this.listeners.get(name) ?? []) listener(data) }
    send(raw: unknown) { wireSends.push(raw) }
  }
  class Context {
    sampleRate = 48000
    currentTime = 0
    destination = {}
    audioWorklet = { addModule: async () => {} }
    resume = async () => {}
    createScriptProcessor = () => ({ connect() {}, onaudioprocess: null })
    createChannelMerger = () => ({ connect() {} })
    createAnalyser = () => ({ fftSize: 128, getFloatTimeDomainData() {} })
  }
  class Worklet {
    constructor(...args: unknown[]) { void args }
    port = {
      addEventListener: (_: string, callback: typeof listeners[number]) => listeners.push(callback),
      removeEventListener: (_: string, callback: typeof listeners[number]) => listeners.splice(listeners.indexOf(callback), 1),
      postMessage: (message: Record<string, unknown>) => {
        if (message.type !== 'test_audio_snapshot') { posts.push(message); return }
        for (const callback of [...listeners]) callback({ data: { type: 'test_audio_snapshot', id: message.id,
          sampleRate: 48000, truncated: false, blocks: [{ offset: 0, renderFrame: 0, samples: 128, inputSamples: 128, outputSamples: 128 }],
          input: new Float32Array(128), output: new Float32Array(128) } })
      },
    }
    connect() {}
    addEventListener() {}
  }
  const realm = {
    window: {} as Record<string, unknown>, performance: { now: () => 1000, timeOrigin: 10 },
    location: { origin: 'http://127.0.0.1:18081', href: 'http://127.0.0.1:18081/web/' },
    navigator: { mediaDevices: { getUserMedia: async () => ({}) } },
    structuredClone, setTimeout, clearTimeout, Uint8Array, Float32Array, ArrayBuffer, DataView,
    btoa: (value: string) => Buffer.from(value, 'binary').toString('base64'),
  }
  Object.assign(realm.window, { AudioContext: Context, AudioWorkletNode: Worklet, WebSocket: Socket })
  const page = { route: async () => {}, addInitScript: async (fn: (...args: unknown[]) => unknown, args: unknown) => {
    runInNewContext(`(${fn.toString()})(argument)`, { ...realm, argument: args })
  } } as unknown as Page
  await observeAudio(page, true, true)
  const Node = realm.window.AudioWorkletNode as typeof Worklet
  const node = new Node(new Context(), 'zenptt-audio')
  const probe = realm.window.audioProbe as { playbackHeld(): boolean; releasePlayback(): void; evidence(): Promise<AudioEvidence> }
  return { node, probe, posts, Socket: realm.window.WebSocket as typeof Socket, wireSends }
}

it('holds exact accepted post objects once and records their real release and API return', async () => {
  vi.useFakeTimers()
  try {
    const f = await observedPage(), cursor = { incarnation: 'original', burstId: 'burst', burstIndex: 0, nextSequence: 1 }
    const messages = [{ type: 'start', burstId: 'burst' }, { type: 'frame', cursor, epoch: 0, packet: new Uint8Array([1, 2]) },
      { type: 'end', cursor, epoch: 0 }]
    for (const message of messages) f.node.port.postMessage(message)
    expect(f.posts).toEqual([]); expect(f.probe.playbackHeld()).toBe(true)
    f.probe.releasePlayback()
    expect(f.posts).toEqual(messages)
    expect(f.posts[1]).toBe(messages[1])
    const evidence = await f.probe.evidence(), events = evidence.events as { source: string; direction: string }[]
    expect(events.filter(row => row.source === 'main' && row.direction === 'post_return')).toHaveLength(3)
    expect(events.filter(row => row.source === 'main' && row.direction === 'release_return')).toHaveLength(3)
    expect(() => f.probe.releasePlayback()).toThrow()
  } finally { vi.useRealTimers() }
})

it('refuses changed accepted packet bytes before release', async () => {
  const f = await observedPage(), packet = new Uint8Array([1, 2])
  f.node.port.postMessage({ type: 'frame', packet }); f.node.port.postMessage({ type: 'end' })
  packet[0] = 9
  expect(() => f.probe.releasePlayback()).toThrow('Accepted playback command changed')
  expect(f.posts).toEqual([])
})

it('captures literal wire API return and source while omitting resume credentials', async () => {
  vi.useFakeTimers()
  try {
    const f = await observedPage(), socket = new f.Socket('ws://127.0.0.1:18081/ws')
    socket.emit('open')
    socket.emit('message', { data: JSON.stringify({ type: 'snapshot', channel_incarnation_id: 'original', resume_token: 'secret' }) })
    socket.emit('message', { data: '{"type":"ptt_granted"}' })
    const packet = new Uint8Array(35); packet[0] = 5; packet[1] = 1
    new DataView(packet.buffer).setUint16(22, 1)
    socket.send(packet.buffer)
    expect(f.wireSends[0]).toBe(packet.buffer)
    const evidence = await f.probe.evidence(), events = evidence.events as Record<string, unknown>[]
    const returned = events.find(row => row.source === 'websocket' && row.direction === 'send_return' && row.type === 'media')
    expect(returned?.bytes).toEqual(Array.from(packet))
    expect(events.find(row => row.direction === 'open')?.url).toBe('ws://127.0.0.1:18081/ws')
    expect(JSON.stringify(evidence)).not.toContain('secret')
  } finally { vi.useRealTimers() }
})

it('restart configuration permits only its frozen owning web job or the isolated local default', async () => {
  for (const [project, job, allowed] of [['check-fixture-web', 'check-fixture-web', true],
    ['zenptt-web-gate', '', false], ['zenptt-other-project', 'check-fixture-web', false],
    ['check-other-web', 'check-fixture-web', false], ['zenptt-web-gate', 'check-fixture-web', false]] as const) {
    vi.resetModules(); vi.stubEnv('ZENPTT_WEB_TEST_PROJECT', project); vi.stubEnv('ZENPTT_TEST_JOB', job)
    vi.stubEnv('ZENPTT_WEB_URL', 'http://127.0.0.1:18081')
    try {
      const imported = import('../playwright.restart.config')
      if (allowed) await expect(imported).resolves.toHaveProperty('default')
      else await expect(imported).rejects.toThrow('isolated production test stack')
    } finally { vi.unstubAllEnvs() }
  }
})
