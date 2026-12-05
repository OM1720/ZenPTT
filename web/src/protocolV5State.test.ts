// Role-scoped adapters consume the reviewed traces, never another client's outputs.
import { readFileSync } from 'node:fs'
import { expect, it, vi } from 'vitest'
import { BrowserElapsedClock, HeartbeatState } from './HeartbeatState'
import { UplinkBuffer } from './recovery'
import { audioPolicy, DEFAULT_AUDIO_POLICY, decodeMedia, UPLINK } from './protocol'
import type { AudioPolicy } from './protocol'
import { IntakeRefused, ReceiveBuffer } from './ReceiveBuffer'
import type { ClientAudio } from './audio/messages'
interface Trace {
  id: string; setup: { sample?: number[]; policy?: AudioPolicy; resume_window_ms?: number; incarnation?: string; capacity_frames?: number; produced?: number }
  steps: { at_ms: number; sample?: number[]; packet_hex?: string; packet_bytes?: number; labels?: number[]; packets?: string[]; first?: number; next?: number }[]
  expect: Record<string, unknown>
}
const traces = JSON.parse(readFileSync(new URL('../fixtures/protocol-v5/traces.json', import.meta.url), 'utf8')) as Trace[]
const trace = (id: string) => traces.find(t => t.id === id)!
const id = '00112233-4455-6677-8899-aabbccddeeff'
const bytes = (hex: string) => new Uint8Array(Buffer.from(hex, 'hex'))
const labels = (b: UplinkBuffer) => decodeMedia(b.envelope()!.bytes, UPLINK).frames.map(f => f.sourceTimestampMs)
for (const name of ['clock_even', 'clock_odd']) it(name, () => {
  const t = trace(name), [c1, s2, s3, c4] = t.setup.sample!, h = new HeartbeatState()
  const ping = h.due(c1!)!
  const sample = h.pong({ type: 'pong', id: ping.id, client_send_ms: c1!, server_receive_ms: s2!, server_send_ms: s3! }, c4!)!
  if (sample === 'invalid_sample') throw new Error('Expected a valid clock sample')
  expect({ rtt: sample.rtt, offset_ms: sample.offset, error_ms: sample.error }).toEqual({ rtt: t.expect.rtt, offset_ms: t.expect.offset_ms, error_ms: t.expect.error_ms })
  if (name === 'clock_even') {
    const b = new UplinkBuffer(id, 1000, DEFAULT_AUDIO_POLICY, sample.offset)
    b.append(bytes(t.steps[0]!.packet_hex!), t.steps[0]!.at_ms)
    const first = labels(b)[0]; b.rewind(); expect([first, labels(b)[0]]).toEqual(t.expect.labels)
  }
})
for (const name of ['clock_reject_order', 'clock_reject_negative_rtt', 'clock_reject_duration']) it(name, () => {
  const t = trace(name), [c1, s2, s3, c4] = t.steps[0]!.sample!, h = new HeartbeatState(), ping = h.due(c1!)!
  try { h.pong({ type: 'pong', id: ping.id, client_send_ms: c1!, server_receive_ms: s2!, server_send_ms: s3! }, c4!) } catch { /* A timed-out exchange is unusable before sample admission. */ }
  expect(h.latest).toBeUndefined()
})
it('clock_reject_transport', () => {
  const h = new HeartbeatState(); h.due(1000)
  const replacement = new HeartbeatState()
  expect(replacement.pong({ type: 'pong', id: 0, client_send_ms: 1000, server_receive_ms: 810, server_send_ms: 812 }, 1022)).toBeNull()
  expect(replacement.latest).toBeUndefined()
})
it('heartbeat', () => {
  const t = trace('heartbeat'), h = new HeartbeatState(), p = h.due(t.steps[0]!.at_ms)!, sends = [p.client_send_ms]
  expect(h.due(t.steps[1]!.at_ms)).toBeNull()
  h.pong({ type: 'pong', id: p.id, client_send_ms: p.client_send_ms, server_receive_ms: 10000, server_send_ms: 10000 }, t.steps[2]!.at_ms)
  sends.push(h.due(t.steps[2]!.at_ms)!.client_send_ms)
  expect(h.pong({ type: 'pong', id: p.id, client_send_ms: p.client_send_ms, server_receive_ms: 10000, server_send_ms: 10000 }, t.steps[3]!.at_ms)).toBeNull()
  expect(sends).toEqual(t.expect.ping_send_times); expect(() => h.due(t.steps[4]!.at_ms)).toThrow()
})
it('heartbeat_rounding', () => {
  const t = trace('heartbeat_rounding')
  for (const receivePong of [true, false]) {
    const h = new HeartbeatState({ ...DEFAULT_AUDIO_POLICY, resume_window_ms: t.setup.resume_window_ms! })
    const pong = (p: NonNullable<ReturnType<HeartbeatState['due']>>, now: number) => h.pong({
      type: 'pong', id: p.id, client_send_ms: p.client_send_ms, server_receive_ms: p.client_send_ms, server_send_ms: p.client_send_ms,
    }, now)
    expect(pong(h.due(0)!, 0)).not.toBeNull()
    expect(h.due(t.steps[1]!.at_ms)).toBeNull()
    const next = h.due(t.steps[2]!.at_ms)!
    expect(next.client_send_ms).toBe(t.expect.next_ping_ms)
    const boundary = Number(t.expect.last_timely_pong_ms)
    if (receivePong) expect(pong(next, boundary)).not.toBeNull()
    else {
      expect(h.due(boundary)).toBeNull()
      expect(() => h.due(Number(t.expect.recover_without_pong_ms))).toThrow()
    }
  }
})

it('heartbeat_matching', () => {
  const h = new HeartbeatState(); const p = h.due(10000)!
  expect(h.pong({ type: 'pong', id: p.id + 1, client_send_ms: 10000, server_receive_ms: 10000, server_send_ms: 10000 }, 10501)).toBeNull()
  expect(h.pong({ type: 'pong', id: p.id, client_send_ms: 10001, server_receive_ms: 10000, server_send_ms: 10000 }, 10502)).toBeNull()
  expect(h.samples.length).toBe(trace('heartbeat_matching').expect.completed_exchanges)
  expect(() => h.due(Number(trace('heartbeat_matching').expect.recovery_at))).toThrow()
})
it('enqueue_irregular', () => {
  const t = trace('enqueue_irregular'), b = new UplinkBuffer(id, 10000)
  for (const step of t.steps.slice(0, 2)) b.append(bytes(step.packet_hex!), step.at_ms)
  expect(labels(b)).toEqual(t.expect.labels)
  expect(b.envelope()!.readyAt + 40).toBe(t.expect.fresh_send_at)
  b.rewind(); expect(labels(b)).toEqual(t.expect.retry_labels)
})
it('group_n1_helper', () => {
  const t = trace('group_n1_helper'), p = audioPolicy(t.setup.policy), b = new UplinkBuffer(id, 10000, p)
  b.append(bytes(t.steps[0]!.packet_hex!), t.steps[0]!.at_ms)
  expect([b.envelope(p.group_frames)!.count]).toEqual(t.expect.batch_counts); expect((p.group_frames - 1) * 20).toBe(t.expect.W)
})
it('byte_limit_group', () => {
  const t = trace('byte_limit_group'), b = new UplinkBuffer(id, 10000, audioPolicy(t.setup.policy))
  for (const step of t.steps) b.append(new Uint8Array(step.packet_bytes!), step.at_ms)
  const batch = b.envelope()!; expect(batch.byteFull).toBe(true)
  expect(batch.count).toBe(t.expect.first_batch_frames); expect(batch.bytes.length).toBe(t.expect.first_batch_bytes)
  b.sendCursor = batch.next; expect(b.envelope()!.count).toBe(t.expect.pending_frames)
})
it('new_burst_mapping', () => {
  const t = trace('new_burst_mapping'), old = new UplinkBuffer(id, 1000, DEFAULT_AUDIO_POLICY, -200)
  old.append(bytes('aa'), 1040)
  const fresh = new UplinkBuffer(id, 1100, DEFAULT_AUDIO_POLICY, 100); fresh.append(bytes('bb'), 1140)
  expect(labels(fresh)[0]).toBe(t.expect.new_label); old.rewind(); expect(labels(old)[0]).toBe(t.expect.old_label)
})
it('range_refusal_sender', () => {
  const t = trace('range_refusal_sender'), b = new UplinkBuffer(id, 10000)
  for (let i = 0; i < t.setup.produced!; i++) b.append(bytes('aa'), 10000)
  b.reject(t.steps[0]!.first!, t.steps[0]!.next!); b.end()
  expect([...b.frames.keys()]).toEqual(t.expect.recovery); expect(b.finalSequence).toBe(t.expect.produced)
  expect(b.pendingSkip || null).toBe(t.expect.pending_skip)
})
it('ack_is_not_receipt', () => {
  const b = new UplinkBuffer(id, 10000)
  for (let i = 0; i < 3; i++) b.append(bytes('aa'), 10000)
  b.acknowledge(3); expect([...b.frames.keys()]).toEqual(trace('ack_is_not_receipt').expect.payload_held)
  expect(b.nextSequence).toBe(trace('ack_is_not_receipt').expect.produced); expect(b.finalSequence).toBeNull()
})
it('M_before_B', () => {
  const t = trace('M_before_B'), b = new UplinkBuffer(id, 10000)
  for (let i = 0; i < 3000; i++) b.append(bytes('aa'), 11000)
  expect(() => b.append(bytes('bb'), t.steps[0]!.at_ms)).toThrow(); expect(b.nextSequence).toBe(t.expect.produced)
})
it('clock_discontinuity', () => {
  let elapsed = 10000, wall = 100000
  const clock = new BrowserElapsedClock(() => elapsed, () => wall), b = new UplinkBuffer(id, 10000)
  b.append(bytes('aa'), clock.read(1)); elapsed++; wall += 10000
  expect(() => clock.read(1)).toThrow(); expect(labels(b)).toEqual(trace('clock_discontinuity').expect.queued_labels)
})
it('resamples stable clocks after a scheduling pause without relabeling queued audio', () => {
  let elapsed = 10000, pause = 0
  const clock = new BrowserElapsedClock(() => {
    const value = elapsed; elapsed += pause; pause = 0; return value
  }, () => 100000 + elapsed)
  const b = new UplinkBuffer(id, 10000)
  b.append(bytes('aa'), clock.read(2)); elapsed += 20; pause = 4
  b.append(bytes('bb'), clock.read(2))
  expect(labels(b)).toEqual([10000, 10024])
})
it.each([-4, 4])('still rejects a %i ms wall correction after resampling', change => {
  let elapsed = 10000, offset = 100000, pause = 0
  const clock = new BrowserElapsedClock(() => {
    const value = elapsed; elapsed += pause; pause = 0; return value
  }, () => offset + elapsed)
  clock.read(2); elapsed += 20; pause = 4; offset += change
  expect(() => clock.read(2)).toThrow()
})
it('bounds clock resampling and refuses repeated uncertainty', () => {
  let elapsed = 10000, pauses: number[] = [], reads = 0
  const clock = new BrowserElapsedClock(() => {
    const value = elapsed; elapsed += pauses.shift() ?? 0; return value
  }, () => { reads++; return 100000 + elapsed })
  clock.read(2); reads = 0; elapsed += 20; pauses = [4, 4]
  expect(() => clock.read(2)).toThrow(); expect(reads).toBe(2)
})
it.each([
  { name: 'before sampling', values: [9999, 9999] },
  { name: 'inside the first bracket', values: [10020, 10019] },
  { name: 'inside the retry bracket', values: [10020, 10024, 10023] },
])('rejects a backward clock $name', ({ values }) => {
  let elapsed = 10000, samples: number[] = []
  const clock = new BrowserElapsedClock(() => elapsed = samples.shift() ?? elapsed, () => 100000 + elapsed)
  clock.read(2); samples = [...values]
  expect(() => clock.read(2)).toThrow()
})
it('does not retry or normalize a nonfinite wall reading', () => {
  let elapsed = 10000, pause = 0, invalid = false, reads = 0
  const clock = new BrowserElapsedClock(() => {
    const value = elapsed; elapsed += pause; pause = 0; return value
  }, () => { reads++; return invalid ? NaN : 100000 + elapsed })
  clock.read(2); reads = 0; elapsed += 20; pause = 4; invalid = true
  expect(() => clock.read(2)).toThrow(); expect(reads).toBe(1)
})
it.each([
  { name: 'elapsed time after the first wall read', samples: [10020, Infinity], walls: [110020] },
  { name: 'wall time in the retry', samples: [10020, 10024, 10024], walls: [110024, NaN] },
])('rejects nonfinite $name', ({ samples, walls }) => {
  let elapsed = 10000, readings: number[] = [], wallReadings: number[] = []
  const clock = new BrowserElapsedClock(() => elapsed = readings.shift() ?? elapsed,
    () => wallReadings.length ? wallReadings.shift()! : 100000 + elapsed)
  clock.read(2); readings = [...samples]; wallReadings = [...walls]
  expect(() => clock.read(2)).toThrow()
})
function receiver(limit: number) {
  const play = vi.fn(), audio: ClientAudio = { prepare: vi.fn(), changeMicrophone: vi.fn(), cue: vi.fn(), startCapture: vi.fn(), stopCapture: vi.fn(), limitCapture: vi.fn(), startBurst: vi.fn(), play, endBurst: vi.fn(), setQueueLimit: vi.fn(), dispose: vi.fn() }
  const failure = vi.fn(), r = new ReceiveBuffer(audio, limit, failure)
  return { r, play, failure }
}
it('custody_prefix', () => {
  const t = trace('custody_prefix'), { r, play, failure } = receiver(t.setup.capacity_frames!)
  r.initialize(t.setup.incarnation!, DEFAULT_AUDIO_POLICY, { burstIndex: 0, nextSequence: 0 }); r.start(id, 0)
  const step = t.steps[0]!
  expect(() => r.media({ burstId: id, firstSequence: 0, frames: step.labels!.map((label, i) => ({ sourceTimestampMs: label, payload: bytes(step.packets![i]!) })) })).toThrow(IntakeRefused)
  expect(play.mock.calls.map(([, c]) => c.nextSequence - 1)).toEqual(t.expect.stored_before_consume)
  expect(r.cursor.nextSequence).toBe(t.expect.resolved_before_reset); expect(failure.mock.calls[0]![0].cursor.nextSequence).toBe(4)
  const cursor = { incarnation: t.setup.incarnation, burstId: id, burstIndex: 0, nextSequence: 1 }
  r.played(cursor); expect(r.reserveIntake()).toBe(t.expect.recovery_capacity_ready)
  r.interrupted(); r.reset({ burstIndex: 1, nextSequence: 0 }); r.initialize('11111111-2222-3333-4444-555555555555', DEFAULT_AUDIO_POLICY, { burstIndex: 0, nextSequence: 0 })
  expect(r.outstandingFrames).toBe((t.expect.held_after as number[]).length)
})
it('malformed_no_prefix', () => {
  const t = trace('malformed_no_prefix'), { r, play } = receiver(3); r.start(id, 0)
  const step = t.steps[0]!
  expect(() => r.media({ burstId: id, firstSequence: 0, frames: step.labels!.map((label, i) => ({ sourceTimestampMs: label, payload: bytes(step.packets![i]!) })) })).toThrow()
  expect(play.mock.calls).toEqual(t.expect.stored); expect(r.cursor.nextSequence).toBe(t.expect.resolved)
})
it('lifetime', () => {
  const t = trace('lifetime'), b = new UplinkBuffer(id, 10000); b.append(bytes('aa'), 10000)
  for (const now of t.expect.live_at as number[]) { b.expire(now); expect(b.frames.size).toBe(1) }
  b.expire((t.expect.expired_at as number[])[0]!); expect(b.frames.size).toBe(0)
  const { r, play } = receiver(3); r.start(id, 0); r.media({ burstId: id, firstSequence: 0, frames: [{ sourceTimestampMs: 10000, payload: bytes('aa') }] })
  expect(play).toHaveBeenCalledOnce(); expect(r.consumed).toBeNull(); expect(r.outstandingFrames).toBe(1)
})
