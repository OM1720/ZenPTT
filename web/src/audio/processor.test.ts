// Checks worklet capture limits, padding, playback order and overflow with real WASM Opus.
// Advances the render clock explicitly to test behavior independently of browser scheduling.
import { readFileSync } from 'node:fs'
import { beforeAll, beforeEach, afterAll, describe, expect, it, vi } from 'vitest'
import { OpusCodec } from './OpusCodec'
import type { AudioCommand, AudioReply } from './messages'

const module = new WebAssembly.Module(readFileSync(new URL('../generated/opus.wasm', import.meta.url)))
interface Processor {
  port: { onmessage: (event: { data: AudioCommand }) => void; replies: AudioReply[] }
  process: (inputs: Float32Array[][], outputs: Float32Array[][]) => boolean
}
let ProcessorClass: new (options: { processorOptions: { module: WebAssembly.Module } }) => Processor
const startDelay = 260 * 48
beforeAll(async () => {
  vi.stubGlobal('sampleRate', 48000)
  vi.stubGlobal('currentFrame', 0)
  vi.stubGlobal('AudioWorkletProcessor', class {
    port = {
      onmessage: () => {}, replies: [] as AudioReply[],
      postMessage(message: AudioReply) { this.replies.push(message) },
    }
  })
  vi.stubGlobal('registerProcessor', (_name: string, processor: typeof ProcessorClass) => { ProcessorClass = processor })
  await import('./processor')
})
afterAll(() => vi.unstubAllGlobals())
beforeEach(() => vi.stubGlobal('currentFrame', 0))
const command = (processor: Processor, data: AudioCommand) => processor.port.onmessage({ data })
const make = () => new ProcessorClass({ processorOptions: { module } })
const tone = Float32Array.from({ length: 320 }, (_, i) => 0.4 * Math.sin(2 * Math.PI * 500 * i / 16000))

describe('worklet rendering with the real WASM codec', () => {
  it('adds ordered scalar trace metadata only to existing replies and closes its segment', () => {
    const processor = make()
    expect(processor.port.replies[0]!.debug).toBeUndefined()
    command(processor, { type: 'debug', segment: 'first' })
    command(processor, { type: 'capture', requestId: 'request' })
    command(processor, { type: 'debug', segment: null })
    const messages = processor.port.replies.slice(1)
    expect(messages.map(m => m.debug?.ordinal)).toEqual([1, 2, 3])
    expect(messages.at(-1)).toMatchObject({ type: 'debug', segment: 'first', closed: true })
    command(processor, { type: 'stop', requestId: 'request' })
    expect(processor.port.replies.at(-1)!.debug).toBeUndefined()
  })
  it('stops on the render clock without waiting for a main-thread timer', () => {
    const processor = make()
    command(processor, { type: 'capture', requestId: 'request' })
    command(processor, { type: 'capture_limit', requestId: 'request', milliseconds: 1000 })
    vi.stubGlobal('currentFrame', 24000)
    command(processor, { type: 'capture_limit', requestId: 'request', milliseconds: 1000 })
    vi.stubGlobal('currentFrame', 72001)
    processor.process([[new Float32Array(128)]], [[new Float32Array(128)]])
    expect(processor.port.replies.at(-1)).toMatchObject({ type: 'capture_expired', requestId: 'request' })
    expect(processor.port.replies.filter(message => message.type === 'captured')).toHaveLength(0)
  })
  it('resuming cannot extend the original 60-second capture deadline', () => {
    const processor = make()
    command(processor, { type: 'capture', requestId: 'request' })
    vi.stubGlobal('currentFrame', 48000 * 59)
    command(processor, { type: 'capture_limit', requestId: 'request', milliseconds: 5000 })
    command(processor, { type: 'capture_limit', requestId: 'request', milliseconds: null })
    vi.stubGlobal('currentFrame', 48000 * 60)
    processor.process([], [[new Float32Array(128)]])
    expect(processor.port.replies.at(-1)).toMatchObject({ type: 'capture_expired', requestId: 'request' })
  })
  it('buffers the configured render-clock delay then renders an open burst before its end', () => {
    const processor = make(), encoder = new OpusCodec(module)
    command(processor, { type: 'start', burstId: 'first' })
    const decoder = new OpusCodec(module), expected: number[] = []
    for (let i = 0; i < 10; i++) {
      const packet = encoder.encode(tone)
      expected.push(...decoder.decode(packet))
      command(processor, { type: 'frame', packet, cursor: { burstIndex: 0, nextSequence: i + 1 } })
    }
    const rendered: number[] = []
    for (let frame = 0; frame < startDelay + 2880; frame += 128) {
      vi.stubGlobal('currentFrame', frame)
      const output = new Float32Array(128)
      expect(processor.process([], [[output]])).toBe(true)
      rendered.push(...output)
    }
    expect(rendered.slice(0, startDelay).every(value => value === 0)).toBe(true)
    expect(rendered.slice(startDelay)).toEqual(expected.slice(0, rendered.length - startDelay))
    expect(processor.port.replies.filter(message => message.type === 'played')).toHaveLength(3)
    expect(processor.port.replies.find(message => message.type === 'played')?.renderFrame).toBe(startDelay + 960)
  })
  it('renders a delivered backlog immediately when there are fourteen queued frames', () => {
    const processor = make(), encoder = new OpusCodec(module)
    command(processor, { type: 'start', burstId: 'backlog' })
    for (let i = 0; i < 13; i++) command(processor, { type: 'frame', packet: encoder.encode(tone),
      cursor: { burstIndex: 0, nextSequence: i + 1 } })
    const waiting = new Float32Array(128)
    expect(processor.process([], [[waiting]])).toBe(true)
    expect(waiting.every(value => value === 0)).toBe(true)

    vi.stubGlobal('currentFrame', 128)
    command(processor, { type: 'frame', packet: encoder.encode(tone),
      cursor: { burstIndex: 0, nextSequence: 14 } })
    expect(processor.process([], [[new Float32Array(960)]])).toBe(true)
    expect(processor.port.replies.filter(reply => reply.type === 'played')).toEqual([
      expect.objectContaining({ renderFrame: 1088, cursor: { burstIndex: 0, nextSequence: 1 } }),
    ])
  })
  it('renders a paced 142-frame response continuously with accumulated arrival jitter', () => {
    const processor = make(), encoder = new OpusCodec(module)
    command(processor, { type: 'start', burstId: 'paced' })
    let next = 0, ended = false
    // Three-frame groups every65ms accumulate235ms lead over142 real20ms frames.
    for (let clock = 0; clock < 48000 * 4; clock += 128) {
      vi.stubGlobal('currentFrame', clock)
      while (next < 142 && Math.floor(next / 3) * 65 * 48 <= clock) {
        command(processor, { type: 'frame', packet: encoder.encode(tone),
          cursor: { burstIndex: 0, nextSequence: ++next } })
      }
      if (next === 142 && !ended) {
        command(processor, { type: 'end', cursor: { burstIndex: 1, nextSequence: 0 } })
        ended = true
      }
      expect(processor.process([], [[new Float32Array(128)]])).toBe(true)
    }
    expect(processor.port.replies.filter(reply => reply.type === 'quality' && reply.blocked)).toEqual([])
    const frames = processor.port.replies.filter(reply => reply.type === 'played' && reply.frame)
    expect(frames).toHaveLength(142)
    expect(frames.map(frame => frame.renderFrame)).toEqual(Array.from({ length: 142 }, (_, i) => startDelay + (i + 1) * 960))
    expect(processor.port.replies.filter(reply => reply.type === 'played' && !reply.frame)).toHaveLength(1)
  })
  it('renders one frame of static for each long confirmed gap without moving the following frame', () => {
    const processor = make()
    const encoder = new OpusCodec(module)
    const plan = [true, false, false, false, false, false, true, false, false, false, false, true]
    const packets = plan.map(present => present ? encoder.encode(tone) : null)
    command(processor, { type: 'start', burstId: 'gap-test' })
    for (const [index, packet] of packets.entries()) {
      command(processor, { type: 'frame', packet,
        cursor: { burstIndex: 0, nextSequence: index + 1 } })
    }
    command(processor, { type: 'end', cursor: { burstIndex: 1, nextSequence: 0 } })
    const output = new Float32Array(startDelay + plan.length * 960 + 1)
    expect(processor.process([], [[output]])).toBe(true)
    const rendered = (index: number) => output.slice(startDelay + index * 960, startDelay + (index + 1) * 960)
    const decoder = new OpusCodec(module)
    decoder.decode(packets[0]!)
    for (let loss = 1; loss <= 3; loss++) expect(rendered(loss)).toEqual(decoder.decode(null))
    expect(rendered(4).some(value => value !== 0)).toBe(true)
    expect(rendered(5).every(value => value === 0)).toBe(true)
    expect(rendered(10)).toEqual(rendered(4))
    expect(processor.port.replies.filter(reply => reply.type === 'played' && reply.frame).map(reply => reply.renderFrame))
      .toEqual(plan.map((_, index) => startDelay + (index + 1) * 960))
    expect(processor.port.replies.at(-2)).toMatchObject({ type: 'played', frame: false, renderFrame: startDelay + plan.length * 960 })
  })
  it('resumes an empty queue without another startup delay and waits again for the next burst', () => {
    const processor = make(), encoder = new OpusCodec(module)
    let clock = 0
    const renderUntil = (end: number) => {
      while (clock < end) {
        vi.stubGlobal('currentFrame', clock)
        processor.process([], [[new Float32Array(128)]])
        clock += 128
      }
    }
    command(processor, { type: 'start', burstId: 'first' })
    command(processor, { type: 'frame', packet: encoder.encode(tone), cursor: { burstIndex: 0, nextSequence: 1 } })
    renderUntil(startDelay + 1920)
    expect(processor.port.replies.some(message => message.type === 'quality' && message.blocked)).toBe(true)
    const resumedAt = clock
    command(processor, { type: 'frame', packet: encoder.encode(tone), cursor: { burstIndex: 0, nextSequence: 2 } })
    command(processor, { type: 'end', cursor: { burstIndex: 1, nextSequence: 0 } })
    command(processor, { type: 'start', burstId: 'second' })
    command(processor, { type: 'frame', packet: encoder.encode(tone), cursor: { burstIndex: 1, nextSequence: 1 } })
    command(processor, { type: 'end', cursor: { burstIndex: 2, nextSequence: 0 } })
    renderUntil(resumedAt + 1920 + startDelay + 128)
    const played = processor.port.replies.filter(message => message.type === 'played')
    expect(played.map(message => message.renderFrame)).toEqual([
      startDelay + 960, resumedAt + 960, resumedAt + 960,
      resumedAt + 1920 + startDelay, resumedAt + 1920 + startDelay,
    ])
  })
  it('renders the queued tail before one complete equal-ID burst from the next session', () => {
    const processor = make()
    const old = { incarnation: 'old', burstId: 'shared', burstIndex: 0 }
    const next = { ...old, incarnation: 'new' }
    const oldEncoder = new OpusCodec(module), newEncoder = new OpusCodec(module)
    const oldPackets = [oldEncoder.encode(tone), oldEncoder.encode(tone.map(x => x * 0.6))]
    const newPackets = [newEncoder.encode(tone.map(x => -x)), newEncoder.encode(tone.map(x => x * 0.3))]
    const enqueue = (burst: typeof old, packets: Uint8Array[]) => {
      const cursors = packets.map((_, i) => ({ ...burst, nextSequence: i + 1 }))
      const end = { ...burst, burstIndex: 1, nextSequence: 0 }
      command(processor, { type: 'start', burstId: `${burst.incarnation}:${burst.burstId}` })
      packets.forEach((packet, i) => command(processor, { type: 'frame', packet, cursor: cursors[i]! }))
      command(processor, { type: 'end', cursor: end })
      return [...cursors, end]
    }
    const frameSamples = 960
    const nextStart = startDelay + oldPackets.length * frameSamples + startDelay
    const output = new Float32Array(nextStart + newPackets.length * frameSamples + frameSamples)
    const cut = startDelay + frameSamples / 2
    const oldCursors = enqueue(old, oldPackets)
    expect(processor.process([], [[output.subarray(0, cut)]])).toBe(true)
    vi.stubGlobal('currentFrame', cut)
    const newCursors = enqueue(next, newPackets)
    expect(processor.process([], [[output.subarray(cut)]])).toBe(true)

    const oldDecoder = new OpusCodec(module), newDecoder = new OpusCodec(module)
    const expected = new Float32Array(output.length)
    oldPackets.forEach((packet, i) => expected.set(oldDecoder.decode(packet), startDelay + i * frameSamples))
    newPackets.forEach((packet, i) => expected.set(newDecoder.decode(packet), nextStart + i * frameSamples))
    expect(output).toEqual(expected)
    expect(processor.port.replies.filter(message => message.type === 'played').map(message => message.cursor))
      .toEqual([...oldCursors, ...newCursors])
  })
  it('captures only when started and flushes one padded final frame on release', () => {
    const processor = make()
    const input = Float32Array.from({ length: 128 }, (_, i) => 0.4 * Math.sin(i / 10))
    const render = () => processor.process([[input]], [[new Float32Array(128)]])
    for (let i = 0; i < 20; i++) render()
    expect(processor.port.replies.filter(message => message.type === 'captured')).toHaveLength(0)
    command(processor, { type: 'capture', requestId: 'request' })
    for (let i = 0; i < 10; i++) render()
    command(processor, { type: 'stop', requestId: 'request' })
    const packets = processor.port.replies.filter(message => message.type === 'captured')
    expect(packets).toHaveLength(2)
    const encoder = new OpusCodec(module), decoder = new OpusCodec(module)
    for (const packet of packets) {
      expect(packet.samples).toHaveLength(320)
      expect(decoder.decode(encoder.encode(packet.samples))).toHaveLength(960)
    }
    expect(processor.port.replies.at(-1)).toMatchObject({ type: 'stopped', requestId: 'request', captureFrames: 2 })
    for (let i = 0; i < 20; i++) render()
    expect(processor.port.replies.filter(message => message.type === 'captured')).toHaveLength(2)
    command(processor, { type: 'stop', requestId: 'never-started' })
    expect(processor.port.replies.at(-1)).toMatchObject({ type: 'stopped', requestId: 'never-started', captureFrames: 0 })
  })
  it('reports the refused worklet transfer and drains earlier custody on overflow', () => {
    const processor = make(), encoder = new OpusCodec(module)
    command(processor, { type: 'limit', frames: 2 })
    command(processor, { type: 'start', burstId: 'first' })
    for (let i = 0; i < 3; i++) command(processor, { type: 'frame', packet: encoder.encode(tone), cursor: { burstIndex: 0, nextSequence: i + 1 } })
    expect(processor.port.replies.at(-1)).toMatchObject({ type: 'lost', cursor: { burstIndex: 0, nextSequence: 3 }, cause: 'transfer_capacity' })
    for (let clock = 0; clock < startDelay + 2048; clock += 128) { vi.stubGlobal('currentFrame', clock); expect(processor.process([], [[new Float32Array(128)]])).toBe(true) }
    expect(processor.port.replies.filter(m => m.type === 'played').map(m => m.cursor.nextSequence)).toEqual([1, 2])
  })
  it('reports decode loss after transfer without advancing the consumption cursor', () => {
    const processor = make()
    command(processor, { type: 'start', burstId: 'invalid' })
    command(processor, { type: 'frame', packet: new Uint8Array(0), cursor: { burstIndex: 0, nextSequence: 1 } })
    expect(processor.port.replies.some(message => message.type === 'transferred')).toBe(true)
    for (let clock = 0; clock < startDelay + 1024; clock += 128) { vi.stubGlobal('currentFrame', clock); expect(processor.process([], [[new Float32Array(128)]])).toBe(true) }
    expect(processor.port.replies.some(message => message.type === 'lost' && message.cause === 'decode_failure')).toBe(true)
    expect(processor.port.replies.some(message => message.type === 'played')).toBe(false)
  })
  it('capture transfer pressure cannot clear accepted playback or free duplicate credits', () => {
    const processor = make(), encoder = new OpusCodec(module)
    command(processor, { type: 'start', burstId: 'held' })
    command(processor, { type: 'frame', packet: encoder.encode(tone), cursor: { burstIndex: 0, nextSequence: 1 } })
    command(processor, { type: 'capture', requestId: 'pressure' })
    let clock = 0
    const renderUntil = (end: number) => {
      while (clock < end) {
        vi.stubGlobal('currentFrame', clock)
        expect(processor.process([[new Float32Array(128)]], [[new Float32Array(128)]])).toBe(true)
        clock += 128
      }
    }
    renderUntil(3 * 960 + 128)
    expect(processor.port.replies.filter(m => m.type === 'captured')).toHaveLength(3)
    command(processor, { type: 'capture_ack', requestId: 'pressure', sequence: 0 })
    command(processor, { type: 'capture_ack', requestId: 'pressure', sequence: 0 })
    command(processor, { type: 'capture_ack', requestId: 'other', sequence: 1 })
    renderUntil(clock + 2 * 960)
    expect(processor.port.replies.filter(m => m.type === 'captured')).toHaveLength(4)
    expect(processor.port.replies).toEqual(expect.arrayContaining([
      expect.objectContaining({ type: 'capture_failed', requestId: 'pressure', reason: 'capacity' }),
    ]))
    expect(processor.port.replies.some(m => m.type === 'played')).toBe(false)
    renderUntil(startDelay + 1024)
    expect(processor.port.replies.filter(m => m.type === 'played')).toHaveLength(1)
    expect(processor.port.replies.some(m => m.type === 'lost')).toBe(false)
  })
})
