// Checks microphone-change and capture-cue races with disconnect or release using fake Web Audio.
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { readFileSync } from 'node:fs'
import { decodeMedia, UPLINK } from '../protocol'
import { ZenPttClient } from '../ZenPttClient'
import { BrowserAudio } from './BrowserAudio'
import type { AudioReply } from './messages'

class Track {
  enabled = true
  readyState = 'live'
  onended: (() => void) | null = null
  stop() { this.readyState = 'ended' }
}
class Stream {
  track = new Track()
  getTracks() { return [this.track] }
  getAudioTracks() { return [this.track] }
}
class CueSource {
  onended: (() => void) | null = null
  connect() {}
  start() {}
  stop = vi.fn()
  disconnect() {}
  end() { this.onended?.() }
}
class Context {
  state = 'running'
  sampleRate = 48000
  currentTime = 0
  destination = {}
  onstatechange: (() => void) | null = null
  audioWorklet = { addModule: async () => {} }
  source = { connect: vi.fn(), disconnect: vi.fn() }
  resume = async () => { this.state = 'running' }
  close = async () => { this.state = 'closed' }
  createMediaStreamSource() { return this.source }
  readonly buffers: Float32Array[] = []
  readonly cues: CueSource[] = []
  createBuffer(_channels: number, samples: number) {
    const pcm = new Float32Array(samples)
    this.buffers.push(pcm)
    return { getChannelData: () => pcm }
  }
  createBufferSource() { const cue = new CueSource(); this.cues.push(cue); return cue }
  constructor() { contexts.push(this) }
}
class Worklet {
  onprocessorerror: (() => void) | null = null
  connect = vi.fn()
  disconnect = vi.fn()
  port = {
    onmessage: null as ((event: { data: AudioReply }) => void) | null,
    postMessage: vi.fn(), close: vi.fn(),
  }
  constructor() {
    worklets.push(this)
    queueMicrotask(() => this.reply({ type: 'ready' }))
  }
  reply(data: AudioReply) { this.port.onmessage?.({ data }) }
}
class Socket extends EventTarget {
  readyState = 0
  bufferedAmount = 0
  protocol = 'zenptt.v5'
  sent: (string | ArrayBuffer)[] = []
  onopen: (() => void) | null = null
  onmessage: ((event: { data: string }) => void) | null = null
  send(data: string | ArrayBuffer) {
    this.sent.push(data)
    if (typeof data === 'string') { const c = JSON.parse(data)
      if (c.type === 'ping') this.receive({ type: 'pong', id: c.id, client_send_ms: c.client_send_ms, server_receive_ms: c.client_send_ms, server_send_ms: c.client_send_ms })
    }
  }
  close() { this.readyState = 3; this.dispatchEvent(new Event('close')) }
  receive(data: object) { this.onmessage?.({ data: JSON.stringify(data) }) }
}

let contexts: Context[], worklets: Worklet[], streams: Stream[], sockets: Socket[]
let client: ZenPttClient
const microphone = vi.fn()
beforeEach(() => {
  vi.useFakeTimers()
  contexts = []; worklets = []; streams = []; sockets = []
  microphone.mockReset().mockImplementation(async () => {
    const stream = new Stream(); streams.push(stream); return stream
  })
  vi.stubGlobal('AudioContext', Context)
  vi.stubGlobal('AudioWorkletNode', Worklet)
  vi.stubGlobal('navigator', { mediaDevices: { getUserMedia: microphone } })
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true,
    arrayBuffer: async () => Uint8Array.from(readFileSync(new URL('../generated/opus.wasm', import.meta.url))).buffer })))
  client = new ZenPttClient('http://localhost/web/', () => {
    const socket = new Socket(); sockets.push(socket); return socket as unknown as WebSocket
  }, events => new BrowserAudio(events))
})
afterEach(async () => {
  await client.disconnect()
  expect(vi.getTimerCount()).toBe(0)
  vi.useRealTimers()
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

async function join(audioFirst = false) {
  void client.connect('ROOM')
  await vi.advanceTimersByTimeAsync(0)
  const socket = sockets.at(-1)!
  socket.readyState = 1; socket.onopen?.()
  const preparing = audioFirst ? client.enableAudio() : null
  socket.receive({ type: 'snapshot', channel: 'ROOM', member_id: '00000000-0000-0000-0000-000000000001',
    resume_token: 'opaque', generation: 1, channel_incarnation_id: '00000000-0000-0000-0000-000000000002',
    revision: 1, participant_count: 1, eligible_from_index: 0, next_burst_index: 0,
    audio_policy: { audio_lifetime_ms: 5000, group_frames: 3, initial_lease_ms: 3000, active_lease_ms: 3000, max_burst_ms: 60000, resume_window_ms: 3000 }, last_request_seq: 0, floor: null })
  await (preparing ?? client.enableAudio())
  expect(client.getState().audio).toBe('ready')
  return socket
}

it('admits a snapshot while the real audio adapter is still preparing', async () => {
  const socket = await join(true)
  expect(client.getState()).toMatchObject({ status: 'connected', audio: 'ready', error: null })
  expect(socket.sent.filter(value => typeof value === 'string' && JSON.parse(value).type === 'listen')).toHaveLength(1)
  expect(worklets[0]!.port.postMessage).toHaveBeenCalledWith({ type: 'limit', frames: 3000 })
})

it('labels encoded output with sender elapsed time even when the render clock leads', async () => {
  const socket = await join()
  expect(client.pttDown()).toBe(true)
  const request = socket.sent.filter((value): value is string => typeof value === 'string')
    .map(value => JSON.parse(value) as { type: string; request_seq: number }).find(value => value.type === 'ptt_request')!
  contexts[0]!.currentTime = 100
  socket.receive({ type: 'ptt_granted', request_seq: request.request_seq,
    burst_id: '00000000-0000-0000-0000-000000000003', burst_index: 0, granted_at_ms: 0,
    lease_expires_at_ms: 3000, burst_deadline_ms: 60000, clock_offset_ms: 0, clock_error_ms: 1 })
  await vi.advanceTimersByTimeAsync(100)
  expect(contexts[0]!.buffers[0]).toHaveLength(4800)
  expect(streams[0]!.track.enabled).toBe(false)
  contexts[0]!.cues[0]!.end()
  const readyAt = Math.floor(performance.now()), worklet = worklets[0]!
  const order: string[] = [], send = socket.send.bind(socket)
  vi.spyOn(socket, 'send').mockImplementation(data => { if (typeof data !== 'string') order.push('send'); send(data) })
  worklet.port.postMessage.mockImplementation((message: { type: string; sequence?: number }) => {
    if (message.type === 'capture_ack') order.push(`ack:${message.sequence}`)
  })
  for (let sequence = 0; sequence < 3; sequence++) worklet.reply({ type: 'captured',
    requestId: String(request.request_seq), samples: new Float32Array(320), captureSequence: sequence,
    renderFrame: 4800000, readyAt: 100000,
  } as unknown as AudioReply)
  const binary = socket.sent.filter((value): value is ArrayBuffer => typeof value !== 'string')
  expect(binary).toHaveLength(1)
  expect(order).toEqual(['ack:0', 'ack:1', 'ack:2', 'send'])
  expect(decodeMedia(new Uint8Array(binary[0]!), UPLINK).frames.map(frame => frame.sourceTimestampMs)).toEqual([readyAt, readyAt, readyAt])
  for (let sequence = 0; sequence < 3; sequence++) expect(worklet.port.postMessage)
    .toHaveBeenCalledWith({ type: 'capture_ack', requestId: String(request.request_seq), sequence })
})

it('fences queued raw PCM at the elapsed capture deadline before encoding', async () => {
  const events = { packet: vi.fn(), captureEnded: vi.fn(), captureExpired: vi.fn(),
    playback: vi.fn(), played: vi.fn(), quality: vi.fn(), error: vi.fn(), lost: vi.fn() }
  const audio = new BrowserAudio(events)
  try {
    await audio.prepare()
    const cursor = { burstIndex: 0, nextSequence: 0 }
    audio.play(new Uint8Array([1]), cursor)
    audio.startCapture('deadline')
    audio.limitCapture('deadline', 1000)
    contexts[0]!.cues[0]!.end()
    // Deliver queued source data before the overdue timer callback gets its turn.
    vi.spyOn(performance, 'now').mockReturnValue(1001)
    const worklet = worklets[0]!
    for (let sequence = 0; sequence < 2; sequence++) worklet.reply({ type: 'captured',
      requestId: 'deadline', samples: new Float32Array(320), captureSequence: sequence })
    expect(events.packet).not.toHaveBeenCalled()
    expect(events.captureExpired).toHaveBeenCalledExactlyOnceWith('deadline')
    expect(events.lost).not.toHaveBeenCalled()
    expect(contexts[0]!.state).toBe('running')
    for (let sequence = 0; sequence < 2; sequence++) expect(worklet.port.postMessage)
      .toHaveBeenCalledWith({ type: 'capture_ack', requestId: 'deadline', sequence })
    worklet.reply({ type: 'played', cursor, frame: true })
    expect(events.played).toHaveBeenCalledExactlyOnceWith(cursor)
  } finally { audio.dispose() }
})

it('ignores a delayed repeat of an old worklet reply with an equal new frame pending', async () => {
  const events = { packet: vi.fn(), captureEnded: vi.fn(), captureExpired: vi.fn(), playback: vi.fn(), played: vi.fn(),
    quality: vi.fn(), error: vi.fn(), transferred: vi.fn() }
  const audio = new BrowserAudio(events)
  try {
    await audio.prepare()
    const old = { incarnation: 'old', burstId: 'shared', burstIndex: 0, nextSequence: 1 }
    const next = { ...old, incarnation: 'new' }
    audio.play(new Uint8Array([1]), old)
    audio.play(new Uint8Array([2]), next)
    const worklet = worklets[0]!
    worklet.reply({ type: 'played', cursor: old, frame: true })
    worklet.reply({ type: 'transferred', cursor: old, frame: true })
    worklet.reply({ type: 'played', cursor: old, frame: true })
    expect(events.transferred).not.toHaveBeenCalled()
    expect(events.played).toHaveBeenCalledExactlyOnceWith(old)
    worklet.reply({ type: 'played', cursor: next, frame: true })
    expect(events.played.mock.calls).toEqual([[old], [next]])
  } finally { audio.dispose() }
})

it('keeps detailed source closure separate from audio disposal', async () => {
  await join()
  const worklet = worklets[0]!
  await client.setDebugTraceEnabled(true)
  const segment = client.debugTraceStatus().segment!
  worklet.reply({ type: 'debug', segment, ordinal: 1, closed: false, renderFrame: 0,
    debug: { segment, ordinal: 1 } })
  const closing = client.setDebugTraceEnabled(false)
  worklet.reply({ type: 'debug', segment, ordinal: 2, closed: true, renderFrame: 960,
    debug: { segment, ordinal: 2 } })
  await closing
  expect(client.debugTraceStatus()).toMatchObject({ complete: true, closed: true })
  expect(contexts[0]!.state).toBe('running')
  expect(worklet.port.close).not.toHaveBeenCalled()
})

it.each(['processor', 'microphone'] as const)('releases real adapter resources after %s failure and can reconnect', async failure => {
  const socket = await join()
  expect(client.pttDown()).toBe(true)
  const request = socket.sent.filter((value): value is string => typeof value === 'string')
    .map(value => JSON.parse(value) as { type: string; request_seq: number }).find(value => value.type === 'ptt_request')!
  socket.receive({ type: 'ptt_granted', request_seq: request.request_seq,
    burst_id: '00000000-0000-0000-0000-000000000003', burst_index: 0, granted_at_ms: 0, lease_expires_at_ms: 3000, burst_deadline_ms: 60000, clock_offset_ms: 0, clock_error_ms: 1 })
  contexts[0]!.cues[0]!.end()
  const context = contexts[0]!, stream = streams[0]!, worklet = worklets[0]!
  expect(stream.track.enabled).toBe(true)
  if (failure === 'processor') worklet.onprocessorerror!()
  if (failure === 'microphone') { stream.track.readyState = 'ended'; stream.track.onended!() }
  expect(client.getState()).toMatchObject({ status: 'error', audio: 'off', pttAvailable: false })
  expect(client.getState().error).toMatch(/Audio processing stopped|Microphone disconnected|Audio was interrupted/)
  expect(context.state).toBe('closed')
  expect(stream.track.readyState).toBe('ended')
  expect(context.source.disconnect).toHaveBeenCalledOnce()
  expect(worklet.disconnect).toHaveBeenCalledOnce()
  expect(worklet.port.close).toHaveBeenCalledOnce()
  const sent = socket.sent.length
  worklet.reply({ type: 'captured', requestId: String(request.request_seq), samples: new Float32Array(320), captureSequence: 0 })
  await vi.advanceTimersByTimeAsync(200)
  expect(socket.sent).toHaveLength(sent)
  await join()
  expect(client.pttDown()).toBe(true)
})

it('stops a microphone change that completes after disconnect without restoring audio', async () => {
  await join()
  const late = new Stream()
  let resolve!: (stream: Stream) => void
  microphone.mockReturnValueOnce(new Promise<Stream>(done => { resolve = done }))
  const changing = client.selectMicrophone('second')
  await client.disconnect()
  resolve(late)
  await changing
  expect(late.track.readyState).toBe('ended')
  expect(contexts[0]!.source.connect).toHaveBeenCalledTimes(1)
  expect(client.getState()).toMatchObject({ status: 'offline', audio: 'off' })
  await join()
  expect(client.getState().audio).toBe('ready')
})

it('release during the grant cue cancels capture and still requests a stop acknowledgement', async () => {
  const socket = await join()
  client.pttDown()
  const request = socket.sent.filter((value): value is string => typeof value === 'string')
    .map(value => JSON.parse(value) as { type: string; request_seq: number }).find(value => value.type === 'ptt_request')!
  socket.receive({ type: 'ptt_granted', request_seq: request.request_seq,
    burst_id: '00000000-0000-0000-0000-000000000003', burst_index: 0, granted_at_ms: 0, lease_expires_at_ms: 3000, burst_deadline_ms: 60000, clock_offset_ms: 0, clock_error_ms: 1 })
  client.pttUp()
  const worklet = worklets[0]!
  expect(worklet.port.postMessage).toHaveBeenCalledWith({ type: 'stop', requestId: String(request.request_seq) })
  worklet.reply({ type: 'stopped', requestId: String(request.request_seq) })
  await vi.advanceTimersByTimeAsync(101)
  expect(contexts[0]!.cues[0]!.stop).toHaveBeenCalledOnce()
  contexts[0]!.cues[0]!.end()
  expect(worklet.port.postMessage.mock.calls.some(([message]) => message.type === 'capture')).toBe(false)
  expect(streams[0]!.track.enabled).toBe(false)
  expect(client.getState().status).toBe('connected')
})

it('renders two low rejection tones with a 100 ms gap', async () => {
  await join()
  client.pttDown()
  sockets[0]!.receive({ type: 'ptt_denied', request_seq: 1, reason: 'channel_busy' })
  const pcm = contexts[0]!.buffers[0]!
  expect(pcm).toHaveLength(14400)
  expect(pcm.slice(0, 4800).some(value => value !== 0)).toBe(true)
  expect(pcm.slice(4800, 9600).every(value => value === 0)).toBe(true)
  expect(pcm.slice(9600).some(value => value !== 0)).toBe(true)
})

it('context suspension preserves accepted worklet custody and gesture retry reuses the graph', async () => {
  const socket = await join()
  const context = contexts[0]!, worklet = worklets[0]!
  socket.receive({ type: 'burst_started', burst_id: '00112233-4455-6677-8899-aabbccddeeff', burst_index: 0 })
  const literal = Uint8Array.from(Buffer.from('050200112233445566778899aabbccddeeff00000000000100000000000000000001aa', 'hex'))
  // The native event carries the binary envelope without a test encoder.
  socket.onmessage?.({ data: literal.buffer as unknown as string })
  context.state = 'suspended'; context.onstatechange!()
  expect(worklet.disconnect).not.toHaveBeenCalled(); expect(context.state).toBe('suspended')
  expect(client.getState().audioError).toContain('retained queue')
  await client.enableAudio(); expect(context.state).toBe('running'); expect(contexts).toHaveLength(1)
  const frame = worklet.port.postMessage.mock.calls.map(([m]) => m).find(m => m.type === 'frame')!
  worklet.reply({ type: 'transferred', cursor: frame.cursor, frame: true })
  expect(worklet.disconnect).not.toHaveBeenCalled()
  worklet.reply({ type: 'played', cursor: frame.cursor, frame: true })
})
