import { beforeEach, describe, expect, it, vi } from 'vitest'
import { IntakeRefused, ReceiveBuffer } from './ReceiveBuffer'
import type { ClientAudio } from './audio/messages'
import { DEFAULT_AUDIO_POLICY } from './protocol'
import type { PlaybackCursor } from './recovery'

describe('ordered receiver custody', () => {
  let audio: ClientAudio, receiver: ReceiveBuffer
  const failure = vi.fn(), capacity = vi.fn()
  beforeEach(() => {
    failure.mockClear(); capacity.mockClear()
    audio = { prepare: vi.fn(), changeMicrophone: vi.fn(), cue: vi.fn(), startCapture: vi.fn(), stopCapture: vi.fn(), limitCapture: vi.fn(), startBurst: vi.fn(), play: vi.fn(), endBurst: vi.fn(), setQueueLimit: vi.fn(), dispose: vi.fn() }
    receiver = new ReceiveBuffer(audio, 3, failure, capacity)
    receiver.initialize('old', DEFAULT_AUDIO_POLICY, { burstIndex: 0, nextSequence: 0 })
  })
  const media = (first: number, ...values: number[]) => ({ burstId: 'a', firstSequence: first,
    frames: values.map((v, i) => ({ sourceTimestampMs: (first + i) * 20, payload: new Uint8Array([v]) })) })
  const position = (n: number): PlaybackCursor => ({ incarnation: 'old', burstId: 'a', burstIndex: 0, nextSequence: n })
  it('preserves a larger old backlog and accepts again after consumption frees a credit at the smaller limit', () => {
    receiver.start('a', 0)
    receiver.media(media(0, 11, 12, 13))
    receiver.setQueueLimit(2)
    receiver.initialize('new', { ...DEFAULT_AUDIO_POLICY, max_burst_ms: 40 }, { burstIndex: 0, nextSequence: 0 })
    receiver.start('b', 0)
    const next = { ...media(0, 21), burstId: 'b' }
    expect(() => receiver.media(next)).toThrow(IntakeRefused)
    receiver.transferred(position(1))
    receiver.played(position(1))
    expect(capacity).not.toHaveBeenCalled()
    receiver.played(position(2))
    expect(capacity).toHaveBeenCalledOnce()
    expect(receiver.reserveIntake()).toBe(true)
    receiver.media(next)
    expect(receiver.outstandingFrames).toBe(2)
    expect(vi.mocked(audio.play).mock.calls.map(([packet]) => packet?.[0])).toEqual([11, 12, 13, 21])
  })
  it('preserves a resolved gap on late media on either side of the upper timestamp', () => {
    const packet = (seq: number, timestamp: number) => ({ burstId: 'a', firstSequence: seq,
      frames: [{ sourceTimestampMs: timestamp, payload: new Uint8Array([seq]) }] })
    receiver.start('a', 0); receiver.media(packet(0, 10000))
    receiver.gaps('a', 0, [{ first_sequence: 1, count: 1 }])
    receiver.media(packet(2, 10020))
    for (const timestamp of [10010, 10021]) {
      // A recorded gap already conflicts with either packet, independent of its time.
      expect(() => receiver.media(packet(1, timestamp))).toThrow()
      expect(receiver.cursor).toEqual({ burstIndex: 0, nextSequence: 3 })
      expect(audio.play).toHaveBeenCalledTimes(3)
    }
    receiver.played(position(1))
    receiver.media(packet(3, 10030))
    expect(vi.mocked(audio.play).mock.calls.map(([bytes]) => bytes ? bytes[0] : null)).toEqual([0, null, 2, 3])
    expect(receiver.cursor.nextSequence).toBe(4)
  })
  it.each([9999, 10000])('checks a new suffix across a two-position gap at timestamp %i', (timestamp) => {
    receiver = new ReceiveBuffer(audio, 6, failure, capacity)
    receiver.initialize('old', DEFAULT_AUDIO_POLICY, { burstIndex: 0, nextSequence: 0 })
    const first = media(0, 0)
    first.frames[0]!.sourceTimestampMs = 10000
    receiver.start('a', 0); receiver.media(first)
    receiver.gaps('a', 0, [{ first_sequence: 1, count: 2 }])
    const suffix = media(3, 3, 4)
    suffix.frames[0]!.sourceTimestampMs = timestamp
    suffix.frames[1]!.sourceTimestampMs = 10010
    if (timestamp < 10000) {
      expect(() => receiver.media(suffix)).toThrow()
      expect(receiver.cursor).toEqual({ burstIndex: 0, nextSequence: 3 })
      expect(audio.play).toHaveBeenCalledTimes(3)
      suffix.frames[0]!.sourceTimestampMs = 10000
    }
    receiver.media(suffix)
    expect(receiver.cursor).toEqual({ burstIndex: 0, nextSequence: 5 })
    expect(vi.mocked(audio.play).mock.calls.map(([bytes]) => bytes ? bytes[0] : null)).toEqual([0, null, null, 3, 4])
  })
  it.each([false, true])('rejects a conflicting stale start with previous burst consumed=%s', (consumed) => {
    receiver.start('a', 0); receiver.media(media(0, 1)); receiver.seal('a', 0, 1)
    if (consumed) {
      receiver.played(position(1))
      receiver.played({ ...position(0), burstIndex: 1 })
    }
    const frame = (sequence: number) => ({ ...media(sequence, sequence + 2), burstId: 'b' })
    receiver.start('b', 1); receiver.media(frame(0))
    receiver.start('a', 0); receiver.media(media(0, 1)); receiver.seal('a', 0, 1)
    receiver.start('b', 1)
    expect(() => receiver.start('b', 0)).toThrow()
    receiver.media(frame(1))
    expect(receiver.cursor).toEqual({ burstIndex: 1, nextSequence: 2 })
    expect(vi.mocked(audio.play).mock.calls.map(([bytes]) => bytes?.[0])).toEqual([1, 2, 3])
  })
  it('resolves on storage, transfers separately and returns credits only on consumption', () => {
    receiver.start('a', 0); receiver.media(media(0, 1, 2))
    expect(receiver.cursor).toEqual({ burstIndex: 0, nextSequence: 2 }); expect(receiver.consumed).toBeNull()
    receiver.transferred(position(1)); expect(receiver.outstandingFrames).toBe(2)
    receiver.played(position(1)); receiver.played(position(1)); expect(receiver.outstandingFrames).toBe(1)
    receiver.interrupted(); receiver.start('a', 0); receiver.media(media(0, 1, 2, 3))
    expect(audio.play).toHaveBeenCalledTimes(3); expect(audio.startBurst).toHaveBeenCalledOnce()
  })
  it('retains six ordered frames while playback consumption is held', () => {
    receiver = new ReceiveBuffer(audio, 6, failure, capacity)
    receiver.initialize('old', DEFAULT_AUDIO_POLICY, { burstIndex: 0, nextSequence: 0 })
    receiver.start('a', 0)
    for (let i = 0; i < 6; i++) receiver.media(media(i, i + 1))
    receiver.seal('a', 0, 6)
    expect(receiver.outstandingFrames).toBe(6)
    expect(receiver.consumed).toBeNull()
    expect(vi.mocked(audio.play).mock.calls.map(([bytes]) => bytes?.[0])).toEqual([1, 2, 3, 4, 5, 6])
    for (let i = 1; i <= 6; i++) {
      receiver.played(position(i))
      expect(receiver.outstandingFrames).toBe(6 - i)
    }
    expect(failure).not.toHaveBeenCalled()
  })
  it('validates the entire envelope before capacity admits any prefix', () => {
    receiver.start('a', 0); receiver.media(media(0, 1))
    const bad = media(0, 9, 2, 3)
    expect(() => receiver.media(bad)).toThrow(); expect(receiver.cursor.nextSequence).toBe(1)
    const decreasing = media(1, 2, 3); decreasing.frames[1]!.sourceTimestampMs = 0
    expect(() => receiver.media(decreasing)).toThrow(); expect(audio.play).toHaveBeenCalledOnce()
  })
  it('preserves an exact capacity prefix and resumes before the queue becomes empty', () => {
    receiver.start('a', 0)
    expect(() => receiver.media(media(0, 1, 2, 3, 4))).toThrow(IntakeRefused)
    expect(receiver.cursor.nextSequence).toBe(3); expect(receiver.outstandingFrames).toBe(3)
    expect(failure).toHaveBeenCalledWith({ phase: 'intake_refused', cause: 'capacity', cursor: position(4) })
    receiver.played(position(1)); expect(capacity).toHaveBeenCalledOnce(); expect(receiver.outstandingFrames).toBe(2)
    receiver.media(media(3, 4)); expect(audio.play).toHaveBeenCalledTimes(4)
  })
  it('reset closes unknown tails without clearing accepted audio or inventing silence', () => {
    receiver.start('a', 0); receiver.media(media(0, 1))
    receiver.reset({ burstIndex: 2, nextSequence: 10 }); receiver.reset({ burstIndex: 2, nextSequence: 10 })
    expect(audio.endBurst).toHaveBeenCalledOnce()
    receiver.start('c', 2); receiver.media({ ...media(10, 7), burstId: 'c' })
    expect(audio.play).toHaveBeenCalledTimes(2); expect(receiver.outstandingFrames).toBe(2)
    receiver.played(position(1)); expect(receiver.outstandingFrames).toBe(1)
  })
  it('preserves old incarnation identity before an equal new burst ID', () => {
    receiver.start('a', 0); receiver.media(media(0, 1))
    receiver.initialize('new', DEFAULT_AUDIO_POLICY, { burstIndex: 0, nextSequence: 0 })
    receiver.start('a', 0); receiver.media(media(0, 2))
    expect(audio.startBurst).toHaveBeenNthCalledWith(1, 'old:a'); expect(audio.startBurst).toHaveBeenNthCalledWith(2, 'new:a')
    receiver.played(position(1)); expect(receiver.outstandingFrames).toBe(1)
    expect(vi.mocked(audio.play).mock.calls.map(c => c[0]?.[0])).toEqual([1, 2])
  })
  it('never replaces accepted payload with a gap and rejects changed replay even after transfer', () => {
    receiver.start('a', 0); receiver.media(media(0, 1)); receiver.transferred(position(1)); receiver.played(position(1))
    receiver.gaps('a', 0, [{ first_sequence: 0, count: 2 }])
    expect(audio.play).toHaveBeenCalledTimes(2)
    expect(() => receiver.media(media(0, 9))).toThrow()
    expect(() => receiver.media(media(1, 2))).toThrow()
    receiver.seal('a', 0, null, 2); expect(receiver.cursor).toEqual({ burstIndex: 1, nextSequence: 0 })
  })
  it('reports exceptional transfer/decode loss once with original identity', () => {
    vi.mocked(audio.play).mockImplementationOnce(() => { throw new Error('sink') })
    receiver.start('a', 0); receiver.media(media(0, 1))
    receiver.lost(position(1), 'decode_failure')
    expect(failure).toHaveBeenCalledOnce(); expect(failure.mock.calls[0]![0]).toEqual({ phase: 'custody_lost', cause: 'transfer_failure', cursor: position(1) })
    expect(receiver.cursor.nextSequence).toBe(1); expect(receiver.consumed).toBeNull()
  })
  it('rejects unresolved jumps, wrong identity and out-of-order bursts atomically', () => {
    receiver.start('a', 0)
    expect(() => receiver.media(media(1, 1))).toThrow(); expect(() => receiver.start('b', 1)).toThrow()
    expect(() => receiver.media({ ...media(0, 1), burstId: 'b' })).toThrow()
    expect(receiver.cursor.nextSequence).toBe(0)
  })
})
