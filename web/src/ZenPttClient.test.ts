// Controlled transport and audio callbacks; all peer fields are independent literal values.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ZenPttClient, websocketUrl } from './ZenPttClient'
import type { AudioEvents, ClientAudio } from './audio/messages'
import { decodeMedia, UPLINK } from './protocol'
import { DebugTrace } from './debugTrace'
const burst = '00112233-4455-6677-8899-aabbccddeeff'
const incarnation = '10213243-5465-7687-98a9-bacbdcedfe0f'
const policy = { audio_lifetime_ms: 5000, group_frames: 3, initial_lease_ms: 3000, active_lease_ms: 3000, max_burst_ms: 60000, resume_window_ms: 3000 }
const snapshot = { type: 'snapshot', channel: 'ROOM1', member_id: '11111111-2222-3333-4444-555555555555', resume_token: 'opaque-token', generation: 1,
  channel_incarnation_id: incarnation, revision: 0, participant_count: 1, eligible_from_index: 0, next_burst_index: 0, audio_policy: policy, last_request_seq: 0, floor: null }
class Socket extends EventTarget {
  readyState = 0; bufferedAmount = 0; binaryType = 'blob'; protocol = 'zenptt.v5'; autoPong = true; closeImmediately = true
  sent: Record<string, unknown>[] = []; binary: ArrayBuffer[] = []; closes: number[] = []
  onopen: (() => void) | null = null; onmessage: ((event: { data: unknown }) => void) | null = null
  onerror: (() => void) | null = null; onclose: ((event: { code: number }) => void) | null = null
  open() { this.readyState = 1; this.onopen?.() }
  receive(value: unknown) { this.onmessage?.({ data: typeof value === 'object' && !(value instanceof ArrayBuffer) ? JSON.stringify(value) : value }) }
  send(value: string | ArrayBuffer) {
    if (typeof value !== 'string') { this.binary.push(value); return }
    const c = JSON.parse(value); this.sent.push(c)
    if (this.autoPong && c.type === 'ping') this.receive({ type: 'pong', id: c.id, client_send_ms: c.client_send_ms,
      server_receive_ms: c.client_send_ms, server_send_ms: c.client_send_ms })
  }
  close(code = 1000) { this.closes.push(code); this.readyState = this.closeImmediately ? 3 : 2; if (this.closeImmediately) this.dispatchEvent(new Event('close')) }
  controls(type: string) { return this.sent.filter(c => c.type === type) }
}
describe('v5 browser coordinator', () => {
  let sockets: Socket[], client: ZenPttClient, audio: ClientAudio, events: AudioEvents
  beforeEach(() => {
    vi.useFakeTimers(); vi.spyOn(console, 'error').mockImplementation(() => {})
    sockets = []
    audio = { prepare: vi.fn().mockResolvedValue(undefined), changeMicrophone: vi.fn(), cue: vi.fn(), startCapture: vi.fn(id => events.captureStarted?.(id)), stopCapture: vi.fn(), limitCapture: vi.fn(), startBurst: vi.fn(), play: vi.fn(), endBurst: vi.fn(), setQueueLimit: vi.fn(), dispose: vi.fn() }
    client = new ZenPttClient('http://localhost/web/', () => { const s = new Socket(); sockets.push(s); return s as unknown as WebSocket }, e => { events = e; return audio })
  })
  afterEach(async () => {
    client.setDiagnosticsEnabled(false)
    const closing = client.disconnect(); await vi.advanceTimersByTimeAsync(1001); await closing
    expect(vi.getTimerCount()).toBe(0); vi.useRealTimers(); vi.restoreAllMocks()
  })
  async function join() { client.connect('room1'); await Promise.resolve(); const s = sockets.at(-1)!; s.open(); s.receive(snapshot); await client.enableAudio(); return s }
  it('joins detailed trace closure to worklet ordinals without changing wire or custody', async () => {
    const s = await join(), before = s.sent.length
    let ordinal = 0
    audio.setDebugTrace = vi.fn(async segment => {
      events.debug?.({ action: segment ? 'open' : 'close', kind: 'control', ordinal: ++ordinal, renderFrame: 0, queued: 0 })
    })
    await client.setDebugTraceEnabled(true)
    events.debug?.({ action: 'receive', kind: 'played', ordinal: ++ordinal, renderFrame: 960, queued: 0 })
    await client.setDebugTraceEnabled(false)
    expect(client.debugTraceStatus()).toMatchObject({ complete: true, closed: true })
    expect(client.debugTraceSnapshot().records.filter(r => r.event === 'audio').map(r => r.values.ordinal)).toEqual([1, 2, 3])
    expect(s.sent.length).toBe(before)
    expect(audio.play).not.toHaveBeenCalled()
  })
  it('rejects a missing worklet ordinal and bounds a stalled trace close', async () => {
    await join()
    audio.setDebugTrace = vi.fn(async segment => { if (!segment) await new Promise(() => {}) })
    await client.setDebugTraceEnabled(true)
    events.debug?.({ ordinal: 2, renderFrame: 960 })
    const closing = client.setDebugTraceEnabled(false)
    await vi.advanceTimersByTimeAsync(500); await closing
    expect(client.debugTraceStatus()).toMatchObject({ complete: false, closed: true, rejected: 3 })
  })
  function request(s: Socket) { expect(client.pttDown()).toBe(true); return String(s.controls('ptt_request').at(-1)!.request_seq) }
  function grant(s: Socket, id: string, values = {}) {
    s.receive({ type: 'ptt_granted', request_seq: Number(id), burst_id: burst, burst_index: 0, granted_at_ms: 0,
      lease_expires_at_ms: 3000, burst_deadline_ms: 60000, clock_offset_ms: 0, clock_error_ms: 1, ...values })
  }
  function terminal(s: Socket, id: string, final: number | null, values = {}) {
    s.receive({ type: 'ptt_ended', request_seq: Number(id), burst_id: burst, burst_index: 0, state: 'sealed', release_reason: 'released', result: 'complete',
      final_next_sequence: final, resolved_next_sequence: final ?? 0, released_at_ms: 100, drain_until_ms: 5100, sealed_at_ms: 100, result_expires_at_ms: 3100, ...values })
  }
  function ack(s: Socket, next: number, lease: number | null = 3000) { s.receive({ type: 'uplink_ack', burst_id: burst, next_sequence: next, lease_expires_at_ms: lease }) }
  function packet(id: string, n = 1) { events.packet(id, new Uint8Array([n])) }
  function media(s: Socket) { s.receive({ type: 'burst_started', burst_id: burst, burst_index: 0 }); s.receive(Uint8Array.from(Buffer.from('050200112233445566778899aabbccddeeff00000000000100010203040506070003aabbcc', 'hex')).buffer) }
  function resumed(s: Socket, owned = true, values = {}) {
    s.open(); const generation = s.controls('resume').at(-1)!.generation
    s.receive({ ...snapshot, generation, last_request_seq: 0, floor: owned ? { burst_id: burst, burst_index: 0, owned: true, granted_at_ms: 0, lease_expires_at_ms: 3000, burst_deadline_ms: 60000 } : null, ...values })
  }
  it.each([5000, 5001])('checks grant arrival at %i ms even before the attempt timer runs', async elapsed => {
    const s = await join(), id = request(s)
    const wall = Date.now()
    const elapsedClock = vi.spyOn(performance, 'now').mockReturnValue(elapsed)
    const wallClock = vi.spyOn(Date, 'now').mockReturnValue(wall + elapsed)
    try { grant(s, id, { granted_at_ms: elapsed, lease_expires_at_ms: elapsed + 3000, burst_deadline_ms: elapsed + 60000 }) }
    finally { elapsedClock.mockRestore(); wallClock.mockRestore() }
    if (elapsed === 5000) expect(audio.startCapture).toHaveBeenCalledExactlyOnceWith(id)
    else {
      expect(audio.startCapture).not.toHaveBeenCalled()
      expect(s.controls('ptt_cancel')).toHaveLength(1)
      expect(client.pttDown()).toBe(false)
    }
  })
  it('rejects PTT locally when the current floor belongs to another participant', async () => {
    const s = await join()
    s.receive({ type: 'channel_state', revision: 2, participant_count: 2, next_burst_index: 1,
      floor: { burst_id: burst, burst_index: 0, owned: false, granted_at_ms: 0, lease_expires_at_ms: 3000, burst_deadline_ms: 60000 } })
    expect(client.pttDown()).toBe(false)
    expect(s.controls('ptt_request')).toHaveLength(0)
    expect(audio.cue).toHaveBeenCalledExactlyOnceWith('rejected')
  })
  it('waits for the final local consumption cursor even if the worklet is temporarily idle', async () => {
    const s = await join()
    media(s)
    const [frame] = vi.mocked(audio.play).mock.calls
    events.playback(false)
    expect(client.getState().receiving).toBe(true)
    expect(audio.cue).not.toHaveBeenCalled()
    events.played(frame![1])
    s.receive({ type: 'burst_sealed', burst_id: burst, burst_index: 0, final_next_sequence: 1, resolved_next_sequence: 1, result: 'complete' })
    const [end] = vi.mocked(audio.endBurst).mock.calls
    expect(audio.cue).not.toHaveBeenCalled()
    events.played(end![0])
    events.played(end![0])
    expect(client.getState().receiving).toBe(false)
    expect(audio.cue).toHaveBeenCalledExactlyOnceWith('free')
  })
  it('plays sender release only after the matching successful terminal result', async () => {
    const s = await join(), id = request(s)
    grant(s, id)
    client.pttUp(); events.captureEnded(id)
    expect(audio.cue).not.toHaveBeenCalled()
    terminal(s, id, 0); terminal(s, id, 0)
    expect(audio.cue).toHaveBeenCalledExactlyOnceWith('free')
  })
  it('keeps debug off/on wire, producer totals, custody and clock reads identical', async () => {
    const results: unknown[] = []
    for (const enabled of [false, true]) {
      let reads = 0
      client = new ZenPttClient('http://localhost/web/', () => {
        const s = new Socket(); sockets.push(s); return s as unknown as WebSocket
      }, e => { events = e; return audio }, () => { reads++; return 0 }, () => 0)
      if (enabled) await client.setDebugTraceEnabled(true)
      const s = await join(), id = request(s)
      grant(s, id); packet(id); packet(id, 2); packet(id, 3)
      client.pttUp(); events.captureEnded(id); ack(s, 3); terminal(s, id, 3)
      media(s)
      events.transferred?.({ incarnation, burstId: burst, burstIndex: 0, nextSequence: 1 })
      events.played({ incarnation, burstId: burst, burstIndex: 0, nextSequence: 1 })
      if (enabled) await client.setDebugTraceEnabled(false)
      results.push({ controls: s.sent, binary: s.binary.map(b => Buffer.from(b).toString('hex')), state: client.getState(), reads })
      const closing = client.disconnect(); await vi.advanceTimersByTimeAsync(1001); await closing
    }
    expect(results[1]).toEqual(results[0])
  })
  it('isolates a trace recorder failure from sending and reports the segment incomplete', async () => {
    const s = await join(); await client.setDebugTraceEnabled(true)
    const failure = vi.spyOn(DebugTrace.prototype, 'record').mockImplementationOnce(() => { throw new Error('sink failure') })
    const id = request(s); grant(s, id); packet(id); packet(id); packet(id)
    failure.mockRestore()
    expect(s.binary).toHaveLength(1)
    await client.setDebugTraceEnabled(false)
    expect(client.debugTraceStatus().complete).toBe(false)
  })
  it('derives a safe same-origin endpoint and normalizes without trimming', () => {
    expect(websocketUrl('https://example.test/web/?server=evil#x')).toBe('wss://example.test/ws')
    expect(() => websocketUrl('http://example.test/web/')).toThrow(); expect(() => websocketUrl('file:///web/')).toThrow()
    expect(() => client.connect(' room')).toThrow()
  })
  it('pings immediately, joins once and waits for the authoritative snapshot', async () => {
    client.connect('ROOM1'); await Promise.resolve(); const s = sockets[0]!; s.open()
    expect(s.sent.map(c => c.type)).toEqual(['ping', 'join']); expect(client.getState().status).toBe('connecting')
    s.receive(snapshot); expect(client.getState().participantCount).toBe(1n)
    s.receive({ type: 'channel_state', revision: 3, participant_count: 2, next_burst_index: 0, floor: null })
    s.receive({ type: 'channel_state', revision: 2, participant_count: 1, next_burst_index: 0, floor: null })
    expect(client.getState().participantCount).toBe(2n)
  })
  it('ignores a mismatched pong and keeps PTT clock-gated after admission is requested', async () => {
    await client.setDebugTraceEnabled(true)
    client.connect('ROOM1'); await Promise.resolve(); const s = sockets[0]!; s.autoPong = false; s.open()
    s.receive({ type: 'pong', id: 9, client_send_ms: 0, server_receive_ms: 0, server_send_ms: 0 })
    expect(s.controls('join')).toHaveLength(1); expect(client.pttDown()).toBe(false)
    await vi.advanceTimersByTimeAsync(1000); expect(sockets).toHaveLength(1)
    expect(client.debugTraceSnapshot().records.some(row => row.event === 'clock' && row.values.action === 'refuse')).toBe(false)
    await vi.advanceTimersByTimeAsync(1); expect(sockets).toHaveLength(2)
    const next = sockets[1]!; next.autoPong = false; next.open()
    const sent = next.controls('ping')[0]!.client_send_ms
    next.receive({ type: 'pong', id: 0, client_send_ms: sent, server_receive_ms: 2, server_send_ms: 1 })
    expect(client.debugTraceSnapshot().records.filter(row => row.event === 'clock' && row.values.action === 'refuse')).toHaveLength(1)
  })
  it('listens after snapshot without a pong while keeping new PTT clock-gated', async () => {
    let elapsed = 0, wallOffset = 0, tickCrossings = 0
    client = new ZenPttClient('http://localhost/web/', () => {
      const socket = new Socket(); sockets.push(socket); return socket as unknown as WebSocket
    }, e => { events = e; return audio }, () => elapsed, () => {
      const wall = elapsed + wallOffset
      if (tickCrossings > 0) { tickCrossings--; elapsed++ }
      return wall
    })
    client.connect('ROOM1'); await Promise.resolve()
    const s = sockets[0]!; s.autoPong = false; s.open(); s.receive(snapshot)
    await client.enableAudio()
    expect(s.controls('join')).toHaveLength(1)
    expect(s.controls('listen')).toHaveLength(1)
    expect(client.getState().status).toBe('connected')
    expect(client.pttDown()).toBe(false)
    client.pttUp()
    const channel = { type: 'channel_state', participant_count: 2, next_burst_index: 0, floor: null }
    wallOffset = 2
    s.receive({ ...channel, revision: 1 })
    wallOffset = 0
    s.receive({ ...channel, revision: 2 })
    expect(s.closes).toEqual([])
    expect(client.getState().pttAvailable).toBe(false)
    s.receive({ type: 'pong', id: 0, client_send_ms: 0, server_receive_ms: 0, server_send_ms: 0 })
    expect(client.getState().pttAvailable).toBe(true)
    tickCrossings = 2
    s.receive({ ...channel, revision: 3, participant_count: 3 })
    expect(tickCrossings).toBe(0)
    expect(client.getState().participantCount).toBe(3n)
    expect(s.closes).toEqual([])
    tickCrossings = 2
    expect(client.pttDown()).toBe(false)
    expect(s.controls('ptt_request')).toHaveLength(0)
    expect(s.closes).toEqual([4000])
  })
  it('recovers if the matching late pong reaches the handler before the timeout callback', async () => {
    let elapsed = 0
    client = new ZenPttClient('http://localhost/web/', () => {
      const s = new Socket(); s.autoPong = false; sockets.push(s); return s as unknown as WebSocket
    }, e => { events = e; return audio }, () => elapsed, () => elapsed)
    const first = await join()
    await client.setDebugTraceEnabled(true)
    elapsed = 1001
    first.receive({ type: 'pong', id: 0, client_send_ms: 0, server_receive_ms: 0, server_send_ms: 0 })
    expect(first.closes).toEqual([4000])
    expect(client.getState().status).toBe('reconnecting')
    expect(sockets).toHaveLength(2)
    sockets[1]!.open()
    expect(sockets[1]!.controls('resume')).toHaveLength(1)
    expect(client.debugTraceSnapshot().records).toContainEqual(expect.objectContaining({
      event: 'transport', values: expect.objectContaining({
        reason: 'pong_timeout', kind: 'late_pong', operation: 0, pingSent: 0, waitMs: 1001,
      }),
    }))
  })
  it('keeps PTT waiting after grant until the matching capture starts and ignores a canceled callback', async () => {
    vi.mocked(audio.startCapture).mockImplementation(() => {})
    const s = await join(), id = request(s)
    grant(s, id)
    expect(client.getState().ptt).toBe('requesting')
    events.captureStarted?.('99')
    expect(client.getState().ptt).toBe('requesting')
    events.captureStarted?.(id)
    expect(client.getState().ptt).toBe('transmitting')
    client.pttUp()
    events.captureStarted?.(id)
    expect(client.getState().ptt).toBe('ending')
  })
  it('replays an outstanding request after clock-free resume without dereferencing a missing pong', async () => {
    const first = await join(), id = request(first)
    first.onerror!()
    const second = sockets.at(-1)!; second.autoPong = false; second.open()
    second.receive({ ...snapshot, generation: 2 })
    expect(client.getState().status).toBe('connected')
    expect(second.controls('listen')).toHaveLength(1)
    expect(second.controls('ptt_request').at(-1)).toMatchObject({ request_seq: Number(id), clock_sample: { id: 0, client_receive_ms: 0 } })
    expect(audio.startCapture).not.toHaveBeenCalled()
  })
  it('accepts late delivery beyond H once and keeps custody through exact replay', async () => {
    const s = await join()
    await vi.advanceTimersByTimeAsync(5001)
    s.receive({ type: 'burst_started', burst_id: burst, burst_index: 0 })
    const late = Uint8Array.from(Buffer.from('050200112233445566778899aabbccddeeff00000000000100000000000000000003aabbcc', 'hex')).buffer
    s.receive(late); s.receive(late.slice(0))
    expect(audio.play).toHaveBeenCalledOnce()
    expect(client.getState().receiveFailure).toBeUndefined()
    events.transferred?.({ incarnation, burstId: burst, burstIndex: 0, nextSequence: 1 })
    expect(audio.dispose).not.toHaveBeenCalled()
    events.played({ incarnation, burstId: burst, burstIndex: 0, nextSequence: 1 })
    expect(client.getState().status).toBe('connected')
  })
  it('rechecks expiry after synchronous pressure callbacks before public media send', async () => {
    let elapsed = 0
    client = new ZenPttClient('http://localhost/web/', () => {
      const s = new Socket(); sockets.push(s); return s as unknown as WebSocket
    }, e => { events = e; return audio }, () => elapsed, () => elapsed)
    const s = await join(), id = request(s); grant(s, id)
    packet(id); packet(id, 2)
    let reads = 0
    Object.defineProperty(s, 'bufferedAmount', { get: () => { if (++reads === 2) elapsed = 5001; return 0 } })
    packet(id, 3)
    expect(s.binary).toHaveLength(0)
    expect(s.controls('uplink_skip').at(-1)).toMatchObject({ next_sequence: 3 })
  })
  it('unrelated traffic cannot satisfy the heartbeat and recovery does not wait for close', async () => {
    const s = await join(); s.autoPong = false; s.closeImmediately = false
    await client.setDebugTraceEnabled(true)
    await vi.advanceTimersByTimeAsync(500)
    s.receive({ type: 'channel_state', revision: 1, participant_count: 1, next_burst_index: 0, floor: null })
    await vi.advanceTimersByTimeAsync(1000); expect(sockets).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1); expect(sockets).toHaveLength(2); expect(s.closes).toEqual([4000])
    expect(client.debugTraceSnapshot().records).toContainEqual(expect.objectContaining({
      event: 'transport', values: expect.objectContaining({
        reason: 'pong_timeout', operation: 1, pingSent: 500, waitMs: 1001,
      }),
    }))
  })
  it('reserves generations for a lost snapshot and fences stale callbacks', async () => {
    const s = await join(), stale = s.onmessage!
    const notJoined = { type: 'error', code: 'not_joined', message: 'Join a channel first' }
    s.receive(notJoined); const second = sockets[1]!; second.open()
    expect(second.controls('resume')[0]!.generation).toBe(2)
    second.receive(notJoined); await vi.advanceTimersByTimeAsync(250); const third = sockets[2]!; third.open()
    expect(third.controls('resume')[0]!.generation).toBe(3)
    stale({ data: JSON.stringify({ ...snapshot, participant_count: 99 }) }); expect(client.getState().participantCount).not.toBe(99n)
    third.receive({ ...snapshot, generation: 3 })
    third.receive({ type: 'resume_rejected', reason: 'expired' })
    const fourth = sockets[3]!; fourth.open()
    expect(fourth.controls('resume')[0]!.generation).toBe(4)
    fourth.readyState = WebSocket.CLOSED
    fourth.onerror!()
    fourth.onclose!({ code: 1008 })
    expect(client.getState().status).toBe('error')
    await vi.advanceTimersByTimeAsync(5000)
    expect(sockets).toHaveLength(4)
  })
  it('requires a fresh transport after rejected resume and preserves accepted audio', async () => {
    client.connect('ROOM1'); await Promise.resolve(); const s = sockets[0]!; s.open()
    s.receive({ ...snapshot, audio_policy: { ...policy, resume_window_ms: 6000 } })
    await client.enableAudio()
    await client.setDebugTraceEnabled(true); media(s); s.onerror!(); const second = sockets[1]!; second.open()
    await vi.advanceTimersByTimeAsync(999)
    expect(second.controls('ping')).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(1)
    expect(second.controls('ping')).toHaveLength(2)
    second.receive({ type: 'resume_rejected', reason: 'expired' }); expect(second.controls('join')).toHaveLength(0)
    await vi.advanceTimersByTimeAsync(250); const third = sockets[2]!; third.open()
    await vi.advanceTimersByTimeAsync(500)
    expect(third.controls('ping')).toHaveLength(2)
    const freshIncarnation = '20213243-5465-7687-98a9-bacbdcedfe0f'
    third.receive({ ...snapshot, channel_incarnation_id: freshIncarnation })
    media(third)
    expect(client.getState().status).toBe('connected'); expect(audio.dispose).not.toHaveBeenCalled()
    const stored = client.debugTraceSnapshot().records.filter(row => row.event === 'custody' && row.values.action === 'store')
    expect(stored).toHaveLength(2)
    expect(stored.map(row => row.values.burst)).toEqual([0, 0])
    expect(stored[0]!.values.epoch).not.toBe(stored[1]!.values.epoch)
    events.played({ incarnation, burstId: burst, burstIndex: 0, nextSequence: 1 })
    events.played({ incarnation: freshIncarnation, burstId: burst, burstIndex: 0, nextSequence: 1 })
    const consumed = client.debugTraceSnapshot().records.filter(row => row.event === 'custody' && row.values.action === 'consume')
    expect(consumed.map(row => [row.values.epoch, row.values.stream])).toEqual(stored.map(row => [row.values.epoch, row.values.stream]))
    await client.setDebugTraceEnabled(false)
    expect(client.debugTraceStatus().complete).toBe(true)
    for (const raw of [incarnation, freshIncarnation, burst]) expect(JSON.stringify(client.debugTraceSnapshot())).not.toContain(raw)

  })
  it('rejects changed resume policy, token and duplicate snapshots', async () => {
    const s = await join(); s.onerror!(); const second = sockets[1]!
    resumed(second, false, { resume_token: 'changed' }); expect(client.getState().status).toBe('error')
  })
  it('requires audio permission before listen or capture and captures only a matching grant', async () => {
    client.connect('ROOM1'); await Promise.resolve(); const s = sockets[0]!; s.open(); s.receive(snapshot)
    expect(client.pttDown()).toBe(false); client.pttUp(); expect(s.controls('listen')).toHaveLength(0)
    await client.enableAudio(); const id = request(s); expect(audio.startCapture).not.toHaveBeenCalled()
    grant(s, '99'); expect(audio.startCapture).not.toHaveBeenCalled(); grant(s, id); expect(audio.startCapture).toHaveBeenCalledWith(id)
  })
  it('groups N fresh frames and waits W from first ready enqueue, then flushes stop tail', async () => {
    const s = await join(), id = request(s); grant(s, id)
    packet(id); await vi.advanceTimersByTimeAsync(39); expect(s.binary).toHaveLength(0)
    await vi.advanceTimersByTimeAsync(1); expect(s.binary).toHaveLength(1)
    packet(id, 2); packet(id, 3); packet(id, 4); expect(s.binary).toHaveLength(2)
    packet(id, 5); client.pttUp(); events.captureEnded(id)
    expect(s.binary).toHaveLength(3); expect(s.controls('burst_end').at(-1)!.final_next_sequence).toBe(5)
    expect(decodeMedia(new Uint8Array(s.binary[0]!), UPLINK).frames[0]!.sourceTimestampMs).toBe(0)
  })
  it('byte-full fresh groups flush without an additional W wait', async () => {
    const s = await join(), id = request(s); grant(s, id)
    // N=3 already fits the baseline; the independent buffer boundary tests larger generic groups.
    for (let i = 0; i < 3; i++) events.packet(id, new Uint8Array(1275))
    expect(s.binary).toHaveLength(1); expect(s.binary[0]!.byteLength).toBe(3879)
  })
  it('replays immutable unacknowledged bytes immediately and never starts capture twice', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id); packet(id, 2); ack(s, 1)
    s.onerror!(); const second = sockets[1]!; resumed(second)
    expect(decodeMedia(new Uint8Array(second.binary[0]!), UPLINK)).toEqual({ burstId: burst, firstSequence: 1, frames: [{ sourceTimestampMs: 0, payload: new Uint8Array([2]) }] })
    expect(audio.startCapture).toHaveBeenCalledOnce()
  })
  it('retries an outstanding skip before media until ACK and keeps produced F', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id); client.pttUp(); events.captureEnded(id)
    await vi.advanceTimersByTimeAsync(5050)
    expect(s.controls('uplink_skip').at(-1)!.next_sequence).toBe(1)
    const before = s.controls('uplink_skip').length; await vi.advanceTimersByTimeAsync(50)
    expect(s.controls('uplink_skip').length).toBeGreaterThan(before); ack(s, 1, null)
    const settled = s.controls('uplink_skip').length; await vi.advanceTimersByTimeAsync(50)
    expect(s.controls('uplink_skip')).toHaveLength(settled); expect(s.controls('burst_end').at(-1)!.final_next_sequence).toBe(1)
  })
  it('invalid_timestamp removes exactly its range without interrupting earlier live recovery', async () => {
    const s = await join(); await client.setDebugTraceEnabled(true)
    const id = request(s); grant(s, id); packet(id); packet(id, 2); packet(id, 3)
    s.receive({ type: 'audio_rejected', burst_id: burst, first_sequence: 1, next_sequence: 2, reason: 'invalid_timestamp' })
    s.onerror!(); const second = sockets[1]!; resumed(second)
    expect(second.controls('uplink_skip')).toHaveLength(0)
    expect(second.binary.map(b => decodeMedia(new Uint8Array(b), UPLINK).firstSequence)).toEqual([0, 2])
    client.pttUp(); events.captureEnded(id); expect(second.controls('burst_end').at(-1)!.final_next_sequence).toBe(3)
    await client.setDebugTraceEnabled(false)
    expect(client.debugTraceStatus().complete).toBe(true)
    expect(client.debugTraceSnapshot().records).toEqual(expect.arrayContaining([expect.objectContaining({
      event: 'ack', values: expect.objectContaining({ action: 'refuse', first: 1, next: 2, reason: 'invalid_timestamp' }),
    })]))
  })
  it('server_busy retains labels and payload for retry without regrant', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id); packet(id); packet(id)
    const first = s.binary[0]!.slice(0)
    s.receive({ type: 'audio_rejected', burst_id: burst, first_sequence: 0, next_sequence: 3, reason: 'server_busy' })
    expect(client.getState().error).toContain('no space')
    await vi.advanceTimersByTimeAsync(50); expect(s.binary[1]).toEqual(first); expect(audio.startCapture).toHaveBeenCalledOnce()
    s.receive({ type: 'audio_rejected', burst_id: burst, first_sequence: 0, next_sequence: 3, reason: 'server_busy' })
    expect(audio.cue).toHaveBeenCalledExactlyOnceWith('rejected')
  })
  it('waits for actual producer completion before accepting an early terminal', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id); terminal(s, id, 2)
    expect(client.getState().ptt).toBe('ending'); packet(id, 2); events.captureEnded(id)
    expect(client.getState().ptt).toBe('idle'); expect(client.getState().error).toBeNull()
    events.captureEnded(id); packet(id, 9); expect(s.controls('ptt_request')).toHaveLength(1)
  })
  it('does not report success for a shorter terminal or interrupted producer', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id); packet(id)
    client.pttUp(); events.captureEnded(id); terminal(s, id, 1)
    expect(client.getState().error).toContain('before all captured audio')
  })
  it('keeps local unconfirmed waiting independent of H and handles a late terminal', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id); client.pttUp(); events.captureEnded(id)
    await vi.advanceTimersByTimeAsync(5001); expect(client.getState().ptt).toBe('ending')
    terminal(s, id, 1); expect(client.getState().ptt).toBe('idle'); expect(client.getState().error).toBeNull()
  })
  it('closes local waiting strictly after H plus R without reviving on a late terminal', async () => {
    const s = await join(), id = request(s); grant(s, id); client.pttUp(); events.captureEnded(id)
    await vi.advanceTimersByTimeAsync(8000); expect(client.getState().ptt).toBe('ending')
    await vi.advanceTimersByTimeAsync(50); expect(client.getState().error).toContain('not confirmed')
    terminal(s, id, 0); expect(client.getState().error).toContain('not confirmed'); expect(client.getState().status).toBe('connected')
  })
  it('fences cancel-before-grant and never synthesizes another press after recovery', async () => {
    const s = await join(), id = request(s); client.pttUp(); grant(s, id)
    expect(s.controls('ptt_cancel').at(-1)!.request_seq).toBe(Number(id)); expect(audio.startCapture).not.toHaveBeenCalled()
    s.onerror!(); resumed(sockets[1]!, false); expect(sockets[1]!.controls('ptt_request')).toHaveLength(0)
  })
  it('replays a lost request with its original number and respects snapshot high water', async () => {
    const s = await join(), id = request(s); s.onerror!(); const second = sockets[1]!; resumed(second, false)
    expect(second.controls('ptt_request').at(-1)!.request_seq).toBe(Number(id)); grant(second, id)
    expect(audio.startCapture).toHaveBeenCalledOnce()
  })
  it('stops at lease plus one and cannot extend B through a renewed lease', async () => {
    const s = await join(), id = request(s); grant(s, id)
    await vi.advanceTimersByTimeAsync(3000); expect(client.getState().ptt).toBe('transmitting')
    await vi.advanceTimersByTimeAsync(1); expect(client.getState().ptt).toBe('ending'); expect(audio.stopCapture).toHaveBeenCalledWith(id)
  })
  it('renews only from an authoritative ACK and preserves mapping on resume', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id)
    await vi.advanceTimersByTimeAsync(2500); ack(s, 1, 5500)
    await vi.advanceTimersByTimeAsync(2501)
    expect(client.getState().ptt).toBe('transmitting')
    s.onerror!(); const second = sockets[1]!
    resumed(second, true, { floor: { burst_id: burst, burst_index: 0, owned: true, granted_at_ms: 0, lease_expires_at_ms: 5500, burst_deadline_ms: 60000 } })
    grant(second, id, { lease_expires_at_ms: 8001 })
    expect(audio.startCapture).toHaveBeenCalledExactlyOnceWith(id)
    expect(audio.limitCapture).toHaveBeenLastCalledWith(id, 3001)
    await vi.advanceTimersByTimeAsync(3000); expect(client.getState().ptt).toBe('transmitting')
    await vi.advanceTimersByTimeAsync(1); expect(audio.stopCapture).toHaveBeenCalledExactlyOnceWith(id)
  })
  it('rejects a changed floor index before applying the resumed lease or replaying audio', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id)
    s.onerror!(); const second = sockets[1]!
    resumed(second, true, { next_burst_index: 2, floor: { burst_id: burst, burst_index: 1, owned: true,
      granted_at_ms: 0, lease_expires_at_ms: 4000, burst_deadline_ms: 60000 } })
    expect(client.getState().status).toBe('error')
    expect(audio.limitCapture).not.toHaveBeenCalledWith(id, 4001)
    expect(audio.startCapture).toHaveBeenCalledExactlyOnceWith(id)
    expect(second.binary).toHaveLength(0)
  })
  it('rejects a repeated grant with conflicting identity, clock mapping or lease bounds', async () => {
    const grantedAt = 100
    const invalid = [
      { burst_id: incarnation }, { burst_index: 1 }, { granted_at_ms: 101 }, { burst_deadline_ms: 60101 },
      { granted_at_ms: 101, burst_deadline_ms: 60101 },
      { clock_offset_ms: 1 }, { clock_error_ms: 2 }, { lease_expires_at_ms: 99 }, { lease_expires_at_ms: 60101 },
    ]
    await vi.advanceTimersByTimeAsync(grantedAt)
    for (const changed of invalid) {
      const s = await join(), id = request(s)
      vi.mocked(audio.startCapture).mockClear()
      const timing = { granted_at_ms: grantedAt, lease_expires_at_ms: 3100, burst_deadline_ms: 60100 }
      grant(s, id, timing)
      grant(s, id, { ...timing, ...changed })
      expect(client.getState().status, JSON.stringify(changed)).toBe('error')
      expect(audio.startCapture).toHaveBeenCalledExactlyOnceWith(id)
      expect(audio.limitCapture).toHaveBeenLastCalledWith(id, 3001)
      await client.disconnect()
    }
  })
  it('rejects a future producer-ready label without hiding its count or clearing custody', async () => {
    const s = await join(); media(s); await client.setDebugTraceEnabled(true)
    const id = request(s); grant(s, id)
    events.packet(id, new Uint8Array([1]), 1)
    expect(client.getState().ptt).toBe('ending')
    expect(s.binary).toHaveLength(0)
    events.captureEnded(id)
    expect(client.debugTraceSnapshot().records).toEqual(expect.arrayContaining([expect.objectContaining({
      event: 'producer', values: expect.objectContaining({ action: 'stop', final: 1 }),
    })]))
    expect(audio.dispose).not.toHaveBeenCalled()
    await client.setDebugTraceEnabled(false)
    expect(client.debugTraceStatus().complete).toBe(true)
  })
  it('clock discontinuity fences capture before queued callbacks and preserves custody', async () => {
    const s = await join(); media(s); const id = request(s); grant(s, id)
    await client.setDebugTraceEnabled(true)
    vi.setSystemTime(Date.now() + 10000); packet(id)
    expect(client.getState().ptt).toBe('ending'); expect(s.binary).toHaveLength(0)
    expect(audio.dispose).not.toHaveBeenCalled()
    expect(client.debugTraceSnapshot().records).toContainEqual(expect.objectContaining({
      event: 'clock', values: expect.objectContaining({
        action: 'invalid', reason: 'clock', kind: 'clock_diverged', offset: 10000, limit: 1, generation: 1,
      }),
    }))
  })
  it('registers resolved custody once and re-registers every same-cursor reset', async () => {
    const s = await join(); media(s)
    expect(s.controls('listen')).toHaveLength(1)
    s.onerror!(); const second = sockets[1]!; resumed(second, false)
    expect(second.controls('listen').at(-1)).toMatchObject({ burst_index: 0, next_sequence: 1 })
    const reset = { type: 'listen_reset', burst_index: 0, next_sequence: 1, reason: 'expired' }
    second.receive(reset); second.receive(reset); expect(second.controls('listen')).toHaveLength(3)
    expect(audio.play).toHaveBeenCalledOnce()
  })
  it('disconnect drains held audio and distinguishes transfer from consumed frames', async () => {
    const s = await join(); media(s); await client.disconnect(); expect(audio.dispose).not.toHaveBeenCalled()
    const cursor = { incarnation, burstId: burst, burstIndex: 0, nextSequence: 1 }
    events.transferred?.(cursor); expect(audio.dispose).not.toHaveBeenCalled(); events.played(cursor)
    events.played({ ...cursor, burstIndex: 1, nextSequence: 0 }); expect(audio.dispose).toHaveBeenCalledOnce()
    expect(s.controls('disconnect')).toHaveLength(1)
  })
  it('switches channels after close and preserves accepted audio through consumption', async () => {
    const first = await join()
    media(first)
    const [payload, cursor] = vi.mocked(audio.play).mock.calls[0]!
    const staleMessage = first.onmessage!
    first.closeImmediately = false
    client.connect('ROOM2')
    await Promise.resolve()
    expect(sockets).toHaveLength(1)
    expect(first.controls('disconnect')).toHaveLength(1)
    expect(audio.dispose).not.toHaveBeenCalled()

    first.readyState = 3
    first.dispatchEvent(new Event('close'))
    await Promise.resolve()
    expect(sockets).toHaveLength(2)
    const second = sockets[1]!
    second.open()
    expect(second.controls('join')).toEqual([{ type: 'join', channel: 'ROOM2' }])
    second.receive({ ...snapshot, channel: 'ROOM2', participant_count: 2,
      channel_incarnation_id: '20213243-5465-7687-98a9-bacbdcedfe0f' })
    staleMessage({ data: JSON.stringify({ ...snapshot, participant_count: 3 }) })
    expect(client.getState()).toMatchObject({ status: 'connected', channel: 'ROOM2', participantCount: 2n })
    expect(audio.play).toHaveBeenCalledExactlyOnceWith(payload, cursor)

    events.transferred?.(cursor)
    await client.disconnect()
    expect(audio.dispose).not.toHaveBeenCalled()
    events.played(cursor)
    events.played({ ...cursor, burstIndex: 1, nextSequence: 0 })
    expect(audio.dispose).toHaveBeenCalledOnce()
  })
  it('keeps payload conflicts manual and reports malformed controls safely', async () => {
    const s = await join(), id = request(s); grant(s, id)
    s.receive({ type: 'audio_rejected', burst_id: burst, first_sequence: 0, next_sequence: 0, reason: 'payload_mismatch' })
    expect(client.getState().status).toBe('error'); expect(sockets).toHaveLength(1)
  })
  it('bounds transport pressure and open time without leaking stale state', async () => {
    const s = await join(); s.bufferedAmount = 8192; expect(client.pttDown()).toBe(false)
    expect(sockets).toHaveLength(2); expect(client.getState().status).toBe('reconnecting')
  })
  it('cancels a queued connect and isolates throwing UI subscribers', async () => {
    client.subscribe(() => { throw new Error('UI') }); const listener = vi.fn(); const off = client.subscribe(listener)
    client.connect('ROOM1'); await client.disconnect(); await Promise.resolve(); expect(sockets).toHaveLength(0)
    off(); const before = listener.mock.calls.length; await client.disconnect(); expect(listener).toHaveBeenCalledTimes(before)
  })
  it('retains permission failure for retry and disposes preparation after disconnect', async () => {
    vi.mocked(audio.prepare).mockRejectedValueOnce(new DOMException('denied', 'NotAllowedError'))
    const s = await join(); expect(client.getState().audioError).toContain('permission denied')
    await client.enableAudio(); expect(client.getState().audio).toBe('ready'); expect(s.controls('listen')).toHaveLength(1)
  })
  it('bounds capture stop and ignores old producer callbacks', async () => {
    const s = await join(), id = request(s); grant(s, id); client.pttUp()
    await vi.advanceTimersByTimeAsync(1000); expect(client.getState().status).toBe('error')
    events.captureEnded(id); packet(id); expect(s.controls('burst_end')).toHaveLength(0)
  })
  it('probes without membership and matches the echoed elapsed timestamp', async () => {
    const ping = client.ping(), s = sockets[0]!; s.open(); await expect(ping).resolves.toBe(0)
    expect(s.controls('join')).toHaveLength(0); expect(client.getState().status).toBe('offline')
  })
  it('keeps opt-in diagnostics bounded and free of protocol identities and payload', async () => {
    expect(client.diagnosticSnapshot().events).toEqual([]); client.setDiagnosticsEnabled(true)
    const s = await join(), id = request(s); grant(s, id); packet(id, 222)
    const raw = JSON.stringify(client.diagnosticSnapshot())
    expect(raw).toContain('"web_trace"')
    expect(raw).toContain('"trace_start"')
    for (const secret of ['ROOM1', 'opaque-token', burst, incarnation, '[222]']) expect(raw).not.toContain(secret)
    await vi.advanceTimersByTimeAsync(500)
    expect(s.controls('ping').at(-1)!.id).toBe(1)
    events.quality(11, false)
    client.pttUp(); events.captureEnded(id); ack(s, 1); terminal(s, id, 1)
    const completion = client.diagnosticSnapshot().events.find(event => (event as { event: string }).event === 'transmission_finished')
    expect(completion).toBeDefined()
    expect(completion).not.toHaveProperty('values.lostFrames')
    media(s)
    await vi.advanceTimersByTimeAsync(500)
    expect(client.getState().receiving).toBe(true)
    expect(s.controls('ping').at(-1)!.id).toBe(2)
    const trace = JSON.stringify(client.diagnosticSnapshot())
    for (const routine of ['"kind":"ping"', '"kind":"pong"', '"kind":"uplink_ack"', '"action":"store"', '"action":"enqueue"']) {
      expect(trace).not.toContain(routine)
    }
    client.setDiagnosticsEnabled(false); expect(client.diagnosticSnapshot().events).toEqual([])
  })

  it('uploads idle reconnect causes before the voice socket returns', async () => {
    const packets: { batchId: string; events: unknown[] }[] = []
    vi.stubGlobal('fetch', vi.fn(async (_url: string, options: RequestInit) => {
      const packet = JSON.parse(options.body as string)
      packets.push(packet)
      return new Response(JSON.stringify({ report_id: packet.batchId }))
    }))
    try {
      const s = await join()
      client.setDiagnosticsEnabled(true)
      await vi.advanceTimersByTimeAsync(3000)
      expect(packets).toHaveLength(1)
      const initialPings = s.controls('ping').length
      await vi.advanceTimersByTimeAsync(6000)
      expect(s.controls('ping').length).toBeGreaterThan(initialPings)
      expect(packets).toHaveLength(1)
      expect(client.getState().diagnosticsPending).toBe(false)

      s.autoPong = false
      await vi.advanceTimersByTimeAsync(520)
      const ping = s.controls('ping').at(-1)!
      s.receive({ ...ping, type: 'pong', server_receive_ms: ping.client_send_ms, server_send_ms: ping.client_send_ms })
      expect(client.getState().rttMs).toBe(20)
      expect(client.getState().diagnosticsPending).toBe(false)
      await vi.advanceTimersByTimeAsync(75)
      s.onclose!({ code: 1006 })
      const retry = sockets.at(-1)!
      resumed(retry, false)
      retry.onerror!()
      const rejected = sockets.at(-1)!
      rejected.open()
      rejected.receive({ type: 'resume_rejected', reason: 'expired' })
      await vi.advanceTimersByTimeAsync(250)
      const fresh = sockets.at(-1)!
      fresh.open()
      fresh.receive({ ...snapshot, channel_incarnation_id: '20213243-5465-7687-98a9-bacbdcedfe0f' })
      await vi.advanceTimersByTimeAsync(3000)
      expect(client.getState().status).toBe('connected')
      expect(packets).toHaveLength(2)
      const values = (fields: object, event = 'transport') => expect.objectContaining({
        event: 'web_trace', trace: expect.objectContaining({ event, values: expect.objectContaining(fields) }),
      })
      expect(packets[1]!.events).toEqual(expect.arrayContaining([
        expect.objectContaining({ trace: expect.objectContaining({ at: 9595, values: expect.objectContaining({
          action: 'retry', reason: 'websocket_error', timestamp: 9520, rtt: 20,
        }) }) }),
        values({ action: 'select', kind: 'resume', generation: 2, epoch: 1 }, 'send'),
        values({ action: 'complete', kind: 'resume', generation: 2, epoch: 1 }),
        values({ action: 'select', kind: 'resume', generation: 3, epoch: 1 }, 'send'),
        values({ action: 'receive', kind: 'resume_rejected', reason: 'expired', generation: 3 }),
        values({ action: 'select', kind: 'join', generation: 1 }, 'send'),
        values({ action: 'complete', kind: 'join', generation: 1, epoch: 2 }),
      ]))
      expect(client.diagnosticSnapshot().pending).toBe(false)
    } finally { client.setDiagnosticsEnabled(false); vi.unstubAllGlobals() }
  })
  it('replays a retained terminal when the original grant never reached capture', async () => {
    const s = await join(), id = request(s)
    terminal(s, id, null, { result: 'end_missing' })
    expect(audio.startCapture).not.toHaveBeenCalled(); expect(client.getState().ptt).toBe('idle')
    expect(client.getState().error).toContain('could not be verified')
  })
  it('counts queued producer output after clock invalidation without sending new labels', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id)
    client.invalidateClock(); packet(id, 2); events.captureEnded(id)
    const second = sockets[1]!; resumed(second)
    expect(second.binary).toHaveLength(0); expect(second.controls('ptt_cancel').at(-1)!.request_seq).toBe(Number(id))
    terminal(second, id, 1); expect(client.getState().error).toContain('before all captured audio')
  })
  it('re-registers the authoritative reset even behind retained custody without replaying it', async () => {
    const s = await join(); media(s)
    s.receive({ type: 'listen_reset', burst_index: 0, next_sequence: 0, reason: 'invalid_cursor' })
    expect(s.controls('listen').at(-1)).toMatchObject({ burst_index: 0, next_sequence: 0 })
    media(s); expect(audio.play).toHaveBeenCalledOnce()
  })
  it('resumes from retained custody after replaying the previous seal', async () => {
    const s = await join(), b = '22222222-2222-2222-2222-222222222222'
    const seal = { type: 'burst_sealed', burst_id: burst, burst_index: 0, final_next_sequence: 1, resolved_next_sequence: 1, result: 'complete' }
    const start = { type: 'burst_started', burst_id: b, burst_index: 1 }
    function frame(sequence: number) {
      const bytes = Buffer.from('0502222222222222222222222222222222220000000000010001020304050607000100', 'hex')
      bytes.writeUInt32BE(sequence, 18); bytes[34] = sequence + 1
      return Uint8Array.from(bytes).buffer
    }
    media(s); s.receive(seal); s.receive(start); s.receive(frame(0))
    s.receive({ type: 'listen_reset', burst_index: 0, next_sequence: 0, reason: 'invalid_cursor' })
    expect(s.controls('listen').at(-1)).toMatchObject({ burst_index: 0, next_sequence: 0 })
    media(s); s.receive(seal); s.onerror!()
    const replacement = sockets[1]!; resumed(replacement, false, { next_burst_index: 2 })
    expect(replacement.controls('listen').at(-1)).toMatchObject({ burst_index: 1, next_sequence: 1 })
    replacement.receive(start); replacement.receive(frame(1))
    expect(vi.mocked(audio.play).mock.calls.map(([bytes]) => bytes && [...bytes])).toEqual([[170, 187, 204], [1], [2]])
    expect(audio.endBurst).toHaveBeenCalledOnce()
  })
  it('preserves encoded-ready labels through recovery and includes the stopped tail', async () => {
    const s = await join(), id = request(s); grant(s, id); client.pttUp()
    events.packet(id, new Uint8Array([1]), 0); events.captureEnded(id)
    await vi.advanceTimersByTimeAsync(5050)
    expect(s.controls('uplink_skip').at(-1)!.next_sequence).toBe(1)
    expect(s.controls('burst_end').at(-1)!.final_next_sequence).toBe(1)
  })
  it('pauses capacity recovery until a credit returns while the old queue remains nonempty', async () => {
    const s = await join()
    s.receive({ type: 'burst_started', burst_id: burst, burst_index: 0 })
    // Independent literal header/entries, with only sequence/count expansion.
    for (let first = 0; first < 3000; first += 50) {
      const b = Buffer.from('050200112233445566778899aabbccddeeff000000000032' + '00000000000000000001aa'.repeat(50), 'hex')
      b.writeUInt32BE(first, 18); s.receive(Uint8Array.from(b).buffer)
    }
    s.receive({ type: 'burst_sealed', burst_id: burst, burst_index: 0, final_next_sequence: 3000, resolved_next_sequence: 3000, result: 'complete' })
    const secondBurst = '20112233-4455-6677-8899-aabbccddeeff'
    s.receive({ type: 'burst_started', burst_id: secondBurst, burst_index: 1 })
    s.receive(Uint8Array.from(Buffer.from('050220112233445566778899aabbccddeeff00000000000100000000000000000001bb', 'hex')).buffer)
    expect(client.getState().receiveFailure?.phase).toBe('intake_refused'); expect(sockets).toHaveLength(1)
    expect(audio.play).toHaveBeenCalledTimes(3000)
    events.played({ incarnation, burstId: burst, burstIndex: 0, nextSequence: 1 })
    expect(sockets).toHaveLength(2); const replacement = sockets[1]!; resumed(replacement, false)
    expect(replacement.controls('listen').at(-1)).toMatchObject({ burst_index: 1, next_sequence: 0 })
    expect(audio.dispose).not.toHaveBeenCalled()
  })
  it('preserves preparation cancellation, ECHO admission and subprotocol protection', async () => {
    client.connect('ECHO'); await Promise.resolve(); const s = sockets[0]!; s.open()
    expect(s.controls('join_echo')).toHaveLength(1); expect(s.controls('join')).toHaveLength(0)
    s.receive({ ...snapshot, channel: 'ECHO' })
    let ready!: () => void
    vi.mocked(audio.prepare).mockReturnValueOnce(new Promise<void>(resolve => { ready = resolve }))
    const preparing = client.enableAudio(); expect(client.pttDown()).toBe(false)
    await client.disconnect(); ready(); await preparing; expect(audio.dispose).toHaveBeenCalled()
    client.connect('ROOM1'); await Promise.resolve(); const bad = sockets.at(-1)!; bad.protocol = 'zenptt.v4'; bad.open()
    expect(client.getState().status).toBe('error'); expect(bad.controls('join')).toHaveLength(0)
  })
  it('keeps valid operation errors safe and rejects malformed binary and duplicate admission', async () => {
    const s = await join()
    s.receive({ type: 'error', code: 'invalid_state', message: 'Action is not available' })
    expect(client.getState().status).toBe('connected')
    s.receive(new Uint8Array([5, 2]).buffer); expect(client.getState().status).toBe('error')
    await client.disconnect(); client.connect('ROOM1'); await Promise.resolve(); const fresh = sockets.at(-1)!; fresh.open(); fresh.receive(snapshot); fresh.receive(snapshot)
    expect(client.getState().status).toBe('error')
  })

  it('preserves presence revisions and an admitted session after invalid channel input', async () => {
    const s = await join()
    s.receive({ type: 'channel_state', revision: 2, participant_count: 2, next_burst_index: 0, floor: null })
    s.receive({ type: 'channel_state', revision: 1, participant_count: 1, next_burst_index: 0, floor: null })
    expect(client.getState().participantCount).toBe(2n)
    expect(() => client.connect(' ROOM1')).toThrow(); expect(sockets).toHaveLength(1); expect(client.getState().status).toBe('connected')
    await client.disconnect(); expect(client.getState().participantCount).toBeNull()
  })
  it('bounds open, snapshot and request waits and handles refusal without capture', async () => {
    client.connect('ROOM1'); await vi.advanceTimersByTimeAsync(10000)
    expect(client.getState().status).toBe('reconnecting'); await client.disconnect()
    client.connect('ROOM1'); await Promise.resolve(); sockets.at(-1)!.open()
    await vi.advanceTimersByTimeAsync(5000); expect(client.getState().error).toBe('The server did not confirm the channel.')
    await client.disconnect(); const s = await join(), id = request(s)
    s.receive({ type: 'ptt_denied', request_seq: Number(id), reason: 'channel_busy' })
    expect(client.getState().error).toContain('busy'); client.pttUp(); request(s)
    await vi.advanceTimersByTimeAsync(5001); expect(client.getState().error).toContain('timed out')
    expect(audio.startCapture).not.toHaveBeenCalled()
  })
  it('rejects changed policy on resume before registering a listener', async () => {
    const s = await join(); s.onerror!(); const second = sockets[1]!
    resumed(second, false, { audio_policy: { ...policy, group_frames: 1 } })
    expect(client.getState().status).toBe('error'); expect(second.controls('listen')).toHaveLength(0)
  })
  it('preserves the first stop barrier through duplicate stop and terminal callbacks', async () => {
    const s = await join(), id = request(s); grant(s, id); packet(id); client.pttUp()
    await vi.advanceTimersByTimeAsync(900); client.pttUp(); terminal(s, id, 1)
    await vi.advanceTimersByTimeAsync(100); expect(client.getState().status).toBe('error')
    events.captureEnded(id); expect(s.controls('burst_end')).toHaveLength(0)
  })
  it('cannot extend the absolute producer deadline with successive leases', async () => {
    const s = await join(), id = request(s); grant(s, id)
    for (let at = 2000, next = 1; at <= 58000; at += 2000, next++) {
      await vi.advanceTimersByTimeAsync(2000); packet(id); ack(s, next, Math.min(at + 3000, 60000))
    }
    await vi.advanceTimersByTimeAsync(2000); expect(client.getState().ptt).toBe('transmitting')
    await vi.advanceTimersByTimeAsync(1); expect(client.getState().ptt).toBe('ending')
    expect(audio.startCapture).toHaveBeenCalledOnce()
  })
  it('cancels diagnostic HTTP for voice and retries the identical packet after custody drains', async () => {
    const requests: { body: string; signal: AbortSignal }[] = []
    vi.stubGlobal('fetch', vi.fn((_url: string, options: RequestInit) => {
      const signal = options.signal!
      requests.push({ body: options.body as string, signal })
      return new Promise<Response>((_resolve, reject) => signal.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), { once: true }))
    }))
    try {
      const s = await join(); client.setDiagnosticsEnabled(true); await vi.advanceTimersByTimeAsync(3000)
      const id = request(s); expect(requests).toHaveLength(1); expect(requests[0]!.signal.aborted).toBe(true)
      grant(s, id, { granted_at_ms: 3000, lease_expires_at_ms: 6000, burst_deadline_ms: 63000 })
      client.pttUp(); events.captureEnded(id); terminal(s, id, 0)
      await vi.advanceTimersByTimeAsync(3000); expect(requests[1]!.body).toBe(requests[0]!.body)
      media(s); events.playback(true); expect(requests[1]!.signal.aborted).toBe(true)
      s.onerror!(); await vi.advanceTimersByTimeAsync(100); expect(requests).toHaveLength(2)
      resumed(sockets[1]!, false)
      sockets[1]!.receive({ type: 'burst_started', burst_id: burst, burst_index: 0 })
      sockets[1]!.receive({ type: 'burst_sealed', burst_id: burst, burst_index: 0, final_next_sequence: 1, resolved_next_sequence: 1, result: 'complete' })
      const cursor = { incarnation, burstId: burst, burstIndex: 0, nextSequence: 1 }
      events.played(cursor); events.played({ ...cursor, burstIndex: 1, nextSequence: 0 }); events.playback(false)
      await vi.advanceTimersByTimeAsync(3000); expect(requests[2]!.body).toBe(requests[0]!.body)
    } finally { client.setDiagnosticsEnabled(false); vi.unstubAllGlobals() }
  })
})
