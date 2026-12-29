// Owns downlink admission, replay deduplication, and frame credits returned on playback or loss.
import { DEFAULT_AUDIO_POLICY, MAX_MESSAGE_BYTES, MAX_PACKETS, MEDIA_HEADER_BYTES, MEDIA_FRAME_HEADER_BYTES, ProtocolError, safeTime } from './protocol'
import type { AudioFrame, AudioPolicy, MediaEnvelope } from './protocol'
import type { ClientAudio } from './audio/messages'
import { compareCursor } from './recovery'
import type { PlaybackCursor } from './recovery'
import { FRAME_DURATION_MS, MAX_BURST_FRAMES, MAX_PACKET_BYTES } from './mediaLimits'
import type { TraceValues } from './debugTrace'

export interface ReceiveFailure { phase: 'intake_refused' | 'custody_lost'; cause: string; cursor: PlaybackCursor }
export class IntakeRefused extends Error {}
const MAX_REPLAY_IDENTITIES = MAX_BURST_FRAMES * 2
interface Burst {
  id: string; index: number; incarnation: string; policy: AudioPolicy; next: number; sealed: boolean
  finalNextSequence: number | null; sourceResult: string | null; incomplete: boolean;
  frames: Map<number, AudioFrame | null>; outstanding: Set<number>; endConsumed: boolean
}
export class ReceiveBuffer {
  cursor: PlaybackCursor = { burstIndex: 0, nextSequence: 0 }
  consumed: PlaybackCursor | null = null
  private readonly bursts = new Map<string, Burst>()
  private incoming: Burst | null = null
  private incarnation = ''
  private policy: AudioPolicy = DEFAULT_AUDIO_POLICY
  private frameCount = 0
  private identities = 0
  private blocked = false
  private reservedIntake = false
  private staleIncoming: { id: string; index: number } | null = null
  private debug: ((values: TraceValues, incarnation?: string, burstId?: string) => void) | undefined
  setDebugTrace(record?: (values: TraceValues, incarnation?: string, burstId?: string) => void) { this.debug = record }
  constructor(private readonly audio: ClientAudio, private limit: number,
    private readonly failure: (value: ReceiveFailure) => void = () => {}, private readonly capacity: () => void = () => {}) {}
  get pending() { return this.bursts.size > 0 }
  setQueueLimit(frames: number) {
    this.limit = frames
    this.reservedIntake = false
  }
  get hasCapacity() { return this.frameCount < this.limit && (this.bursts.has(this.key(this.incarnation, this.cursor.burstIndex)) || this.identities + this.policy.max_burst_ms / FRAME_DURATION_MS <= MAX_REPLAY_IDENTITIES) }
  reserveIntake(): boolean {
    if (!this.hasCapacity) return false
    this.reservedIntake = true
    return true
  }
  get outstandingFrames() { return this.frameCount }
  private key(incarnation: string, index: number) { return `${incarnation}:${index}` }
  private position(b: Burst, nextSequence: number): PlaybackCursor {
    return { incarnation: b.incarnation, burstId: b.id, burstIndex: b.index, nextSequence }
  }
  initialize(incarnation: string, policy: AudioPolicy, cursor: PlaybackCursor) {
    if (policy.max_burst_ms / FRAME_DURATION_MS > MAX_BURST_FRAMES) throw new ProtocolError()
    this.policy = policy
    if (incarnation !== this.incarnation) {
      for (const b of this.bursts.values()) this.close(b, true)
      this.incarnation = incarnation
      this.incoming = null
      this.cursor = { ...cursor }
    } else this.reset(cursor)
  }
  reset(cursor: PlaybackCursor) {
    for (const b of this.bursts.values()) {
      if (b.incarnation === this.incarnation && b.index < cursor.burstIndex) this.close(b, true)
    }
    const b = this.bursts.get(this.key(this.incarnation, cursor.burstIndex))
    if (b && !b.sealed) b.next = Math.max(b.next, cursor.nextSequence)
    this.cursor = compareCursor(cursor, this.cursor) >= 0 ? { ...cursor } : this.cursor
    this.incoming = null
  }
  interrupted() { this.incoming = null; this.staleIncoming = null }
  closeUnavailable() { for (const b of this.bursts.values()) this.close(b, true); this.incoming = null }
  private close(b: Burst, incomplete = false) {
    if (b.sealed) return
    b.sealed = true
    b.incomplete ||= incomplete
    this.audio.endBurst({ ...this.position(b, 0), burstIndex: b.index + 1, finalNextSequence: b.finalNextSequence, sourceResult: b.sourceResult, incomplete: b.incomplete })
  }
  private refuse(cursor: PlaybackCursor) {
    this.debug?.({ action: 'refuse', burst: cursor.burstIndex, next: cursor.nextSequence, used: this.frameCount, limit: this.limit }, cursor.incarnation ?? this.incarnation, cursor.burstId)
    this.blocked = true
    this.failure({ phase: 'intake_refused', cause: 'capacity', cursor })
    throw new IntakeRefused('Receive capacity unavailable')
  }
  start(id: string, index: number) {
    const key = this.key(this.incarnation, index), previous = this.bursts.get(key)
    if (previous) {
      if (previous.id !== id) throw new ProtocolError()
      this.staleIncoming = null
      this.incoming = previous
      return
    }
    const retained = [...this.bursts.values()].filter(b => b.incarnation === this.incarnation)
    if (retained.some(b => b.id === id)) throw new ProtocolError()
    if (index < this.cursor.burstIndex) { this.incoming = null; this.staleIncoming = { id, index }; return }
    const latest = retained.at(-1)
    if (latest && (index <= latest.index || !latest.sealed)) throw new ProtocolError()
    const m = this.policy.max_burst_ms / FRAME_DURATION_MS
    if (this.identities + m > MAX_REPLAY_IDENTITIES) this.refuse({ burstIndex: index, nextSequence: 0, incarnation: this.incarnation, burstId: id })
    const b: Burst = { id, index, incarnation: this.incarnation, policy: this.policy,
      next: index === this.cursor.burstIndex ? this.cursor.nextSequence : 0, sealed: false,
      finalNextSequence: null, sourceResult: null, incomplete: false, frames: new Map(), outstanding: new Set(), endConsumed: false }
    this.identities += m
    this.bursts.set(key, b)
    this.staleIncoming = null
    this.incoming = b
    this.cursor = { burstIndex: index, nextSequence: b.next }
    this.audio.startBurst(`${b.incarnation}:${id}`)
  }
  media(media: MediaEnvelope) {
    let size = MEDIA_HEADER_BYTES, previousTime = -1
    if (!Number.isInteger(media.firstSequence) || media.firstSequence < 0 || media.frames.length < 1 || media.frames.length > MAX_PACKETS) throw new ProtocolError()
    for (const f of media.frames) {
      safeTime(f.sourceTimestampMs)
      if (f.sourceTimestampMs < previousTime || !(f.payload instanceof Uint8Array) || f.payload.length < 1 || f.payload.length > MAX_PACKET_BYTES) throw new ProtocolError()
      previousTime = f.sourceTimestampMs; size += MEDIA_FRAME_HEADER_BYTES + f.payload.length
    }
    if (size > MAX_MESSAGE_BYTES || media.firstSequence + media.frames.length > this.policy.max_burst_ms / FRAME_DURATION_MS) throw new ProtocolError()
    if (this.staleIncoming?.id === media.burstId) return
    const b = this.incoming
    if (!b || b.id !== media.burstId || media.firstSequence + media.frames.length > b.policy.max_burst_ms / FRAME_DURATION_MS) throw new ProtocolError()
    let next = b.next
    // Validate all identity/order facts before the first reservation or playback call.
    const combined = new Map(b.frames)
    for (const [offset, f] of media.frames.entries()) {
      const sequence = media.firstSequence + offset, old = b.frames.get(sequence)
      if (sequence < next) {
        if (old === null || (old && (old.sourceTimestampMs !== f.sourceTimestampMs || old.payload.length !== f.payload.length
          || old.payload.some((byte, i) => byte !== f.payload[i])))) throw new ProtocolError()
      } else {
        if (sequence !== next || b.sealed) throw new ProtocolError()
        next++
      }
      if (old === undefined && sequence >= b.next) combined.set(sequence, f)
    }
    let timestamp = -1
    for (const [, f] of [...combined].sort(([a], [b]) => a - b)) {
      if (f) { if (f.sourceTimestampMs < timestamp) throw new ProtocolError(); timestamp = f.sourceTimestampMs }
    }
    for (const [offset, f] of media.frames.entries()) this.store(b, media.firstSequence + offset, f)
  }
  gaps(id: string, index: number, ranges: { first_sequence: number; count: number }[]) {
    if (this.staleIncoming?.id === id && this.staleIncoming.index === index) return
    const b = this.match(id, index)
    let next = b.next
    for (const r of ranges) {
      if (r.first_sequence > next || r.first_sequence + r.count > b.policy.max_burst_ms / FRAME_DURATION_MS) throw new ProtocolError()
      next = Math.max(next, r.first_sequence + r.count)
    }
    for (const r of ranges) for (let n = r.first_sequence; n < r.first_sequence + r.count; n++) this.store(b, n, null)
  }
  seal(id: string, index: number, final: number | null, resolved = final, sourceResult: string | null = null) {
    if (this.staleIncoming?.id === id && this.staleIncoming.index === index) return
    const b = this.match(id, index)
    if (resolved === null || resolved !== b.next || (final !== null && final !== resolved)) throw new ProtocolError()
    b.finalNextSequence = final; b.sourceResult = sourceResult
    this.close(b)
    const end = { burstIndex: index + 1, nextSequence: 0 }
    if (compareCursor(end, this.cursor) > 0) this.cursor = end
  }
  transferred(cursor: PlaybackCursor) {
    const b = this.find(cursor)
    if (b && b.outstanding.has(cursor.nextSequence - 1)) {
      this.debug?.({ action: 'transfer', burst: b.index, next: cursor.nextSequence }, b.incarnation, b.id)
    }
  }
  played(cursor: PlaybackCursor) { this.settle(cursor, null) }
  lost(cursor: PlaybackCursor, cause: string) { this.settle(cursor, cause) }
  private find(cursor: PlaybackCursor) {
    return [...this.bursts.values()].find(b => b.incarnation === (cursor.incarnation ?? this.incarnation)
      && (cursor.burstId ? b.id === cursor.burstId : b.index === cursor.burstIndex))
  }
  private settle(cursor: PlaybackCursor, cause: string | null) {
    const b = this.find(cursor)
    if (!b) return
    if (cursor.burstIndex === b.index + 1) b.endConsumed = true
    else if (b.outstanding.delete(cursor.nextSequence - 1)) {
      this.frameCount--
      if (cause) { b.incomplete = true; this.failure({ phase: 'custody_lost', cause, cursor }) }
      else this.consumed = { ...cursor }
      this.debug?.({ action: cause ? 'lose' : 'consume', burst: b.index, next: cursor.nextSequence, used: this.frameCount }, b.incarnation, b.id)
    }
    if (b.sealed && b.endConsumed && !b.outstanding.size) {
      this.bursts.delete(this.key(b.incarnation, b.index))
      this.identities -= b.policy.max_burst_ms / FRAME_DURATION_MS
    }
    if (this.blocked && this.hasCapacity) { this.blocked = false; this.capacity() }
  }
  private match(id: string, index: number): Burst {
    if (!this.incoming || this.incoming.id !== id || this.incoming.index !== index) throw new ProtocolError()
    return this.incoming
  }
  private store(b: Burst, sequence: number, frame: AudioFrame | null) {
    if (sequence < b.next) return
    const cursor = this.position(b, sequence + 1)
    if (!this.reservedIntake && this.frameCount >= this.limit) this.refuse(cursor)
    this.debug?.({ action: 'reserve', burst: b.index, next: sequence + 1, used: this.frameCount, limit: this.limit }, b.incarnation, b.id)
    this.reservedIntake = false
    const stored = frame && { sourceTimestampMs: frame.sourceTimestampMs, payload: frame.payload.slice() }
    if (!stored) b.incomplete = true
    b.frames.set(sequence, stored)
    b.outstanding.add(sequence)
    this.frameCount++
    this.debug?.({ action: 'store', burst: b.index, next: sequence + 1, used: this.frameCount,
      bytes: stored?.payload.length ?? 0, timestamp: stored?.sourceTimestampMs ?? null }, b.incarnation, b.id)
    b.next++
    this.cursor = { burstIndex: b.index, nextSequence: b.next }
    try { this.audio.play(stored?.payload ?? null, cursor) }
    catch { this.lost(cursor, 'transfer_failure') }
  }
}
