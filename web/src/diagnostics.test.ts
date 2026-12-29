import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import fixture from '../fixtures/diagnostics-v2.json'
import type { TraceEvent, TraceValues } from './debugTrace'
import { Diagnostics, DIAGNOSTIC_BATCH_BYTES, DIAGNOSTIC_BUFFER_BYTES } from './diagnostics'

const largeTraceValues = {
  action: 'receive', kind: 'quality',
  renderFrame: Number.MAX_SAFE_INTEGER, ordinal: Number.MAX_SAFE_INTEGER,
  generation: Number.MAX_SAFE_INTEGER, ready: Number.MAX_SAFE_INTEGER,
  offset: Number.MAX_SAFE_INTEGER, timestamp: Number.MAX_SAFE_INTEGER,
  stream: Number.MAX_SAFE_INTEGER, epoch: Number.MAX_SAFE_INTEGER,
  queued: Number.MAX_SAFE_INTEGER, used: Number.MAX_SAFE_INTEGER,
  limit: Number.MAX_SAFE_INTEGER, decoded: Number.MAX_SAFE_INTEGER,
  count: Number.MAX_SAFE_INTEGER, first: Number.MAX_SAFE_INTEGER,
} as const

function recordTraceEntries(diagnostics: Diagnostics, count: number) {
  const sessionId = diagnostics.sessionId!
  for (let ordinal = 1; ordinal <= count; ordinal++) {
    diagnostics.recordTrace(sessionId, { schema: 1, event: 'audio', at: 1, ordinal, values: largeTraceValues }, 0)
  }
}

const overflowEntries = Math.ceil(DIAGNOSTIC_BUFFER_BYTES / 384) + 1

describe('opt-in diagnostics', () => {
  beforeEach(() => { vi.useFakeTimers(); vi.setSystemTime(1700000000000) })
  afterEach(() => { vi.useRealTimers() })

  function setup(request = vi.fn<typeof fetch>()) {
    let now = 0
    const d = new Diagnostics('https://example.test/diagnostics', '1.2.3', () => {}, () => now, request)
    return { d, request, advance: async (ms: number) => { now += ms; await vi.advanceTimersByTimeAsync(ms) },
      setTime: (ms: number) => { now = ms } }
  }

  it('does not collect while off, rejects private values, and clears on disable', () => {
    const { d } = setup()
    d.record('user_action', { action: 'connect' })
    expect(d.bytes).toBe(0)
    d.setEnabled(true)
    d.record('error', { reason: 'SECRET' })
    d.record('error', { message: 'SECRET' })
    expect(JSON.stringify(d.snapshot())).not.toContain('SECRET')
    expect(d.snapshot()).toEqual(d.snapshot())
    d.setEnabled(false)
    expect(d.pending).toBe(false)
    expect(d.bytes).toBe(0)
  })

  it('matches the shared fixture and bounds both the queue and pinned packet', async () => {
    const request = vi.fn<typeof fetch>(() => new Promise(() => {}))
    const { d, setTime, advance } = setup(request)
    d.setEnabled(true)
    for (const event of fixture.events.slice(1)) {
      setTime(event.offsetMs)
      d.record(event.event, event.values as Record<string, string | number | boolean>)
    }
    await advance(3000)
    const body = request.mock.calls[0]![1]!.body as string
    expect(JSON.parse(body).events).toEqual(fixture.events)
    expect(new TextEncoder().encode(body).length).toBeLessThanOrEqual(DIAGNOSTIC_BATCH_BYTES)
    recordTraceEntries(d, overflowEntries)
    expect(d.bytes).toBeLessThanOrEqual(DIAGNOSTIC_BUFFER_BYTES)
    expect(d.snapshot().droppedEvents).toBeGreaterThan(0)
    expect(d.snapshot().inFlight).toEqual(JSON.parse(body))
    d.setEnabled(false)
  })

  it('waits for voice idle, cancels HTTP for voice, and retries the identical packet', async () => {
    const request = vi.fn<typeof fetch>((_url, options) => new Promise((_resolve, reject) => {
      options!.signal!.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')))
    }))
    const { d, advance } = setup(request)
    d.setEnabled(true)
    await advance(2999)
    expect(request).not.toHaveBeenCalled()
    await advance(1)
    const body = request.mock.calls[0]![1]!.body
    d.voiceBusy(true)
    await advance(5000)
    expect(request).toHaveBeenCalledTimes(1)
    d.voiceBusy(false)
    await advance(2999)
    expect(request).toHaveBeenCalledTimes(1)
    await advance(1)
    expect(request.mock.calls[1]![1]!.body).toBe(body)
    d.setEnabled(false)
  })

  it('honors Retry-After and drains on acknowledgement', async () => {
    const request = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(new Response('{}', { status: 429, headers: { 'Retry-After': '5' } }))
      .mockImplementationOnce(async (_url, options) => new Response(JSON.stringify({ report_id: JSON.parse(options!.body as string).batchId })))
    const { d, advance } = setup(request)
    d.setEnabled(true)
    await advance(3000)
    await advance(4999)
    expect(request).toHaveBeenCalledTimes(1)
    await advance(1)
    expect(request).toHaveBeenCalledTimes(2)
    expect(d.pending).toBe(false)
    expect(request.mock.calls[0]![1]!.body).toBe(request.mock.calls[1]![1]!.body)
  })

  it('preserves recovery through overflow after 429 and selects it for the first new packet', async () => {
    const request = vi.fn<typeof fetch>(async (_url, options) => {
      const batch = JSON.parse(options!.body as string)
      return new Response(JSON.stringify({ report_id: batch.batchId }))
    }).mockResolvedValueOnce(new Response('{}', { status: 429, headers: { 'Retry-After': '60' } }))
    const { d, advance } = setup(request)
    d.setEnabled(true)
    await advance(3000)
    const original = request.mock.calls[0]![1]!.body
    recordTraceEntries(d, overflowEntries)
    const dropped = d.snapshot().droppedEvents
    expect(dropped).toBeGreaterThan(0)
    const recovery = [
      { action: 'retry', reason: 'pong_timeout', operation: 31, pingSent: 987, waitMs: 2001, generation: 1 },
      { action: 'select', kind: 'resume', generation: 2 },
      { action: 'complete', kind: 'resume', generation: 2 },
    ] as const
    recovery.forEach((values, index) => d.recordTrace(d.sessionId!, {
      schema: 1, ordinal: 100000 + index, at: 3000,
      event: index === 1 ? 'send' : 'transport', values,
    }, 0))
    recordTraceEntries(d, overflowEntries)
    expect(d.bytes).toBeLessThanOrEqual(DIAGNOSTIC_BUFFER_BYTES)
    expect(d.snapshot().droppedEvents).toBeGreaterThan(dropped)
    await advance(59999)
    expect(request).toHaveBeenCalledTimes(1)
    await advance(1)
    expect(request.mock.calls[1]![1]!.body).toBe(original)
    await advance(1)
    const firstNewBody = request.mock.calls[2]![1]!.body as string
    const events = JSON.parse(firstNewBody).events as { seq: number; offsetMs: number; trace: { ordinal: number; values: unknown } }[]
    expect(new TextEncoder().encode(firstNewBody).length).toBeLessThanOrEqual(DIAGNOSTIC_BATCH_BYTES)
    expect(events.filter(event => event.trace.ordinal >= 100000).map(event => event.trace.values)).toEqual(recovery)
    expect(events.some(event => event.trace.ordinal < 100000)).toBe(true)
    expect(events.every((event, i) => i === 0 || (event.seq > events[i - 1]!.seq && event.offsetMs >= events[i - 1]!.offsetMs))).toBe(true)
    d.setEnabled(false)
  })

  it('omits routine trace records before numbering and preserves exceptions', () => {
    const { d } = setup()
    d.setEnabled(true)
    const record = (event: TraceEvent, values: TraceValues) =>
      d.recordTrace(d.sessionId!, { schema: 1, ordinal: 1, at: 1, event, values }, 0)
    record('audio', { action: 'receive', kind: 'played' })
    record('custody', { action: 'store' })
    record('producer', { action: 'enqueue' })
    record('group', { action: 'select' })
    record('send', { action: 'select', kind: 'ping' })
    record('transport', { action: 'receive', kind: 'pong' })
    record('transport', { action: 'receive', kind: 'channel_state' })
    record('transport', { action: 'receive', kind: 'uplink_ack' })
    record('ack', { action: 'receive' })
    record('clock', { action: 'receive', rtt: 10 })
    record('custody', { action: 'lose' })
    record('clock', { action: 'refuse', kind: 'pong' })
    record('audio', { action: 'receive', kind: 'capture_failed' })
    const snapshot = d.snapshot()
    expect(snapshot.droppedEvents).toBe(0)
    expect(snapshot.events).toEqual([
      expect.objectContaining({ seq: 0, event: 'session_started' }),
      ...['lose', 'refuse', 'receive'].map((action, index) => expect.objectContaining({
        seq: index + 1, trace: expect.objectContaining({ values: expect.objectContaining({ action }) }),
      })),
    ])
  })

  it('keeps a clock failure in sequence when the browser elapsed clock goes backward', () => {
    const { d, setTime } = setup()
    d.setEnabled(true)
    setTime(800)
    d.record('state_changed', { state: 'connected' })
    setTime(790)
    d.recordTrace(d.sessionId!, { schema: 1, ordinal: 1, event: 'clock', at: 790,
      values: { action: 'invalid', kind: 'clock_backward' } }, 0)
    expect(d.snapshot().events).toEqual([
      expect.objectContaining({ seq: 0, offsetMs: 0 }),
      expect.objectContaining({ seq: 1, offsetMs: 800 }),
      expect.objectContaining({ seq: 2, offsetMs: 800, trace: expect.objectContaining({ at: 790 }) }),
    ])
    d.setEnabled(false)
  })

  it('retains and sends an ECHO-sized trace backlog without event loss', async () => {
    const request = vi.fn<typeof fetch>(async (_url, options) => {
      const batch = JSON.parse(options!.body as string)
      return new Response(JSON.stringify({ report_id: batch.batchId }))
    })
    const { d, advance } = setup(request)
    d.setEnabled(true)
    d.voiceBusy(true)
    const traceCount = 6_300
    recordTraceEntries(d, traceCount)
    expect(d.bytes).toBeGreaterThan(3 * 1024 * 1024)
    await advance(5000)
    expect(request).not.toHaveBeenCalled()
    d.voiceBusy(false)
    await advance(2999)
    expect(request).not.toHaveBeenCalled()
    await advance(1)
    await vi.runAllTimersAsync()
    const batches = request.mock.calls.map(([, options]) => {
      const body = options!.body as string
      expect(new TextEncoder().encode(body).length).toBeLessThanOrEqual(DIAGNOSTIC_BATCH_BYTES)
      return JSON.parse(body) as { droppedEvents: number; events: { seq: number }[] }
    })
    expect(batches.every(batch => batch.droppedEvents === 0)).toBe(true)
    expect(batches.flatMap(batch => batch.events.map(event => event.seq)))
      .toEqual(Array.from({ length: traceCount + 1 }, (_, seq) => seq))
    expect(d.pending).toBe(false)
    d.setEnabled(false)
  })

  it('suspends permanent errors and fences a late success after off/on', async () => {
    let finish: ((response: Response) => void) | undefined
    const request = vi.fn<typeof fetch>(() => new Promise(resolve => { finish = resolve }))
    const { d, advance } = setup(request)
    d.setEnabled(true)
    await advance(3000)
    const old = JSON.parse(request.mock.calls[0]![1]!.body as string)
    d.setEnabled(false); d.setEnabled(true)
    finish!(new Response(JSON.stringify({ report_id: old.batchId })))
    await advance(0)
    expect(d.pending).toBe(true)
    expect(d.snapshot().sessionId).not.toBe(old.sessionId)
    request.mockResolvedValue(new Response('{}', { status: 422 }))
    await advance(3000)
    await advance(120000)
    expect(request).toHaveBeenCalledTimes(2)
    expect(d.pending).toBe(true)
  })

  it('reserves a canceled HTTP body while the new session fills its queue', async () => {
    let finish: ((response: Response) => void) | undefined
    const request = vi.fn<typeof fetch>(() => new Promise(resolve => { finish = resolve }))
    const { d, advance } = setup(request)
    d.setEnabled(true)
    for (let count = 0; count < 200; count++) d.record('state_changed', { count })
    await advance(3000)
    const body = request.mock.calls[0]![1]!.body as string
    d.setEnabled(false); d.setEnabled(true)
    recordTraceEntries(d, overflowEntries)
    const snapshot = d.snapshot()
    expect(snapshot.droppedEvents).toBeGreaterThan(0)
    const encoder = new TextEncoder()
    const queued = snapshot.events.reduce<number>((sum, event) => sum + encoder.encode(JSON.stringify(event)).length, 0)
    const retained = queued + new TextEncoder().encode(body).length
    expect(retained).toBeLessThanOrEqual(DIAGNOSTIC_BUFFER_BYTES)
    expect(d.bytes).toBe(retained)
    expect(snapshot.inFlight).toBeNull()
    finish!(new Response(JSON.stringify({ report_id: JSON.parse(body).batchId })))
    await advance(0)
    expect(d.bytes).toBe(queued)
    expect(d.pending).toBe(true)
    d.setEnabled(false)
  })

  it.each(['not-json', '', '{"report_id":'])('suspends a malformed successful receipt: %s', async body => {
    const request = vi.fn<typeof fetch>(async () => new Response(body, { status: 200 }))
    const { d, advance } = setup(request)
    d.setEnabled(true)
    await advance(3000)
    await advance(120000)
    expect(request).toHaveBeenCalledTimes(1)
    expect(d.pending).toBe(true)
    d.setEnabled(false); d.setEnabled(true)
    await advance(3000)
    expect(request).toHaveBeenCalledTimes(2)
    d.setEnabled(false)
  })

  it('retries a network failure while reading a successful response', async () => {
    const response = new Response('{}')
    response.json = async () => { throw new TypeError('network interrupted') }
    const request = vi.fn<typeof fetch>().mockResolvedValue(response)
    const { d, advance } = setup(request)
    d.setEnabled(true)
    await advance(3000)
    await advance(2000)
    expect(request).toHaveBeenCalledTimes(2)
    d.setEnabled(false)
  })
})
